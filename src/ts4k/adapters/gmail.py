"""Gmail adapter — direct Google API via google-api-python-client.

Connects directly to the Gmail API, eliminating the MCP middleman.
Key efficiency wins:
- Batch metadata fetch: 1 list + 1 batch get instead of N+1 calls.
- Field-level selection: only request what we need.
- Structured JSON: no regex parsing of plain text.
- Snippet included in listings for free.

Usage::

    adapter = GmailAdapter(
        GmailAdapterConfig(user_email="alice@gmail.com"),
    )
    async with adapter:
        msgs = await adapter.list_messages("newer_than:1d")
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ts4k.adapters.base import BaseAdapter
from ts4k.core.safe import conform, odata_datetime, require, search_term

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class GmailAdapterConfig:
    """All knobs for the Gmail adapter in one place."""

    user_email: str
    """Google email used for authentication."""

    config_dir: Path | None = None
    """Override for credential directory (default: ~/.config/ts4k)."""

    level: str | None = None
    """Access level: readonly (default), modify, draft."""


# ---------------------------------------------------------------------------
# Response converters — pure functions, easy to test
# ---------------------------------------------------------------------------

# Expected shapes of API payloads (see ``core.safe.conform``).
_PART: dict = {
    "mimeType": str,
    "filename": str,
    "headers": [{"name": str, "value": str}],
    "body": {"data": str, "attachmentId": str, "size": int},
}
_PART["parts"] = [_PART]
_MESSAGE = {
    "id": str, "threadId": str, "snippet": str, "labelIds": [str],
    "internalDate": (str, int), "sizeEstimate": int, "payload": _PART,
}


def _get_header(headers: list[dict], name: str) -> str:
    """Case-insensitive lookup of a header value from Gmail API headers list.

    Gmail API returns headers as ``[{"name": "Subject", "value": "..."}]``.
    """
    name_lower = name.lower()
    for h in headers:
        if h.get("name", "").lower() == name_lower:
            return h.get("value", "")
    return ""


def _decode_body(payload: dict, prefer_html: bool = False) -> str:
    """Extract body text from a Gmail API payload tree.

    Walks the multipart tree, preferring text/plain over text/html unless
    *prefer_html* is set (readable mode wants the HTML part to preserve
    emphasis/tables). Returns raw HTML for text/html parts — the normalize
    pipeline handles HTML-to-text conversion (avoiding double-processing).
    """
    mime_type = payload.get("mimeType", "")

    # Leaf node with data.
    body_data = payload.get("body", {}).get("data")
    if body_data and "multipart" not in mime_type:
        decoded = base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")
        # Return raw text (plain or HTML) — normalize pipeline converts HTML.
        return decoded

    # Multipart: walk parts.
    parts = payload.get("parts", [])
    if not parts:
        return ""

    preferred, fallback = ("text/html", "text/plain") if prefer_html else ("text/plain", "text/html")

    # Search the whole subtree for the preferred type before accepting the
    # fallback — the HTML alternative often nests inside multipart/related.
    return _find_body_part(parts, preferred) or _find_body_part(parts, fallback)


def _is_attachment_part(part: dict) -> bool:
    """True if a payload part is marked as an attachment.

    A filename, or a part-level Content-Disposition: attachment header
    (even with an empty filename), marks the part as an attachment rather
    than message body content. Applies to leaf parts and multipart
    containers alike — an attachment can itself be a multipart document
    (e.g. a forwarded .eml as multipart/related).
    """
    if part.get("filename"):
        return True
    disposition = _get_header(part.get("headers", []), "Content-Disposition")
    return disposition.lower().startswith("attachment")


def _find_body_part(parts: list[dict], mime: str) -> str:
    """Depth-first search for a decodable leaf part of the given MIME type.

    Skips parts marked as attachments (see _is_attachment_part) — both leaf
    candidates and multipart containers, so an attachment that is itself a
    multipart document doesn't have an unmarked child selected as the body.
    """
    for part in parts:
        if part.get("mimeType") == mime and not _is_attachment_part(part):
            body_data = part.get("body", {}).get("data")
            if body_data:
                decoded = base64.urlsafe_b64decode(body_data).decode(
                    "utf-8", errors="replace"
                )
                if decoded:
                    return decoded
    for part in parts:
        if "multipart" in part.get("mimeType", "") and not _is_attachment_part(part):
            text = _find_body_part(part.get("parts", []), mime)
            if text:
                return text
    return ""


def _find_body_part_ref(parts: list[dict], mime: str) -> dict | None:
    """Depth-first search for an acceptable part of the given MIME type.

    Like _find_body_part, but returns the raw part dict instead of decoded
    text, and accepts a part with EITHER body.data OR body.attachmentId.
    Gmail externalizes large bodies — a legitimate (non-attachment) part
    can carry only an attachmentId with no inline data — so a caller with
    API access can fetch the content separately. Same traversal order and
    attachment-subtree skip rules as _find_body_part.
    """
    for part in parts:
        if part.get("mimeType") == mime and not _is_attachment_part(part):
            body = part.get("body", {})
            if body.get("data") or body.get("attachmentId"):
                return part
    for part in parts:
        if "multipart" in part.get("mimeType", "") and not _is_attachment_part(part):
            found = _find_body_part_ref(part.get("parts", []), mime)
            if found is not None:
                return found
    return None


def _extract_attachments(payload: dict) -> list[dict]:
    """Extract attachment metadata from a Gmail API payload tree.

    Returns a list of dicts with ``filename``, ``mime_type``, ``size``.
    Skips inline parts (no filename).  List position is the attachment
    index ``download_media`` takes.
    """
    return [
        {
            "filename": part.get("filename", ""),
            "mime_type": part.get("mimeType", ""),
            "size": part.get("body", {}).get("size", 0),
        }
        for part in _attachment_parts(payload)
    ]


def _attachment_parts(payload: dict) -> list[dict]:
    """Raw payload parts that carry a filename, depth-first."""
    found: list[dict] = []
    for part in payload.get("parts", []):
        if part.get("filename", ""):
            found.append(part)
        # Recurse into nested multipart.
        if "multipart" in part.get("mimeType", ""):
            found.extend(_attachment_parts(part))
    return found


def _internal_date_to_iso(internal_date: str | int | None) -> str:
    """Convert Gmail internalDate (epoch ms) to ISO-8601 string."""
    if internal_date is None:
        return ""
    try:
        epoch_ms = int(internal_date)
        dt = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, OSError, OverflowError):
        return ""


def _msg_to_headers(msg: dict, prefix: str) -> dict:
    """Convert a Gmail API message (metadata format) to a listing dict.

    Returns dict with: id, thread_id, from, subject, date, snippet, source.
    """
    msg = require(msg, _MESSAGE, "message")
    headers = msg.get("payload", {}).get("headers", [])
    msg_id = msg.get("id", "")
    thread_id = msg.get("threadId", "")

    size_estimate = msg.get("sizeEstimate")

    result = {
        "id": f"{prefix}:{msg_id}",
        "raw_id": msg_id,
        "thread_id": f"{prefix}:{thread_id}",
        "raw_thread_id": thread_id,
        "from": _get_header(headers, "From"),
        "subject": _get_header(headers, "Subject"),
        "date": _internal_date_to_iso(msg.get("internalDate")),
        "snippet": msg.get("snippet", ""),
        "source": prefix,
        "unread": "UNREAD" in msg.get("labelIds", []),
    }
    if size_estimate:
        from ts4k.core.format import estimate_size
        result["size"] = estimate_size(size_estimate)
    return result


def _msg_to_full(msg: dict, prefix: str, prefer_html: bool = False) -> dict:
    """Convert a Gmail API message (full format) to a complete message dict.

    Returns dict with: id, from, subject, date, body, and optional
    to, cc, message_id, attachments.
    """
    msg = require(msg, _MESSAGE, "message")
    payload = msg.get("payload", {})
    headers = payload.get("headers", [])
    msg_id = msg.get("id", "")

    result: dict[str, Any] = {
        "id": f"{prefix}:{msg_id}",
        "raw_id": msg_id,
        "thread_id": f"{prefix}:{msg.get('threadId', '')}",
        "from": _get_header(headers, "From"),
        "subject": _get_header(headers, "Subject"),
        "date": _internal_date_to_iso(msg.get("internalDate")),
        "body": _decode_body(payload, prefer_html=prefer_html),
        "source": prefix,
        "unread": "UNREAD" in msg.get("labelIds", []),
    }

    to = _get_header(headers, "To")
    if to:
        result["to"] = to
    cc = _get_header(headers, "Cc")
    if cc:
        result["cc"] = cc
    message_id = _get_header(headers, "Message-ID")
    if not message_id:
        message_id = _get_header(headers, "Message-Id")
    if message_id:
        result["message_id"] = message_id

    attachments = _extract_attachments(payload)
    if attachments:
        result["attachments"] = attachments

    return result


def _thread_to_dict(thread: dict, prefix: str) -> dict:
    """Convert a Gmail API thread (full format) to a thread dict.

    Returns dict with: thread_id, subject, message_count, messages.
    """
    thread = require(thread, {"id": str, "messages": [_MESSAGE]}, "thread")
    thread_id = thread.get("id", "")
    messages_raw = thread.get("messages", [])

    messages = []
    subject = ""
    for i, msg in enumerate(m for m in messages_raw if m.get("id")):
        full = _msg_to_full(msg, prefix)
        full["index"] = i + 1
        if i == 0 and full.get("subject"):
            subject = full["subject"]
        messages.append(full)

    return {
        "thread_id": f"{prefix}:{thread_id}",
        "subject": subject,
        "message_count": len(messages),
        "messages": messages,
    }


# Thread action -> (modify body key, label ID, result status).
_THREAD_LABEL_OPS: dict[str, tuple[str, str, str]] = {
    "archive": ("removeLabelIds", "INBOX", "archived"),
    "unarchive": ("addLabelIds", "INBOX", "unarchived"),
    "read": ("removeLabelIds", "UNREAD", "marked_read"),
    "unread": ("addLabelIds", "UNREAD", "marked_unread"),
}


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class GmailAdapter(BaseAdapter):
    """Gmail adapter using direct Google API calls."""

    def __init__(self, config: GmailAdapterConfig, prefix: str = "g") -> None:
        self._config = config
        self._prefix = prefix
        self._service = None
        from ts4k.core.levels import parse_level
        self._access_level = parse_level(config.level)

    # -- BaseAdapter properties/lifecycle -----------------------------------

    @property
    def source_prefix(self) -> str:
        return self._prefix

    async def connect(self) -> None:
        """Build Gmail API service via OAuth credentials."""
        if self._service is not None:
            return  # already connected

        from ts4k.auth.google import build_gmail_service, union_scopes_for_email
        from ts4k.core.levels import scopes_for

        # Request the per-email scope union: gmail and gcal share one token
        # per email, so a narrow request would clobber sibling access on re-auth.
        # No calendar.readonly extra here — that's an auth-time convenience;
        # forcing it would flag --no-calendar tokens as under-scoped.
        scopes = scopes_for("gmail", self._access_level)
        scopes.extend(
            s for s in union_scopes_for_email(
                self._config.user_email, include_calendar_readonly=False,
            )
            if s not in scopes
        )
        self._service = await asyncio.to_thread(
            build_gmail_service,
            self._config.user_email,
            config_dir=self._config.config_dir,
            scopes=scopes,
        )
        logger.info("GmailAdapter connected for %s (level=%s)",
                    self._config.user_email, self._access_level.name.lower())

    async def disconnect(self) -> None:
        """Close the Gmail API service."""
        if self._service is not None:
            try:
                self._service.close()
            except Exception:
                pass
            self._service = None
            logger.info("GmailAdapter disconnected")

    # Context manager support ------------------------------------------------

    async def __aenter__(self) -> GmailAdapter:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    # -- Internal helpers ----------------------------------------------------

    def _require_service(self):
        if self._service is None:
            raise RuntimeError(
                "GmailAdapter is not connected. Call connect() or use "
                "'async with adapter:' first."
            )
        return self._service

    _BATCH_CHUNK_SIZE = 25
    _BATCH_PAUSE_SECS = 0.2
    _RETRY_PAUSE_SECS = 0.5

    # -- BaseAdapter data methods -------------------------------------------

    async def whatsnew(
        self,
        since: str | None = None,
        sender: str | None = None,
        domain: str | None = None,
        count: int = 200,
    ) -> list[dict]:
        """Search for recent messages.

        Uses Gmail search syntax: ``newer_than:1d`` by default, or
        ``after:<epoch>`` when *since* is given.
        """
        if since:
            # Epoch seconds or an ISO timestamp — nothing that could append
            # search operators of its own.
            if not (since.isascii() and since.isdigit()):
                odata_datetime(since)
            query = f"after:{since}"
        else:
            query = "newer_than:1d"
        return await self.list_messages(
            query=query, count=count, sender=sender, domain=domain
        )

    async def list_messages(
        self,
        query: str | None = None,
        count: int = 20,
        page_token: str | None = None,
        sender: str | None = None,
        domain: str | None = None,
    ) -> list[dict]:
        """Search Gmail and return a list of message-header dicts.

        Three-step efficient fetch:
        1. messages.list() -> IDs only
        2. Check cache — hits go straight to results
        3. Chunked batch messages.get(format=metadata) for cache misses
        """
        from ts4k.state import cache

        service = self._require_service()

        # Build effective query with sender/domain filters.
        parts = []
        if query:
            parts.append(query)
        # A sender/domain is one search token; whitespace or quotes in it
        # would append operators of their own and widen the search.
        if sender:
            parts.append(f"from:{search_term(sender, 'sender')}")
        elif domain:
            parts.append(f"from:@{search_term(domain, 'domain')}")
        effective_query = " ".join(parts) if parts else "in:inbox"

        # Step 1: Get message IDs.
        list_args: dict[str, Any] = {
            "userId": "me",
            "q": effective_query,
            "maxResults": count,
        }
        if page_token:
            list_args["pageToken"] = page_token

        list_result = await asyncio.to_thread(
            lambda: service.users().messages().list(**list_args).execute()
        )

        list_result = require(
            list_result, {"messages": [{"id": str}], "nextPageToken": str},
            "message list",
        )
        message_ids = [m["id"] for m in list_result.get("messages", []) if m.get("id")]
        if not message_ids:
            return []

        # Step 2: Check cache — hits skip the batch fetch.
        header_dicts: list[dict] = []
        uncached_ids: list[str] = []

        for msg_id in message_ids:
            prefixed = f"{self._prefix}:{msg_id}"
            # Validate against this account — an unchecked hit could return
            # a header cached under a previous account on the same prefix,
            # which callers would then restamp with the new identity. Must
            # mirror the form commands._mailbox_identity builds for gmail.
            cached = cache.get_header(
                prefixed, mailbox=f"gmail:{self._config.user_email}"
            )
            if cached is not None:
                header_dicts.append(cached)
            else:
                uncached_ids.append(msg_id)

        # Step 3: Chunked batch fetch for cache misses.
        if uncached_ids:
            fetched = await self._chunked_batch_fetch(service, uncached_ids)
            header_dicts.extend(fetched)

        # Sort by date descending (internalDate order).
        header_dicts.sort(key=lambda m: m.get("date", ""), reverse=True)

        # Attach pagination token.
        next_token = list_result.get("nextPageToken")
        if next_token and header_dicts:
            header_dicts[-1]["_next_page_token"] = next_token

        return header_dicts

    async def _chunked_batch_fetch(
        self, service: Any, msg_ids: list[str]
    ) -> list[dict]:
        """Fetch message metadata in chunks, with retry on 429 errors.

        Splits *msg_ids* into chunks of ``_BATCH_CHUNK_SIZE``, pausing
        between chunks to stay under rate limits.  Messages that receive
        a 429 response are retried once after a longer pause.
        """
        all_headers: list[dict] = []

        for chunk_idx in range(0, len(msg_ids), self._BATCH_CHUNK_SIZE):
            if chunk_idx > 0:
                await asyncio.sleep(self._BATCH_PAUSE_SECS)

            chunk = msg_ids[chunk_idx : chunk_idx + self._BATCH_CHUNK_SIZE]
            headers, failed_ids = await self._batch_fetch_chunk(service, chunk)
            all_headers.extend(headers)

            # Retry 429-failed IDs once.
            if failed_ids:
                logger.info(
                    "Retrying %d message(s) after 429: %s",
                    len(failed_ids),
                    failed_ids,
                )
                await asyncio.sleep(self._RETRY_PAUSE_SECS)
                retry_headers, still_failed = await self._batch_fetch_chunk(
                    service, failed_ids
                )
                all_headers.extend(retry_headers)
                if still_failed:
                    logger.warning(
                        "Failed to fetch %d message(s) after retry: %s",
                        len(still_failed),
                        still_failed,
                    )

        return all_headers

    async def _batch_fetch_chunk(
        self, service: Any, msg_ids: list[str]
    ) -> tuple[list[dict], list[str]]:
        """Fetch a single batch chunk of message metadata.

        Returns ``(header_dicts, failed_ids)`` where *failed_ids* are
        message IDs that received a 429 response and should be retried.
        """
        results: list[dict] = []
        failed_ids: list[str] = []
        id_map: dict[str, str] = {}

        def _batch_callback(request_id, response, exception):
            if exception is not None:
                resp = getattr(exception, "resp", None)
                if resp is not None and resp.status == 429:
                    failed_ids.append(id_map[request_id])
                else:
                    logger.warning(
                        "Batch metadata fetch error for %s: %s",
                        id_map.get(request_id, request_id),
                        exception,
                    )
            else:
                results.append(response)

        batch = service.new_batch_http_request(callback=_batch_callback)
        for i, msg_id in enumerate(msg_ids):
            req_id = str(i)
            id_map[req_id] = msg_id
            batch.add(
                service.users().messages().get(
                    userId="me",
                    id=msg_id,
                    format="metadata",
                    metadataHeaders=["Subject", "From", "Date", "To"],
                ),
                request_id=req_id,
            )
        await asyncio.to_thread(batch.execute)

        header_dicts = [
            _msg_to_headers(msg, self._prefix)
            for msg in conform(results, [_MESSAGE]) if msg.get("id")
        ]
        return header_dicts, failed_ids

    async def read_message(self, msg_id: str, prefer_html: bool = False) -> dict:
        """Fetch a single message by its ts4k prefixed ID (``g:XXXX``)."""
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)

        msg = await asyncio.to_thread(
            lambda: service.users().messages().get(
                userId="me",
                id=raw_id,
                format="full",
            ).execute()
        )
        msg = require(msg, _MESSAGE, "message")
        if not msg.get("id"):
            raise ValueError("malformed message response")
        full = _msg_to_full(msg, self._prefix, prefer_html=prefer_html)

        # Resolve an externalized preferred body part. The preferred part's
        # own storage decides — not whatever fallback _decode_body picked
        # (in plain mode that fallback can be nonempty raw HTML, which
        # would wrongly skip resolving an externalized plain part). The
        # normal compact path stays off the attachments endpoint because
        # an inline plain part has data and needs no fetch.
        preferred_mime = "text/html" if prefer_html else "text/plain"
        # Search from the root payload itself, not just its parts — a
        # non-multipart message can BE a leaf whose body was
        # externalized to an attachmentId.
        preferred_part = _find_body_part_ref([msg.get("payload", {})], preferred_mime)
        if preferred_part is not None:
            body = preferred_part.get("body", {})
            attachment_id = body.get("attachmentId")
            if attachment_id and not body.get("data"):
                # Gmail externalized this part — fetch it via the
                # attachments endpoint instead of settling for an
                # empty or fallback body.
                try:
                    attachment = await asyncio.to_thread(
                        lambda: service.users().messages().attachments().get(
                            userId="me", messageId=raw_id, id=attachment_id,
                        ).execute()
                    )
                    data = attachment.get("data")
                    if data:
                        full["body"] = base64.urlsafe_b64decode(data).decode(
                            "utf-8", errors="replace"
                        )
                except Exception:
                    logger.warning(
                        "Failed to fetch externalized %s body for %s",
                        preferred_mime, msg_id, exc_info=True,
                    )

        return full

    async def read_thread(self, thread_id: str) -> dict:
        """Fetch a full thread by its ts4k prefixed ID (``g:XXXX``)."""
        service = self._require_service()
        raw_id = self._strip_prefix(thread_id)

        thread = await asyncio.to_thread(
            lambda: service.users().threads().get(
                userId="me",
                id=raw_id,
                format="full",
            ).execute()
        )
        return _thread_to_dict(thread, self._prefix)

    async def download_media(self, msg_id: str, attachment_index: int = 0) -> dict:
        """Download attachment *attachment_index* of a message into the media store.

        Order matches the ``attachments`` list of :meth:`read_message`.  The
        listed size is checked before any bytes are fetched and the decoded
        size again while writing.  Returns the ``BaseAdapter.download_media``
        dict; ``file_path`` is already inside ts4k's media store.
        """
        from ts4k.core.safe import quote_path_segment
        from ts4k.state import media

        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        # The client library encodes path params but passes "." / ".." on.
        quote_path_segment(raw_id)

        msg = await asyncio.to_thread(
            lambda: service.users().messages().get(
                userId="me", id=raw_id, format="full",
            ).execute()
        )
        msg = require(msg, _MESSAGE, "message")
        parts = _attachment_parts(msg.get("payload", {}))
        err = media.check_attachment_index(attachment_index, [
            (p.get("filename", ""), p.get("body", {}).get("size", 0)) for p in parts
        ])
        if err:
            return {"success": False, "file_path": None, "message": err}
        part = parts[attachment_index]
        body = part.get("body", {})
        limit = media.MAX_ATTACHMENT_BYTES
        if int(body.get("size") or 0) > limit:
            return {"success": False, "file_path": None,
                    "message": media.too_large_message(limit)}

        data = body.get("data")
        if not data:
            attachment_id = body.get("attachmentId", "")
            quote_path_segment(attachment_id)
            fetched = await asyncio.to_thread(
                lambda: service.users().messages().attachments().get(
                    userId="me", messageId=raw_id, id=attachment_id,
                ).execute()
            )
            data = require(fetched, {"data": str}, "attachment").get("data", "")
        try:
            with media.MediaWriter(msg_id, part.get("filename", ""), limit) as out:
                out.write(base64.urlsafe_b64decode(data))
        except media.AttachmentTooLarge as exc:
            return {"success": False, "file_path": None, "message": str(exc)}
        return {
            "success": True, "file_path": str(out.path), "message": "",
            "filename": part.get("filename", ""), "mime_type": part.get("mimeType", ""),
        }

    # -- Mailbox stats -------------------------------------------------------

    _STATS_LABELS = [
        ("INBOX", "Inbox"),
        ("CATEGORY_PERSONAL", "Primary"),
        ("CATEGORY_SOCIAL", "Social"),
        ("CATEGORY_PROMOTIONS", "Promotions"),
        ("CATEGORY_UPDATES", "Updates"),
        ("CATEGORY_FORUMS", "Forums"),
        ("SPAM", "Spam"),
        ("TRASH", "Trash"),
    ]

    async def mailbox_stats(self) -> dict | None:
        """Return live label counts via batch labels.get() calls."""
        service = self._require_service()

        results: dict[str, dict] = {}
        errors: list[str] = []

        def _batch_callback(request_id, response, exception):
            if exception is not None:
                errors.append(f"{request_id}: {exception}")
            else:
                results[request_id] = response

        batch = service.new_batch_http_request(callback=_batch_callback)
        for label_id, _display in self._STATS_LABELS:
            batch.add(
                service.users().labels().get(userId="me", id=label_id),
                request_id=label_id,
            )
        await asyncio.to_thread(batch.execute)

        if errors:
            for err in errors:
                logger.warning("Label stats fetch error: %s", err)

        labels = []
        for label_id, display_name in self._STATS_LABELS:
            if label_id in results:
                resp = results[label_id]
                labels.append({
                    "name": display_name,
                    "total": resp.get("messagesTotal", 0),
                    "unread": resp.get("messagesUnread", 0),
                })

        return {"provider": "gmail", "labels": labels}

    # -- Management methods (require level >= MODIFY) -----------------------

    def _check_modify(self, operation: str) -> None:
        from ts4k.core.levels import AccessLevel, check_level
        check_level(self._access_level, AccessLevel.MODIFY, operation)

    async def archive_message(self, msg_id: str) -> dict:
        self._check_modify("archive")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        await asyncio.to_thread(
            lambda: service.users().messages().modify(
                userId="me", id=raw_id,
                body={"removeLabelIds": ["INBOX"]}
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "archived"}

    async def unarchive_message(self, msg_id: str) -> dict:
        self._check_modify("unarchive")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        await asyncio.to_thread(
            lambda: service.users().messages().modify(
                userId="me", id=raw_id,
                body={"addLabelIds": ["INBOX"]}
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "unarchived"}

    async def _resolve_label_id(self, label_name: str, create: bool = True) -> str:
        """Find a label ID by name, optionally creating it if missing."""
        service = self._require_service()
        result = await asyncio.to_thread(
            lambda: service.users().labels().list(userId="me").execute()
        )
        for lbl in result.get("labels", []):
            if lbl.get("name", "").lower() == label_name.lower():
                return lbl["id"]
        if not create:
            raise ValueError(f"Label {label_name!r} not found")
        new_label = await asyncio.to_thread(
            lambda: service.users().labels().create(
                userId="me",
                body={"name": label_name, "labelListVisibility": "labelShow",
                      "messageListVisibility": "show"}
            ).execute()
        )
        return new_label["id"]

    async def label_message(self, msg_id: str, label: str) -> dict:
        self._check_modify("label")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        label_id = await self._resolve_label_id(label, create=True)
        await asyncio.to_thread(
            lambda: service.users().messages().modify(
                userId="me", id=raw_id,
                body={"addLabelIds": [label_id]}
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "labeled", "label": label}

    async def unlabel_message(self, msg_id: str, label: str) -> dict:
        self._check_modify("unlabel")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        label_id = await self._resolve_label_id(label, create=False)
        await asyncio.to_thread(
            lambda: service.users().messages().modify(
                userId="me", id=raw_id,
                body={"removeLabelIds": [label_id]}
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "unlabeled", "label": label}

    async def mark_read(self, msg_id: str) -> dict:
        self._check_modify("mark_read")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        await asyncio.to_thread(
            lambda: service.users().messages().modify(
                userId="me", id=raw_id,
                body={"removeLabelIds": ["UNREAD"]}
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "marked_read"}

    async def mark_unread(self, msg_id: str) -> dict:
        self._check_modify("mark_unread")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        await asyncio.to_thread(
            lambda: service.users().messages().modify(
                userId="me", id=raw_id,
                body={"addLabelIds": ["UNREAD"]}
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "marked_unread"}

    async def trash_message(self, msg_id: str) -> dict:
        self._check_modify("trash")
        service = self._require_service()
        raw_id = self._strip_prefix(msg_id)
        await asyncio.to_thread(
            lambda: service.users().messages().trash(
                userId="me", id=raw_id,
            ).execute()
        )
        return {"id": f"{self._prefix}:{raw_id}", "status": "trashed"}

    async def modify_thread(
        self, thread_id: str, action: str, label: str | None = None
    ) -> dict:
        """Apply *action* to every message in a thread with one API call.

        Gmail shows a thread in the inbox while *any* of its messages carries
        INBOX, so per-message archiving leaves threads behind — threads.modify
        covers the whole conversation.
        """
        self._check_modify(action)
        service = self._require_service()
        raw_id = self._strip_prefix(thread_id)
        result = {"id": f"{self._prefix}:{raw_id}"}

        if action == "trash":
            await asyncio.to_thread(
                lambda: service.users().threads().trash(
                    userId="me", id=raw_id,
                ).execute()
            )
            return {**result, "status": "trashed"}

        if action in ("label", "unlabel"):
            if not label:
                raise ValueError(f"{action} requires a label")
            label_id = await self._resolve_label_id(label, create=action == "label")
            key = "addLabelIds" if action == "label" else "removeLabelIds"
            status = "labeled" if action == "label" else "unlabeled"
            result["label"] = label
        elif action in _THREAD_LABEL_OPS:
            key, label_id, status = _THREAD_LABEL_OPS[action]
        else:
            raise ValueError(f"Action {action!r} is not supported at thread level")

        await asyncio.to_thread(
            lambda: service.users().threads().modify(
                userId="me", id=raw_id, body={key: [label_id]},
            ).execute()
        )
        return {**result, "status": status}

    async def list_labels(self) -> list[dict]:
        self._check_modify("list_labels")
        service = self._require_service()
        result = await asyncio.to_thread(
            lambda: service.users().labels().list(userId="me").execute()
        )
        return [
            {"id": lbl["id"], "name": lbl.get("name", ""), "type": lbl.get("type", "")}
            for lbl in result.get("labels", [])
        ]

    async def create_label(self, name: str) -> dict:
        self._check_modify("create_label")
        label_id = await self._resolve_label_id(name, create=True)
        return {"id": label_id, "name": name, "status": "created"}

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
        """Create a Gmail draft. Does NOT send.

        When reply_to_message_id is provided, fetches the original message
        to set threading headers and blockquote the original body.
        """
        from email.mime.text import MIMEText

        self._check_draft("create_draft")
        service = self._require_service()

        thread_id = None
        in_reply_to = None
        references = None
        quoted_body = body

        if reply_to_message_id:
            raw_orig_id = self._strip_prefix(reply_to_message_id)
            orig = await asyncio.to_thread(
                lambda: service.users().messages().get(
                    userId="me", id=raw_orig_id, format="full",
                ).execute()
            )
            orig_headers = orig.get("payload", {}).get("headers", [])
            thread_id = orig.get("threadId")
            in_reply_to = _get_header(orig_headers, "Message-ID")
            references = _get_header(orig_headers, "References")
            if references and in_reply_to:
                references = f"{references} {in_reply_to}"
            elif in_reply_to:
                references = in_reply_to

            # Auto-add Re: if not present
            if not subject.lower().startswith("re:"):
                orig_subject = _get_header(orig_headers, "Subject")
                subject = f"Re: {orig_subject}" if orig_subject else subject

            # Build blockquote
            orig_from = _get_header(orig_headers, "From")
            orig_date = _get_header(orig_headers, "Date")
            orig_body = _decode_body(orig.get("payload", {}))
            # Strip HTML if needed
            if "<" in orig_body and ">" in orig_body:
                from ts4k.core.normalize import _html_to_text
                orig_body = _html_to_text(orig_body)
            quoted_lines = "\n".join(f"> {line}" for line in orig_body.strip().split("\n"))
            quoted_body = (
                f"{body}\n\n"
                f"On {orig_date}, {orig_from} wrote:\n"
                f"{quoted_lines}"
            )

        msg = MIMEText(quoted_body)
        msg["to"] = to
        msg["subject"] = subject
        msg["from"] = self._config.user_email
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        draft_body: dict = {"message": {"raw": raw}}
        if thread_id:
            draft_body["message"]["threadId"] = thread_id

        result = await asyncio.to_thread(
            lambda: service.users().drafts().create(
                userId="me", body=draft_body,
            ).execute()
        )
        draft_id = result.get("id", "")
        return {"id": f"{self._prefix}:{draft_id}", "status": "draft_created"}

    # -- Helpers -------------------------------------------------------------

    def _strip_prefix(self, prefixed_id: str) -> str:
        """Remove the ``g:`` prefix if present, returning the raw ID."""
        if prefixed_id.startswith(f"{self.source_prefix}:"):
            return prefixed_id[len(self.source_prefix) + 1 :]
        return prefixed_id
