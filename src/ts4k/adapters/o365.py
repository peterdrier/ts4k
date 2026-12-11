"""O365 adapter — direct Microsoft Graph API client via httpx + MSAL.

Calls the Graph API directly using ``httpx.AsyncClient`` with tokens
from ``ts4k.auth.microsoft``.  No MCP subprocess, no Node.js middleman.

Supports both personal (``/me/``) and shared mailbox access.  When
``mailbox`` is set in config, the adapter targets ``/users/{mailbox}/``
instead of ``/me/``.

Multi-mailbox setup (client_id/tenant_id inherited from first source)::

    # sources.json
    {
        "o":  {"provider": "o365", "client_id": "<id>", "tenant_id": "<tid>"},
        "ow": {"provider": "o365", "client_id": "<id>", "tenant_id": "<tid>",
               "mailbox": "hello@example.org"},
        "os": {"provider": "o365", "client_id": "<id>", "tenant_id": "<tid>",
               "mailbox": "support@example.org"}
    }

Usage::

    adapter = O365Adapter(O365AdapterConfig(
        client_id="<app-registration-id>",
        tenant_id="<tenant-id>",
        mailbox="user@contoso.com",
    ))
    async with adapter:
        msgs = await adapter.whatsnew()
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ts4k.core.normalize import utc_date
from ts4k.core.safe import (
    conform,
    ensure_same_origin,
    escape_kql,
    escape_odata_string,
    odata_datetime,
    quote_path_segment,
    require,
    search_term,
)

# Pagination links are only ever followed on Graph itself (see
# ``ensure_same_origin``) — they carry the client's bearer token.
_GRAPH_ORIGIN = "https://graph.microsoft.com"

import httpx

from ts4k.adapters.base import BaseAdapter

logger = logging.getLogger(__name__)

# Fields to request from Graph API via $select — keeps payloads small.
_LIST_SELECT = (
    "id,subject,from,receivedDateTime,bodyPreview,"
    "conversationId,hasAttachments,internetMessageId,isRead"
)
_READ_SELECT = (
    "id,subject,from,receivedDateTime,body,toRecipients,"
    "ccRecipients,conversationId,hasAttachments,internetMessageId,isRead"
)


# Thread operations: Graph JSON batching takes at most 20 requests per call.
_BATCH_SIZE = 20
_MAX_ATTEMPTS = 4
_MAX_RETRY_WAIT = 60  # seconds; a longer Retry-After is reported, not slept
_THROTTLED = (429, 503)
_THREAD_STATUS = {
    "archive": "archived", "unarchive": "unarchived", "read": "marked_read",
    "unread": "marked_unread", "trash": "trashed", "label": "labeled",
    "unlabel": "unlabeled",
}
# action -> (folder to test, destination, whether to move what is in that folder
# or what is not).  Archiving moves only inbox mail, so sent copies stay put —
# the equivalent of Gmail removing the INBOX label.
_THREAD_MOVES = {
    "archive": ("inbox", "archive", True),
    "unarchive": ("archive", "inbox", True),
    "trash": ("deleteditems", "deleteditems", False),
}


def _retry_delay(headers: Any, attempt: int) -> float:
    """Seconds to wait from ``Retry-After`` (seconds or HTTP date), else backoff."""
    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if value is not None:
        if str(value).strip().isdecimal():
            return int(str(value).strip())
        try:
            when = parsedate_to_datetime(str(value))
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            pass
    return 2 ** attempt


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class O365AdapterConfig:
    """All knobs for the O365 adapter."""

    client_id: str = ""
    tenant_id: str = "common"
    mailbox: str | None = None
    """Target mailbox email.  When set, uses ``/users/{mailbox}/`` endpoint.
    When ``None``, uses ``/me/`` (primary mailbox)."""
    email: str | None = None
    """Recorded authenticated account for ``/me`` sources.  Used only to
    select the matching MSAL account when the token cache holds several;
    the endpoint stays ``/me/``."""
    config_dir: Path | None = None

    level: str | None = None
    """Access level: readonly (default), modify, draft."""


# ---------------------------------------------------------------------------
# Response converters — dict from Graph API JSON
# ---------------------------------------------------------------------------


# Expected shapes of API payloads (see ``core.safe.conform``).
_ADDRESS = {"name": str, "address": str}
_RECIPIENT = {"emailAddress": _ADDRESS, **_ADDRESS}
_MESSAGE = {
    "id": str, "conversationId": str, "subject": str, "bodyPreview": str,
    "receivedDateTime": utc_date, "internetMessageId": str,
    "from": _RECIPIENT, "toRecipients": [_RECIPIENT], "ccRecipients": [_RECIPIENT],
    "body": lambda v: v if isinstance(v, str) else conform(v, {"content": str}),
}


def _next_link(data: Any) -> str | None:
    link = data.get("@odata.nextLink") if isinstance(data, dict) else None
    return link if isinstance(link, str) else None


def _format_email_address(ea: dict) -> str:
    """Format ``{"name": "...", "address": "..."}`` as ``"Name <addr>"``."""
    name = ea.get("name", "")
    addr = ea.get("address", "")
    if name and addr:
        return f"{name} <{addr}>"
    return addr or name


def _format_from(msg: dict) -> str:
    """Extract the ``from`` field from a Graph API message."""
    from_obj = msg.get("from") or {}
    ea = from_obj.get("emailAddress") or from_obj
    return _format_email_address(ea)


def _format_recipients(recipients: list[dict]) -> str:
    """Format a list of Graph API recipient objects as comma-separated."""
    parts = []
    for r in recipients:
        ea = r.get("emailAddress", r)
        parts.append(_format_email_address(ea))
    return ", ".join(parts)


def _list_response_to_dicts(data: dict | list, prefix: str) -> list[dict]:
    """Convert a Graph API list response (dict or list) to normalised dicts.

    Accepts ``{"value": [...]}`` wrapping or a bare array ``[...]``.
    """
    items = data.get("value", data) if isinstance(data, dict) else data
    results: list[dict] = []
    for msg in conform(items, [_MESSAGE]) or []:
        raw_id = msg.get("id", "")
        if not raw_id:
            continue
        conv_id = msg.get("conversationId", "")

        results.append({
            "id": f"{prefix}:{raw_id}",
            "raw_id": raw_id,
            "source": prefix,
            "thread_id": f"{prefix}:{conv_id}" if conv_id else "",
            "from": _format_from(msg),
            "subject": msg.get("subject", ""),
            "date": msg.get("receivedDateTime", ""),
            "snippet": msg.get("bodyPreview", ""),
            "has_attachments": msg.get("hasAttachments", False),
            "unread": not msg.get("isRead", True),
        })

    return results


def _message_to_dict(data: dict, prefix: str) -> dict:
    """Convert a single Graph API message dict to a normalised dict."""
    if not data:
        return {}

    # Handle wrapped responses (sometimes {"value": {...}})
    if isinstance(data, dict) and isinstance(data.get("value"), dict):
        data = data["value"]
    data = require(data, _MESSAGE, "message")

    raw_id = data.get("id", "")
    conv_id = data.get("conversationId", "")

    # Body: prefer body.content for full read
    body_obj = data.get("body") or {}
    body = body_obj.get("content", "") if isinstance(body_obj, dict) else str(body_obj)
    # Fall back to bodyPreview if body.content is empty
    if not body:
        body = data.get("bodyPreview", "")

    result: dict[str, Any] = {
        "id": f"{prefix}:{raw_id}",
        "raw_id": raw_id,
        "source": prefix,
        "thread_id": f"{prefix}:{conv_id}" if conv_id else "",
        "from": _format_from(data),
        "subject": data.get("subject", ""),
        "date": data.get("receivedDateTime", ""),
        "body": body,
        "has_attachments": data.get("hasAttachments", False),
        "unread": not data.get("isRead", True),
    }

    to_recip = data.get("toRecipients")
    if to_recip:
        result["to"] = _format_recipients(to_recip)

    cc_recip = data.get("ccRecipients")
    if cc_recip:
        result["cc"] = _format_recipients(cc_recip)

    msg_id = data.get("internetMessageId")
    if msg_id:
        result["message_id"] = msg_id

    return result


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


def _build_sender_filter(sender: str | None) -> str | None:
    """Build a Graph API ``$filter`` clause for exact sender match."""
    if sender:
        return f"from/emailAddress/address eq '{escape_odata_string(sender)}'"
    return None


def _build_domain_search(domain: str | None) -> str | None:
    """Build a Graph API ``$search`` clause for domain filtering.

    Graph API does not support ``endsWith`` on ``from/emailAddress/address``,
    so domain filtering must use KQL ``$search`` instead of ``$filter``.
    """
    if domain:
        return f'"from:@{escape_kql(search_term(domain, "domain"))}"'
    return None


class O365Adapter(BaseAdapter):
    """O365 adapter using direct Microsoft Graph API calls via httpx."""

    def __init__(self, config: O365AdapterConfig, prefix: str = "o") -> None:
        self._config = config
        self._prefix = prefix
        self._client: httpx.AsyncClient | None = None
        from ts4k.core.levels import parse_level
        self._access_level = parse_level(config.level)

    @property
    def source_prefix(self) -> str:
        return self._prefix

    # -- URL routing helper -------------------------------------------------

    def _base_url(self) -> str:
        """Return the base path for mailbox operations.

        Returns ``/me`` for personal mailbox, ``/users/{mailbox}`` for shared.
        """
        if self._config.mailbox:
            return f"/users/{quote_path_segment(self._config.mailbox)}"
        return "/me"

    # -- Lifecycle ----------------------------------------------------------

    async def connect(self) -> None:
        if self._client is not None:
            return

        from ts4k.auth.microsoft import build_graph_client
        from ts4k.core.levels import scopes_for

        scopes = scopes_for("o365", self._access_level)
        self._client = await asyncio.to_thread(
            build_graph_client,
            self._config.client_id,
            tenant_id=self._config.tenant_id,
            config_dir=self._config.config_dir,
            username=self._config.mailbox or self._config.email,
            scopes=scopes,
        )
        mailbox_str = f" ({self._config.mailbox})" if self._config.mailbox else ""
        logger.info("O365Adapter connected via Graph API%s", mailbox_str)

    async def disconnect(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("O365Adapter disconnected")

    async def __aenter__(self) -> O365Adapter:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError(
                "O365Adapter is not connected. Call connect() or use "
                "'async with adapter:' first."
            )
        return self._client

    async def _get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict:
        """Issue a GET request to Graph API and return the parsed JSON."""
        client = self._require_client()
        kwargs: dict[str, Any] = {}
        if params:
            kwargs["params"] = params
        if headers:
            kwargs["headers"] = headers
        resp = await client.get(path, **kwargs)
        resp.raise_for_status()
        return resp.json()

    # -- BaseAdapter data methods -------------------------------------------

    async def whatsnew(
        self,
        since: str | None = None,
        sender: str | None = None,
        domain: str | None = None,
        count: int = 200,
    ) -> list[dict]:
        since_specified = since is not None
        if not since:
            yesterday = datetime.now(timezone.utc) - timedelta(days=1)
            since = yesterday.strftime("%Y-%m-%dT%H:%M:%SZ")

        page_size = str(min(count, 200))

        # Domain filtering requires $search which can't combine with $filter.
        # When domain is used, do time filtering client-side.
        domain_search = _build_domain_search(domain)
        if domain_search:
            params: dict[str, str] = {
                "$search": domain_search,
                "$select": _LIST_SELECT,
                "$top": page_size,
            }
            headers = {"ConsistencyLevel": "eventual"}
            data = await self._get(
                f"{self._base_url()}/messages", params, headers=headers
            )
            results = _list_response_to_dicts(data, self.source_prefix)
            results.extend(
                await self._follow_next_links(data, count - len(results), headers)
            )
            # Client-side time filter only when caller specified a since value
            if since_specified:
                results = [m for m in results if m.get("date", "") >= since]
            results.sort(key=lambda m: m.get("date", ""), reverse=True)
            return results

        # Standard path: $filter for time + optional sender
        filter_parts = [f"receivedDateTime ge {odata_datetime(since)}"]
        sender_filter = _build_sender_filter(sender)
        if sender_filter:
            filter_parts.append(sender_filter)

        params = {
            "$filter": " and ".join(filter_parts),
            "$select": _LIST_SELECT,
            "$orderby": "receivedDateTime desc",
            "$top": page_size,
        }

        data = await self._get(f"{self._base_url()}/messages", params)
        results = _list_response_to_dicts(data, self.source_prefix)
        results.extend(await self._follow_next_links(data, count - len(results)))
        return results

    async def _follow_next_links(
        self,
        data: dict | list,
        needed: int,
        headers: dict[str, str] | None = None,
    ) -> list[dict]:
        """Follow ``@odata.nextLink`` pages until *needed* more results
        are collected or the server runs out of pages."""
        extra: list[dict] = []
        client = self._require_client()
        while needed > 0:
            next_link = _next_link(data)
            if not next_link:
                break
            ensure_same_origin(next_link, _GRAPH_ORIGIN)
            if headers:
                resp = await client.get(next_link, headers=headers)
            else:
                resp = await client.get(next_link)
            resp.raise_for_status()
            data = resp.json()
            page = _list_response_to_dicts(data, self.source_prefix)
            if not page:
                break
            extra.extend(page)
            needed -= len(page)
        return extra

    async def list_messages(
        self,
        query: str | None = None,
        count: int = 20,
        page_token: str | None = None,
        sender: str | None = None,
        domain: str | None = None,
    ) -> list[dict]:
        # If page_token is a full URL (@odata.nextLink), use it directly.
        use_next_link = page_token and page_token.startswith("http")

        if use_next_link:
            # @odata.nextLink is a complete URL — call it as-is.
            client = self._require_client()
            # The token may come from the agent: never send the bearer
            # token anywhere but this mailbox's message collection on Graph.
            ensure_same_origin(page_token, _GRAPH_ORIGIN)
            expected = unquote(f"/v1.0{self._base_url()}/messages").lower()
            if unquote(urlsplit(page_token).path).lower() != expected:
                raise ValueError(f"page token is not a link for this mailbox: {page_token!r}")
            headers = {"ConsistencyLevel": "eventual"}
            resp = await client.get(page_token, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        else:
            params: dict[str, str] = {
                "$select": _LIST_SELECT,
                "$top": str(count),
                "$orderby": "receivedDateTime desc",
            }

            if page_token:
                if not (page_token.isascii() and page_token.isdigit()):
                    raise ValueError(f"invalid page token: {page_token!r}")
                params["$skip"] = page_token

            # Sender-only filter via $filter (exact match). Graph permits
            # $orderby alongside a from-filter only when the orderby property
            # leads the $filter, so anchor it with a date floor — dropping
            # $orderby instead returns oldest-first and small $top values
            # truncate to the wrong end.
            sender_filter = _build_sender_filter(sender)
            if sender_filter and not query and not domain:
                params["$filter"] = (
                    f"receivedDateTime ge 1900-01-01T00:00:00Z and {sender_filter}"
                )

            headers_dict: dict[str, str] | None = None

            # Domain filter via $search (endsWith not supported on from address)
            domain_search = _build_domain_search(domain)

            # $search cannot combine with $filter or $orderby (400), and
            # requires the ConsistencyLevel header. A sender combined with a
            # free-text query therefore folds into the KQL string instead of
            # using $filter.
            if query and sender:
                params["$search"] = (
                    f'"from:{escape_kql(search_term(sender, "sender"))} {escape_kql(query)}"'
                )
            elif query and domain_search:
                params["$search"] = (
                    f'"from:@{escape_kql(search_term(domain, "domain"))} {escape_kql(query)}"'
                )
            elif query:
                params["$search"] = f'"{escape_kql(query)}"'
            elif sender and domain_search:
                # $filter can't ride along with $search; the sender implies
                # the narrower search.
                params["$search"] = f'"from:{escape_kql(search_term(sender, "sender"))}"'
            elif domain_search:
                params["$search"] = domain_search

            if "$search" in params:
                headers_dict = {"ConsistencyLevel": "eventual"}
                params.pop("$orderby", None)
                # $skip is incompatible with $search — use @odata.nextLink instead
                params.pop("$skip", None)

            data = await self._get(
                f"{self._base_url()}/messages", params, headers=headers_dict
            )

        results = _list_response_to_dicts(data, self.source_prefix)

        # Client-side sort when $orderby was removed ($search paths only —
        # the sender-only $filter path keeps server-side ordering)
        needs_sort = use_next_link or bool(query or _build_domain_search(domain))
        if needs_sort:
            results.sort(key=lambda m: m.get("date", ""), reverse=True)

        # Pagination: prefer @odata.nextLink, fall back to $skip offset
        next_link = _next_link(data)
        if next_link and results:
            results[-1]["_next_page_token"] = next_link
        elif results and len(results) == count and not use_next_link:
            next_offset = int(page_token or 0) + len(results)
            results[-1]["_next_page_token"] = str(next_offset)

        return results

    async def read_message(self, msg_id: str, prefer_html: bool = False) -> dict:
        # Graph API's body.content is already HTML by default — nothing to switch.
        raw_id = _strip_prefix(msg_id, self.source_prefix)

        params = {"$select": _READ_SELECT}

        data = await self._get(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}", params
        )
        message = _message_to_dict(data, self.source_prefix)
        if not message.get("raw_id"):
            raise ValueError("malformed message response")
        return message

    async def read_thread(self, thread_id: str) -> dict:
        """Read an O365 conversation by conversationId.

        O365 groups related messages by ``conversationId``.  We fetch
        all messages with that conversation ID and return them sorted
        chronologically.
        """
        raw_id = _strip_prefix(thread_id, self.source_prefix)

        params = {
            "$filter": f"conversationId eq '{escape_odata_string(raw_id)}'",
            "$select": _READ_SELECT,
        }
        # $filter on conversationId requires ConsistencyLevel and is
        # incompatible with $orderby — sort client-side instead.
        headers = {"ConsistencyLevel": "eventual"}

        data = await self._get(
            f"{self._base_url()}/messages", params, headers=headers
        )

        items = data.get("value", data) if isinstance(data, dict) else data
        messages = [
            _message_to_dict(m, self.source_prefix)
            for m in conform(items, [_MESSAGE]) or [] if m.get("id")
        ]
        messages.sort(key=lambda m: m.get("date", ""))
        subject = messages[0].get("subject", "") if messages else ""

        return {
            "thread_id": f"{self.source_prefix}:{raw_id}",
            "subject": subject,
            "message_count": len(messages),
            "messages": messages,
        }

    async def download_media(self, msg_id: str, attachment_index: int = 0) -> dict:
        """Download attachment *attachment_index* of a message into the media store.

        Lists attachment metadata (never ``contentBytes``), checks the listed
        size, then streams ``$value`` with the cap enforced per chunk.
        Returns the ``BaseAdapter.download_media`` dict; ``file_path`` is
        already inside ts4k's media store.
        """
        from ts4k.state import media

        raw_id = _strip_prefix(msg_id, self.source_prefix)
        msg_path = f"{self._base_url()}/messages/{quote_path_segment(raw_id)}"
        data = await self._get(
            f"{msg_path}/attachments", {"$select": "id,name,size,contentType"}
        )
        items = data.get("value", []) if isinstance(data, dict) else []
        err = media.check_attachment_index(
            attachment_index, [(a.get("name", ""), a.get("size", 0)) for a in items]
        )
        if err:
            return {"success": False, "file_path": None, "message": err}
        att = items[attachment_index]
        if att.get("@odata.type", "").endswith("referenceAttachment"):
            return {"success": False, "file_path": None,
                    "message": "attachment is a cloud link; nothing to download"}
        limit = media.MAX_ATTACHMENT_BYTES
        if int(att.get("size") or 0) > limit:
            return {"success": False, "file_path": None,
                    "message": media.too_large_message(limit)}

        url = f"{msg_path}/attachments/{quote_path_segment(att.get('id', ''))}/$value"
        client = self._require_client()
        try:
            with media.MediaWriter(msg_id, att.get("name", ""), limit) as out:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    if int(resp.headers.get("content-length") or 0) > limit:
                        raise media.AttachmentTooLarge(media.too_large_message(limit))
                    async for chunk in resp.aiter_bytes():
                        out.write(chunk)
        except media.AttachmentTooLarge as exc:
            return {"success": False, "file_path": None, "message": str(exc)}
        return {
            "success": True, "file_path": str(out.path), "message": "",
            "filename": att.get("name", ""), "mime_type": att.get("contentType", ""),
        }

    # -- Mailbox stats ------------------------------------------------------

    _FOLDER_NAMES = {"Inbox", "Sent Items", "Drafts", "Junk Email", "Deleted Items"}

    async def mailbox_stats(self) -> dict | None:
        """Return live folder counts via mailFolders API."""
        data = await self._get(
            f"{self._base_url()}/mailFolders",
            {"$top": "50"},
        )

        items = data.get("value", []) if isinstance(data, dict) else []
        labels = []
        for folder in conform(items, [{"displayName": str}]) or []:
            name = folder.get("displayName", "")
            if name in self._FOLDER_NAMES:
                labels.append({
                    "name": name,
                    "total": folder.get("totalItemCount", 0),
                    "unread": folder.get("unreadItemCount", 0),
                })

        # Try Focused/Other via Inbox childFolders
        try:
            inbox_children = await self._get(
                f"{self._base_url()}/mailFolders/Inbox/childFolders",
                {"$top": "10"},
            )
            for child in inbox_children.get("value", []):
                name = child.get("displayName", "")
                if name in ("Focused", "Other"):
                    labels.append({
                        "name": name,
                        "total": child.get("totalItemCount", 0),
                        "unread": child.get("unreadItemCount", 0),
                    })
        except Exception:
            pass  # Focused Inbox not available

        return {"provider": "o365", "labels": labels}

    # -- Management methods (require level >= MODIFY) -----------------------

    def _check_modify(self, operation: str) -> None:
        from ts4k.core.levels import AccessLevel, check_level
        check_level(self._access_level, AccessLevel.MODIFY, operation)

    async def _post(self, path: str, json: dict | None = None) -> dict:
        """Issue a POST request to Graph API."""
        client = self._require_client()
        resp = await client.post(path, json=json or {})
        resp.raise_for_status()
        return resp.json()

    async def _patch(self, path: str, json: dict) -> dict:
        """Issue a PATCH request to Graph API."""
        client = self._require_client()
        resp = await client.patch(path, json=json)
        resp.raise_for_status()
        return resp.json()

    async def archive_message(self, msg_id: str) -> dict:
        self._check_modify("archive")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        await self._post(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}/move",
            json={"destinationId": "archive"},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "archived"}

    async def unarchive_message(self, msg_id: str) -> dict:
        self._check_modify("unarchive")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        await self._post(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}/move",
            json={"destinationId": "inbox"},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "unarchived"}

    async def mark_read(self, msg_id: str) -> dict:
        self._check_modify("mark_read")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        await self._patch(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}",
            json={"isRead": True},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "marked_read"}

    async def mark_unread(self, msg_id: str) -> dict:
        self._check_modify("mark_unread")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        await self._patch(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}",
            json={"isRead": False},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "marked_unread"}

    async def label_message(self, msg_id: str, label: str) -> dict:
        """Add a category to a message (O365 equivalent of Gmail labels)."""
        self._check_modify("categorize")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        # Get current categories, then add
        msg = await self._get(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}",
            {"$select": "categories"},
        )
        categories = list(msg.get("categories", []))
        if label not in categories:
            categories.append(label)
        await self._patch(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}",
            json={"categories": categories},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "labeled", "label": label}

    async def unlabel_message(self, msg_id: str, label: str) -> dict:
        """Remove a category from a message."""
        self._check_modify("uncategorize")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        msg = await self._get(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}",
            {"$select": "categories"},
        )
        categories = [c for c in msg.get("categories", []) if c != label]
        await self._patch(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}",
            json={"categories": categories},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "unlabeled", "label": label}

    async def _resolve_folder_id(self, folder_name: str, create: bool = True) -> str:
        """Find a folder ID by name, optionally creating it."""
        data = await self._get(
            f"{self._base_url()}/mailFolders",
            {"$filter": f"displayName eq '{escape_odata_string(folder_name)}'"},
        )
        folders = data.get("value", [])
        if folders:
            return folders[0]["id"]
        if not create:
            raise ValueError(f"Folder {folder_name!r} not found")
        result = await self._post(
            f"{self._base_url()}/mailFolders",
            json={"displayName": folder_name},
        )
        return result["id"]

    async def move_to_folder(self, msg_id: str, folder_name: str) -> dict:
        """Move a message to a named folder (creating it if needed)."""
        self._check_modify("move")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        folder_id = await self._resolve_folder_id(folder_name, create=True)
        await self._post(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}/move",
            json={"destinationId": folder_id},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "moved", "folder": folder_name}

    async def trash_message(self, msg_id: str) -> dict:
        self._check_modify("trash")
        raw_id = _strip_prefix(msg_id, self.source_prefix)
        await self._post(
            f"{self._base_url()}/messages/{quote_path_segment(raw_id)}/move",
            json={"destinationId": "deleteditems"},
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "trashed"}

    # -- Thread operations --------------------------------------------------

    async def modify_thread(
        self, thread_id: str, action: str, label: str | None = None
    ) -> dict:
        """Apply *action* to every message sharing a ``conversationId``.

        Graph has no conversation-level modify, so this sends one request per
        message, 20 to a ``$batch`` call.  Raises ``RuntimeError`` when any
        message could not be changed.
        """
        self._check_modify(action)
        if action not in _THREAD_STATUS:
            raise ValueError(f"Action {action!r} is not supported at thread level")
        if action in ("label", "unlabel") and not label:
            raise ValueError(f"{action} requires a label")

        raw_id = _strip_prefix(thread_id, self.source_prefix)
        messages = await self._conversation_messages(raw_id)
        if not messages:
            raise ValueError(f"no messages in conversation {raw_id!r}")
        await self._run_batches(
            await self._thread_requests(messages, action, label), action
        )

        result = {"id": f"{self._prefix}:{raw_id}", "status": _THREAD_STATUS[action]}
        if action in ("label", "unlabel"):
            result["label"] = label
        return result

    async def _send_retrying(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One request, waiting out throttling responses."""
        client = self._require_client()
        for attempt in range(_MAX_ATTEMPTS):
            resp = await client.request(method, url, **kwargs)
            if resp.status_code not in _THROTTLED or attempt == _MAX_ATTEMPTS - 1:
                break
            delay = _retry_delay(resp.headers, attempt)
            if delay > _MAX_RETRY_WAIT:
                break
            await asyncio.sleep(delay)
        return resp

    async def _get_json(self, url: str, **kwargs: Any) -> dict:
        resp = await self._send_retrying("GET", url, **kwargs)
        resp.raise_for_status()
        return resp.json()

    async def _conversation_messages(self, conversation_id: str) -> list[dict]:
        """Every message of a conversation, across all folders and pages."""
        headers = {"ConsistencyLevel": "eventual"}
        data = await self._get_json(
            f"{self._base_url()}/messages",
            params={
                "$filter": f"conversationId eq '{escape_odata_string(conversation_id)}'",
                "$select": "id,parentFolderId,categories",
                "$top": "100",
            },
            headers=headers,
        )
        messages = list(data.get("value", []))
        while next_link := data.get("@odata.nextLink"):
            ensure_same_origin(next_link, _GRAPH_ORIGIN)
            data = await self._get_json(next_link, headers=headers)
            messages.extend(data.get("value", []))
        return messages

    async def _thread_requests(
        self, messages: list[dict], action: str, label: str | None
    ) -> list[dict]:
        """The batch sub-requests *action* needs; unchanged messages are left out."""
        def url(msg: dict) -> str:
            return f"{self._base_url()}/messages/{quote_path_segment(msg['id'])}"

        if action in ("read", "unread"):
            body = {"isRead": action == "read"}
            return [{"method": "PATCH", "url": url(m), "body": body} for m in messages]

        if action in ("label", "unlabel"):
            requests = []
            for msg in messages:
                current = list(msg.get("categories") or [])
                wanted = [c for c in current if c != label]
                if action == "label":
                    wanted = current if label in current else [*current, label]
                if wanted != current:
                    requests.append({"method": "PATCH", "url": url(msg),
                                     "body": {"categories": wanted}})
            return requests

        folder, destination, in_folder = _THREAD_MOVES[action]
        folder_id = (await self._get_json(
            f"{self._base_url()}/mailFolders/{folder}", params={"$select": "id"}
        ))["id"]
        return [
            {"method": "POST", "url": f"{url(m)}/move",
             "body": {"destinationId": destination}}
            for m in messages
            if (m.get("parentFolderId") == folder_id) == in_folder
        ]

    async def _run_batches(self, requests: list[dict], action: str) -> None:
        """Send *requests* through ``$batch``, retrying only the throttled ones."""
        failures: list[str] = []  # one reason per failed message
        for start in range(0, len(requests), _BATCH_SIZE):
            pending = {
                str(i): {"id": str(i), "headers": {"Content-Type": "application/json"}, **r}
                for i, r in enumerate(requests[start:start + _BATCH_SIZE])
            }
            for attempt in range(_MAX_ATTEMPTS):
                try:
                    resp = await self._send_retrying(
                        "POST", "/$batch", json={"requests": list(pending.values())}
                    )
                    resp.raise_for_status()
                    replies = {r["id"]: r for r in resp.json()["responses"]}
                except httpx.HTTPStatusError as exc:
                    failures += [f"HTTP {exc.response.status_code}"] * len(pending)
                    break
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    failures += [type(exc).__name__] * len(pending)
                    break

                throttled: dict[str, dict] = {}
                delays: list[float] = []
                for key, request in pending.items():
                    reply = replies.get(key)
                    status = reply.get("status", 0) if reply else 0
                    if 200 <= status < 300:
                        continue
                    if status in _THROTTLED:
                        throttled[key] = request
                        delays.append(_retry_delay(reply.get("headers") or {}, attempt))
                        continue
                    error = ((reply or {}).get("body") or {}).get("error") or {}
                    reason = f"HTTP {status} {error.get('code', '')}" if reply else "no response"
                    failures.append(reason.strip())

                pending = throttled
                if not pending:
                    break
                if attempt == _MAX_ATTEMPTS - 1 or max(delays) > _MAX_RETRY_WAIT:
                    failures += ["HTTP 429 throttled"] * len(pending)
                    break
                await asyncio.sleep(max(delays))

        if failures:
            raise RuntimeError(
                f"{action}: {len(failures)} of {len(requests)} messages failed "
                f"({', '.join(sorted(set(failures)))}); "
                f"{len(requests) - len(failures)} succeeded"
            )

    # -- Draft methods (require level >= DRAFT) -----------------------------

    def _check_draft(self, operation: str) -> None:
        from ts4k.core.levels import AccessLevel, check_level
        check_level(self._access_level, AccessLevel.DRAFT, operation)

    async def create_draft(
        self,
        to: str,
        subject: str,
        body: str,
        reply_to_message_id: str | None = None,
    ) -> dict:
        """Create a draft in the O365 Drafts folder. Does NOT send.

        New drafts use POST /messages.  Replies use
        POST /messages/{id}/createReply, because Graph treats conversationId
        as read-only on create and would not thread a plain POST.  Graph
        builds the Re: subject, quoted original and threading headers.
        """
        self._check_draft("create_draft")

        recipients = [{"emailAddress": {"address": to}}]

        if reply_to_message_id:
            import html

            raw_id = _strip_prefix(reply_to_message_id, self.source_prefix)
            comment = "<br>".join(html.escape(body).splitlines())
            result = await self._post(
                f"{self._base_url()}/messages/{quote_path_segment(raw_id)}/createReply",
                json={"message": {"toRecipients": recipients}, "comment": comment},
            )
        else:
            result = await self._post(
                f"{self._base_url()}/messages",
                json={
                    "subject": subject,
                    "body": {"contentType": "text", "content": body},
                    "toRecipients": recipients,
                },
            )
        draft_id = result.get("id", "")
        return {"id": f"{self._prefix}:{draft_id}", "status": "draft_created"}

    # -- Discovery ----------------------------------------------------------

    async def discover_mailboxes(self) -> dict:
        """Query ``/me`` to discover available mailboxes.

        Returns a dict with ``primary``, ``aliases``, and ``display_name``.
        """
        data = await self._get("/me", {
            "$select": "mail,otherMails,proxyAddresses,displayName",
        })

        primary = data.get("mail", "")
        display_name = data.get("displayName", "")

        # otherMails is a simple list of email strings
        other_mails = data.get("otherMails") or []

        # proxyAddresses are like "SMTP:user@domain.com" or "smtp:alias@domain.com"
        proxy_addrs = data.get("proxyAddresses") or []
        aliases: list[str] = list(other_mails)
        for pa in proxy_addrs:
            # Strip the protocol prefix
            if ":" in pa:
                addr = pa.split(":", 1)[1]
            else:
                addr = pa
            addr_lower = addr.lower()
            if addr_lower != primary.lower() and addr_lower not in [a.lower() for a in aliases]:
                aliases.append(addr)

        return {
            "primary": primary,
            "aliases": aliases,
            "display_name": display_name,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strip_prefix(prefixed_id: str, prefix: str) -> str:
    """Remove the source prefix from an ID if present."""
    if prefixed_id.startswith(f"{prefix}:"):
        return prefixed_id[len(prefix) + 1:]
    return prefixed_id
