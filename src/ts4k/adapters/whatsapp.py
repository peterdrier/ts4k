"""WhatsApp adapter — MCP client for the whatsapp-mcp archive.

Two transports, same tool surface:

``http`` (default)
    Streamable HTTP MCP served directly by the Go bridge, behind the
    challenge-response auth in :mod:`ts4k.adapters.wa_bridge_auth`.  No
    subprocess.

``stdio``
    Spawns the Python FastMCP server (``whatsapp-mcp-server``) as a
    subprocess.  Retained as the documented rollback while that server still
    exists (whatsapp-mcp#85 retires it).

Usage::

    adapter = WhatsAppAdapter(WhatsAppAdapterConfig(
        bridge_url="http://127.0.0.1:18741/mcp",
        bridge_token_file="~/whatsapp-mcp/whatsapp-bridge/store/api_token",
    ))
    async with adapter:
        msgs = await adapter.list_messages(count=20)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamablehttp_client

from ts4k.adapters import wa_bridge_auth
from ts4k.adapters.base import BaseAdapter
from ts4k.core.normalize import utc_date
from ts4k.core.safe import conform

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class WhatsAppAdapterConfig:
    """All knobs for the WhatsApp adapter."""

    # "http" talks to the Go bridge directly; "stdio" spawns the Python server.
    transport: str = "http"

    # -- http transport ------------------------------------------------------
    bridge_url: str = wa_bridge_auth.DEFAULT_BRIDGE_URL
    # The HMAC key the bridge mints at store/api_token on first run.  Either
    # the value or a path to it; both are optional here because the key also
    # resolves from WHATSAPP_API_TOKEN / WHATSAPP_API_TOKEN_FILE.
    bridge_token: str | None = None
    bridge_token_file: str | None = None

    # -- stdio transport (rollback) -----------------------------------------
    server_command: list[str] = field(default_factory=lambda: ["uv", "run", "main.py"])
    server_cwd: str | None = None
    server_env: dict[str, str] | None = None

    # Access level; level=send enables send_text (see "Sending" below).
    level: str | None = None
    # Host path for the bridge's mounted store. Needed only when it cannot
    # be located via the source's store/api_token or stdio checkout.
    bridge_store: str | None = None


# ---------------------------------------------------------------------------
# Sending — guardrails
# ---------------------------------------------------------------------------
#
# Read access + tool use + an outbound path is the "lethal trifecta": an agent
# steered by a message it reads could mail the archive out.  The bridge keeps
# send off its MCP surface for that reason, and ts4k keeps it off its own MCP
# server.  The one send path is send_text, CLI-only, and it fails closed:
# text only, level=send, 1-1 chats only, and only to chats where the user has
# personally sent at least MIN_OWN_MESSAGES messages.  Every message carries
# BOT_PREFIX so the recipient can tell it was not typed by the user.

BOT_PREFIX = "\U0001F916 "  # robot face + space
MIN_OWN_MESSAGES = 5
_BRIDGE_PAGE_SIZE = 1000

# 1-1 chats only: a phone-number JID or a LID.  Groups (@g.us), broadcast
# lists, status@broadcast, newsletters and device-qualified JIDs all fail.
_DIRECT_JID = re.compile(r"[0-9]{5,20}@(?:s\.whatsapp\.net|lid)")


def recipient_jid(to: str) -> str:
    """Normalize *to* (a 1-1 JID or a phone number) to the exact JID sent to.

    Anything else — names, aliases, group or broadcast JIDs — raises
    ValueError.  Names are never resolved: the allowlist check has to run on
    the exact chat that will receive the message.
    """
    raw = to.strip()
    if "@" in raw:
        if _DIRECT_JID.fullmatch(raw):
            return raw
        raise ValueError(
            f"refusing to send to {to!r}: only 1-1 chats "
            "(<digits>@s.whatsapp.net or <digits>@lid) are allowed"
        )
    digits = re.sub(r"[\s\-().]", "", raw).removeprefix("+")
    if re.fullmatch(r"[0-9]{5,20}", digits):
        return f"{digits}@s.whatsapp.net"
    raise ValueError(
        f"refusing to send to {to!r}: give a phone number or a 1-1 chat JID "
        "(names and aliases are not resolved)"
    )


def with_bot_prefix(text: str) -> str:
    """Prepend BOT_PREFIX unless *text* already starts with the robot emoji."""
    return text if text.startswith(BOT_PREFIX[0]) else BOT_PREFIX + text


# ---------------------------------------------------------------------------
# Response parsers
# ---------------------------------------------------------------------------

def _chat_label(chat_jid: str, chat_name: str | None) -> str:
    """The chat's name; broadcast pseudo-chats are never named after a poster."""
    if chat_jid.endswith("@broadcast"):
        return "Status Updates" if chat_jid == "status@broadcast" else "Broadcast List"
    return chat_name or ""


def _is_name(value: str | None) -> bool:
    """False for empty values, bridge placeholders, phone numbers and JIDs."""
    return bool(value) and value not in ("Me", "System") and not re.fullmatch(
        r"[0-9\s+\-().]*|.*@.*", value
    )


# Expected shape of bridge payloads (see ``core.safe.conform``).
_PAYLOAD: dict = {
    "id": str, "jid": str, "name": str, "content": str, "last_message": str,
    "sender_jid": str, "sender_name": str, "chat_name": str, "chat_jid": str,
    "media_type": str, "file_path": str,
    "timestamp": utc_date, "last_message_time": utc_date,
}
_PAYLOAD["before"] = _PAYLOAD["after"] = [_PAYLOAD]
# "message" is a message in a context reply, plain text in a status reply.
_PAYLOAD["message"] = lambda v: v if isinstance(v, str) else conform(v, _PAYLOAD)


def _wa_msg_to_dict(msg: dict, prefix: str) -> dict:
    """Convert a structured message dict from upstream to ts4k format."""
    ts_raw = msg.get("timestamp", "")
    # Ensure ISO 8601 T separator
    ts_iso = ts_raw.replace(" ", "T", 1) if ts_raw and "T" not in ts_raw else ts_raw

    sender_jid = msg.get("sender_jid") or ""
    sender_name = msg.get("sender_name") or ""
    is_from_me = msg.get("is_from_me", False)
    chat_jid = msg.get("chat_jid") or ""
    chat_name = _chat_label(chat_jid, msg.get("chat_name"))
    is_direct = chat_jid.endswith(("@s.whatsapp.net", "@lid"))
    alias = None

    # Upstream MCP resolves most names via its SQLite DB.
    # Fallback: ts4k contacts map, then chat_name for 1:1 chats, then raw JID.
    if not sender_name and sender_jid:
        from ts4k.state import contacts
        alias = contacts.resolve(f"{prefix}:{sender_jid}")
        if alias:
            sender_name = alias
        elif is_direct and chat_name:
            sender_name = chat_name
        else:
            sender_name = sender_jid

    if is_from_me:
        sender_name = "Me"
    elif (chat_jid.endswith("@g.us")
          and sender_jid in (chat_jid, chat_jid.split("@", 1)[0])):
        # A system notice authored by the group itself, so a name on the
        # sender is the group's.  If the chat is called something else, the
        # two arrived swapped: that "chat name" is the member.
        group = msg.get("sender_name")
        if _is_name(group) and _is_name(chat_name) and group != chat_name:
            sender_name, chat_name = chat_name, group
        else:
            sender_name = "System"
    elif is_direct and not alias and _is_name(chat_name):
        # In a 1-1 chat the other party is the chat.  The bridge's sender
        # lookup can return an unrelated label.
        sender_name = chat_name
    elif not is_direct and not sender_jid and sender_name == chat_name:
        sender_name = ""

    result: dict[str, Any] = {
        "id": f"{prefix}:{msg.get('id', '')}",
        "source": prefix,
        "from": sender_name,
        "subject": chat_name,
        "date": ts_iso,
        "body": msg.get("content") or "",
        "is_from_me": is_from_me,
    }

    if sender_jid:
        result["sender_jid"] = sender_jid
    if chat_name:
        result["chat_name"] = chat_name
    if chat_jid:
        result["chat_jid"] = chat_jid
    if msg.get("media_type"):
        result["media_type"] = msg["media_type"]

    return result


def parse_list_messages_response(text: str, prefix: str) -> list[dict]:
    """Parse structured JSON dicts from whatsapp-mcp list_messages."""
    items = _parse_ndjson(text)
    return [_wa_msg_to_dict(msg, prefix) for msg in items if msg.get("id")]


def _parse_ndjson(text: str, *, strict: bool = False) -> list[dict]:
    """Parse newline-delimited JSON (one JSON object per line).

    FastMCP returns each dataclass as a separate content block, which
    _call_tool joins with newlines.
    """
    items: list[dict] = []
    for line in text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, list):
                items.extend(obj)
            else:
                items.append(obj)
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError("Invalid WhatsApp listing") from exc
            continue
    parsed = conform(items, [_PAYLOAD])
    if strict and len(parsed) != len(items):
        raise ValueError("Invalid WhatsApp listing item")
    return parsed


def parse_list_chats_response(text: str, prefix: str) -> list[dict]:
    """Parse the JSON response from whatsapp-mcp list_chats.

    FastMCP serializes each Chat dataclass as a separate content block.
    """
    data = _parse_ndjson(text)

    results: list[dict] = []
    for chat in data:
        jid = chat.get("jid", "")
        if not jid:
            continue
        ts_raw = chat.get("last_message_time", "")
        ts_iso = ts_raw.replace(" ", "T", 1) if ts_raw and "T" not in ts_raw else ts_raw

        results.append({
            "id": f"{prefix}:{jid}",
            "raw_id": jid,
            "source": prefix,
            "from": _chat_label(jid, chat.get("name")) or jid,
            "subject": _chat_label(jid, chat.get("name")) or jid,
            "date": ts_iso,
            "body": chat.get("last_message") or "",
            "is_group": jid.endswith("@g.us"),
        })

    return results


def parse_message_context_response(text: str, prefix: str) -> dict:
    """Parse the JSON response from get_message_context."""
    data = _parse_message_context(text)
    return _message_context_to_dict(data, prefix) if data else {}


def _parse_message_context(text: str) -> dict:
    items = _parse_ndjson(text)
    if not items:
        logger.warning("Failed to parse message_context response")
        return {}
    data = items[0]

    target = data.get("message")
    if not isinstance(target, dict) or not target.get("id"):
        logger.warning("Message context response has no message")
        return {}
    return data


def _message_context_to_dict(data: dict, prefix: str) -> dict:
    target = data["message"]
    before = data.get("before", [])
    after = data.get("after", [])

    messages = [_wa_msg_to_dict(m, prefix) for m in reversed(before)]
    target_msg = _wa_msg_to_dict(target, prefix)
    messages.append(target_msg)
    messages.extend(_wa_msg_to_dict(m, prefix) for m in after)
    messages = [m for m in messages if m["id"] != f"{prefix}:"]

    return {
        "thread_id": f"{prefix}:{target.get('chat_jid', '')}",
        "subject": target_msg["subject"],
        "message_count": len(messages),
        "messages": messages,
    }


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


_CHAT_JID = re.compile(r"[\w:.+-]+@[A-Za-z0-9][A-Za-z0-9.-]*", re.ASCII)
_SCOPED_MESSAGE_ID = re.compile(r"[^/@\\|\s\x00-\x1f\x7f]+")


def _split_message_ref(raw_ref: str) -> tuple[str | None, str]:
    chat_jid, separator, raw_id = raw_ref.partition("/")
    if not separator:
        return None, raw_ref
    if not _CHAT_JID.fullmatch(chat_jid) or not _SCOPED_MESSAGE_ID.fullmatch(raw_id):
        raise ValueError(f"Invalid WhatsApp message reference: {raw_ref!r}")
    return chat_jid, raw_id


def _flatten(exc: BaseException):
    """Yield the leaf exceptions of a (possibly nested) ExceptionGroup."""
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            yield from _flatten(sub)
    else:
        yield exc


class WhatsAppAdapter(BaseAdapter):
    """WhatsApp adapter that bridges to whatsapp-mcp via stdio MCP client."""

    def __init__(self, config: WhatsAppAdapterConfig, prefix: str = "w") -> None:
        self._config = config
        self._prefix = prefix
        self._session: ClientSession | None = None
        self._exit_stack: AsyncExitStack | None = None

    @property
    def source_prefix(self) -> str:
        return self._prefix

    async def connect(self) -> None:
        if self._session is not None:
            return

        stack = AsyncExitStack()
        self._exit_stack = stack
        try:
            if self._config.transport == "stdio":
                streams = await self._connect_stdio(stack)
            else:
                streams = await self._connect_http(stack)
            session = await stack.enter_async_context(ClientSession(*streams))
            await session.initialize()
        except BaseException as exc:
            # The HTTP transport runs inside an anyio task group: a failed
            # request cancels initialize(), and the error that explains why
            # only surfaces when the group unwinds — here.  Both halves have
            # to be considered or the operator is told "Cancelled via cancel
            # scope", which names nothing.
            teardown: BaseException | None = None
            try:
                await stack.aclose()
            except BaseException as close_exc:
                teardown = close_exc
            self._exit_stack = None
            raise self._connect_error(exc, teardown) from exc
        self._session = session
        logger.info("WhatsAppAdapter connected via %s", self._config.transport)

    def _connect_error(
        self, exc: BaseException, teardown: BaseException | None
    ) -> BaseException:
        """Pick the failure an operator can act on out of a task group's rubble."""
        leaves = [leaf for group in (exc, teardown) if group is not None
                  for leaf in _flatten(group)]
        cause = next(
            (leaf for leaf in leaves if not isinstance(leaf, asyncio.CancelledError)),
            leaves[0] if leaves else exc,
        )
        if getattr(getattr(cause, "response", None), "status_code", None) == 401:
            # The one failure that is all but guaranteed during rollout, and
            # the one httpx describes least usefully.
            return RuntimeError(
                f"WhatsApp bridge at {self._config.bridge_url} rejected our key "
                "(HTTP 401). Set bridge_token or bridge_token_file on the source "
                "to the contents of the bridge's store/api_token."
            )
        return cause

    async def _connect_stdio(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        params = StdioServerParameters(
            command=self._config.server_command[0],
            args=self._config.server_command[1:],
            cwd=self._config.server_cwd,
            env=self._config.server_env,
        )
        return await stack.enter_async_context(stdio_client(params))

    async def _connect_http(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        url = wa_bridge_auth.pin_loopback(self._config.bridge_url)
        token = wa_bridge_auth.resolve_bridge_token(
            self._config.bridge_token, self._config.bridge_token_file
        )
        if not token:
            # Not fatal — the bridge answers 401, which names the problem more
            # precisely than a guess here could — but silence would leave the
            # operator staring at an auth error with no hint where the key
            # comes from.
            logger.warning(
                "No WhatsApp bridge token configured; requests to %s will be "
                "rejected. Set bridge_token / bridge_token_file on the source, "
                "or WHATSAPP_API_TOKEN. The bridge mints it at store/api_token "
                "on first run.",
                url,
            )
        read_stream, write_stream, _get_session_id = await stack.enter_async_context(
            streamablehttp_client(
                url,
                httpx_client_factory=wa_bridge_auth.bridge_client_factory(token),
            )
        )
        return read_stream, write_stream

    async def disconnect(self) -> None:
        if self._exit_stack is not None:
            await self._exit_stack.aclose()
            self._exit_stack = None
            self._session = None
            logger.info("WhatsAppAdapter disconnected")

    async def __aenter__(self) -> WhatsAppAdapter:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    def _require_session(self) -> ClientSession:
        if self._session is None:
            raise RuntimeError(
                "WhatsAppAdapter is not connected. Call connect() or use "
                "'async with adapter:' first."
            )
        return self._session

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        session = self._require_session()
        result = await session.call_tool(name, arguments)

        if result.isError:
            texts = [c.text for c in result.content if hasattr(c, "text")]
            raise RuntimeError(
                f"Upstream tool {name!r} returned error: "
                + ("; ".join(texts) or "(no details)")
            )

        texts = [c.text for c in result.content if hasattr(c, "text")]
        if not texts:
            if name in ("list_messages", "list_chats"):
                return ""
            raise RuntimeError(
                f"Upstream tool {name!r} returned no text content"
            )
        return "\n".join(texts)

    async def _api_get(self, path: str, **params: str) -> httpx.Response:
        url = httpx.URL(wa_bridge_auth.pin_loopback(self._config.bridge_url)).join(path)
        token = wa_bridge_auth.resolve_bridge_token(
            self._config.bridge_token, self._config.bridge_token_file
        )
        async with wa_bridge_auth.bridge_client_factory(token)() as client:
            return await client.get(url, params=params, timeout=5)

    async def require_connected(self) -> None:
        """A readable archive alone says nothing about incoming messages."""
        if self._config.transport == "http":
            response = await self._api_get("/api/health")
            if response.status_code == 204:
                return
            if response.status_code != 404:
                raise RuntimeError(f"WhatsApp session unavailable (HTTP {response.status_code})")
        # Older bridges and the stdio transport expose connection state in stats.
        stats = json.loads(await self._call_tool("get_stats", {}))
        conn = stats.get("connection") if isinstance(stats, dict) else None
        if not (isinstance(conn, dict) and conn.get("connected") is True
                and conn.get("logged_in") is True and conn.get("state") == "connected"
                and conn.get("repair_required") is False):
            raise RuntimeError("WhatsApp session disconnected or unverified")

    async def message_pages(self, since: str, size: int) -> AsyncIterator[list[dict]]:
        """Page at a fixed width. Changing the limit changes the bridge offset."""
        size = min(_BRIDGE_PAGE_SIZE, max(1, size))
        seen: set[tuple[str, str]] = set()
        for page in range(1001):  # bridge clamps the page number to 1000
            text = await self._call_tool("list_messages", {
                "limit": size, "include_context": False, "after": since, "page": page,
            })
            items = _parse_ndjson(text, strict=True)
            rows = []
            for item in items:
                if not item.get("id") or not item.get("chat_jid") or not item.get("timestamp"):
                    raise ValueError("Incomplete WhatsApp message in listing")
                datetime.fromisoformat(item["timestamp"])
                key = (item["chat_jid"], item["id"])
                if key not in seen:
                    seen.add(key)
                    rows.append(_wa_msg_to_dict(item, self.source_prefix))
            if not rows and len(items) >= size:
                raise RuntimeError("WhatsApp pagination made no progress")
            if rows:
                yield rows
            if len(items) < size:
                return
        raise RuntimeError("WhatsApp pagination limit reached")

    # -- BaseAdapter data methods -------------------------------------------

    async def whatsnew(
        self,
        since: str | None = None,
        sender: str | None = None,
        domain: str | None = None,
        count: int = 200,
    ) -> list[dict]:
        if count <= 0:
            return []
        if not since:
            yesterday = datetime.now(timezone.utc) - timedelta(days=1)
            since = yesterday.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        rows = []
        async for batch in self.message_pages(since, count):
            rows.extend(batch)
            if len(rows) >= count:
                break
        return rows[:count]

    async def list_messages(
        self,
        query: str | None = None,
        count: int = 20,
        page_token: str | None = None,
        sender: str | None = None,
        domain: str | None = None,
    ) -> list[dict]:
        if page_token:
            raise ValueError(f"WhatsApp listings don't paginate: {page_token!r}")
        if query and query.startswith("chat:"):
            # Direct chat JID query
            chat_jid = query[5:]
            text = await self._call_tool("list_messages", {
                "chat_jid": chat_jid,
                "limit": count,
                "include_context": False,
            })
            return parse_list_messages_response(text, self.source_prefix)

        if query:
            # Content search
            text = await self._call_tool("list_messages", {
                "query": query,
                "limit": count,
                "include_context": False,
            })
            return parse_list_messages_response(text, self.source_prefix)

        # Default: list recent chats (most useful overview)
        text = await self._call_tool("list_chats", {
            "limit": count,
            "include_last_message": True,
        })
        return parse_list_chats_response(text, self.source_prefix)

    async def read_message(self, msg_id: str, prefer_html: bool = False) -> dict:
        chat_jid, raw_id = _split_message_ref(self._strip_prefix(msg_id))
        data = await self._get_message_context(raw_id, chat_jid, count=0)
        return _wa_msg_to_dict(data["message"], self.source_prefix)

    async def _get_message_context(self, raw_id: str, chat_jid: str | None, count: int) -> dict:
        args: dict[str, Any] = {"message_id": raw_id, "before": count, "after": count}
        if chat_jid is not None:
            args["chat_jid"] = chat_jid
        data = _parse_message_context(await self._call_tool("get_message_context", args))
        target = data.get("message", {})
        if target.get("id") != raw_id or (
            chat_jid is not None and target.get("chat_jid") != chat_jid
        ):
            reference = f"{chat_jid}/{raw_id}" if chat_jid is not None else raw_id
            raise RuntimeError(f"Message not found: {self.source_prefix}:{reference}")
        return data

    async def read_thread(self, thread_id: str) -> dict:
        """Read conversation context around a message or in a chat.

        WhatsApp doesn't have threads like Gmail. This returns messages
        around the given message ID (conversation context).
        """
        chat_jid, raw_id = _split_message_ref(self._strip_prefix(thread_id))

        # A bare chat JID requests the latest messages in that chat.
        if chat_jid is None and "@" in raw_id:
            if not _CHAT_JID.fullmatch(raw_id):
                raise ValueError(f"Invalid WhatsApp chat JID: {raw_id!r}")
            text = await self._call_tool("list_messages", {
                "chat_jid": raw_id,
                "limit": 20,
                "include_context": False,
            })
            msgs = parse_list_messages_response(text, self.source_prefix)
            # Reverse to chronological order (list_messages returns newest first)
            msgs.reverse()
            chat_text = await self._call_tool("get_chat", {"chat_jid": raw_id})
            try:
                chat_data = json.loads(chat_text)
                chat_name = chat_data.get("name", raw_id)
            except (json.JSONDecodeError, AttributeError):
                chat_name = raw_id

            return {
                "thread_id": f"{self.source_prefix}:{raw_id}",
                "subject": chat_name,
                "message_count": len(msgs),
                "messages": msgs,
            }

        data = await self._get_message_context(raw_id, chat_jid, count=10)
        return _message_context_to_dict(data, self.source_prefix)

    async def download_media(self, msg_id: str) -> dict:
        """Download the media file attached to a WhatsApp message.

        The bridge's ``download_media`` tool needs both the message ID and
        its chat JID, so this reads the message first to resolve the JID.
        See ``BaseAdapter.download_media`` for what the returned
        ``file_path`` means to the caller.
        """
        msg = await self.read_message(msg_id)
        chat_jid = msg.get("chat_jid", "")
        if not _CHAT_JID.fullmatch(chat_jid):
            return {
                "success": False,
                "file_path": None,
                "message": "Could not resolve the chat for this message",
            }

        text = await self._call_tool("download_media", {
            "message_id": self._strip_prefix(msg["id"]),
            "chat_jid": chat_jid,
        })
        items = _parse_ndjson(text)
        if not items:
            return {"success": False, "file_path": None, "message": "No response from bridge"}
        data = items[0]
        if data.get("success") is True:
            path = self._local_media_path(data.get("file_path") or "", chat_jid)
            if path is None:
                return {"success": False, "file_path": None,
                        "message": "Media unavailable in this chat's local bridge store. "
                                   "Check the bridge_store path or mount."}
            data["file_path"] = str(path)
        return {
            "success": data.get("success") is True,
            "file_path": data.get("file_path"),
            "message": data.get("message", ""),
        }

    def _local_media_path(self, reported: str, chat_jid: str) -> Path | None:
        """Translate Docker paths using a local trust root, never a server-selected root."""
        cfg = self._config
        if cfg.bridge_store:
            store = Path(cfg.bridge_store).expanduser()
        elif cfg.transport == "stdio" and cfg.server_cwd:
            store = Path(cfg.server_cwd).expanduser().parent / "whatsapp-bridge" / "store"
        else:
            token_file = cfg.bridge_token_file or os.environ.get("WHATSAPP_API_TOKEN_FILE", "")
            token = Path(token_file).expanduser().resolve()
            if token.name != "api_token" or token.parent.name != "store":
                return None
            store = token.parent

        chat = chat_jid.replace(":", "_")
        # Native builds return host paths. Compose mounts the same store
        # under /app/store. Never copy a token, a database or another chat.
        container = PurePosixPath(reported)
        if container.is_relative_to("/app/store"):
            parts = container.relative_to("/app/store").parts
        else:
            try:
                parts = Path(reported).relative_to(store).parts
            except ValueError:
                return None
        if (not parts or parts[:-1] not in ((chat,), ("thumbnails", chat))
                or parts[-1] in (".", "..") or any(c in parts[-1] for c in "\\:\0")):
            return None
        try:
            candidate = store.resolve().joinpath(*parts)
            if candidate.resolve(strict=True) == candidate and candidate.is_file():
                return candidate
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    async def send_text(self, to: str, body: str, media_path: str | None = None) -> dict:
        """Send a text message via the bridge's POST /api/send (CLI only).

        Guardrails, all fail-closed — see "Sending — guardrails" above.
        Returns ``{"id", "chat_jid"}``; ``id`` is ``""`` when the bridge does
        not report one.
        """
        if media_path is not None:
            raise ValueError("WhatsApp send is text only; media is never sent")
        from ts4k.core.levels import AccessLevel, check_level, parse_level
        check_level(parse_level(self._config.level), AccessLevel.SEND,
                    "send_text", provider="whatsapp")
        if self._config.transport != "http":
            raise RuntimeError("WhatsApp send requires transport=http (the bridge API)")
        if not body.strip():
            raise ValueError("refusing to send an empty message")

        jid, own = await self.check_recipient(to)
        if own < MIN_OWN_MESSAGES:
            raise PermissionError(
                f"refusing to send to {jid}: not on the allowlist (1-1 chats where "
                f"you have sent at least {MIN_OWN_MESSAGES} messages yourself; "
                f"found {own} distinct outgoing messages)."
            )

        data = await self._post_send({"recipient": jid, "message": with_bot_prefix(body)})
        if data.get("success") is not True:
            raise RuntimeError(f"bridge refused send: {data.get('message') or '(no details)'}")
        msg_id = data.get("id")
        return {"id": f"{self._prefix}:{msg_id}" if msg_id else "", "chat_jid": jid}

    async def check_recipient(self, to: str) -> tuple[str, int]:
        """Read-only preflight shared by the CLI check and the guarded send path."""
        if self._config.transport != "http":
            raise RuntimeError("WhatsApp send requires transport=http (the bridge API)")
        jid = recipient_jid(to)
        own = await self._own_message_count(jid)
        await self.require_connected()
        return jid, own

    async def _own_message_count(self, chat_jid: str) -> int:
        """Ask the authenticated bridge for one snapshot of verified direct history."""
        response = await self._api_get("/api/direct-history", jid=chat_jid)
        if response.status_code != 200:
            raise PermissionError(
                f"Cannot verify WhatsApp direct history (HTTP {response.status_code})"
            )
        data = response.json()
        count = data.get("own_messages") if isinstance(data, dict) else None
        if type(count) is not int or count < 0 or data.get("jid") != chat_jid:
            raise PermissionError("Invalid WhatsApp direct history for this recipient")
        return count

    async def _post_send(self, payload: dict[str, str]) -> dict:
        """POST *payload* to /api/send behind the bridge's HMAC challenge."""
        url = httpx.URL(wa_bridge_auth.pin_loopback(self._config.bridge_url)).join("/api/send")
        token = wa_bridge_auth.resolve_bridge_token(
            self._config.bridge_token, self._config.bridge_token_file
        )
        async with wa_bridge_auth.bridge_client_factory(token)() as client:
            resp = await client.post(url, json=payload)
        if resp.status_code == 401:
            raise RuntimeError(
                f"WhatsApp bridge at {url} rejected our key (HTTP 401). Set "
                "bridge_token or bridge_token_file on the source."
            )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not resp.is_success or not isinstance(data, dict):
            raise RuntimeError(f"bridge answered HTTP {resp.status_code}: {resp.text[:200]}")
        return data

    def _strip_prefix(self, prefixed_id: str) -> str:
        if prefixed_id.startswith(f"{self.source_prefix}:"):
            return prefixed_id[len(self.source_prefix) + 1:]
        return prefixed_id
