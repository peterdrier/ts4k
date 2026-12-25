"""Message commands — fetch pipeline, whatsnew/get/thread/list, draft and send."""

from __future__ import annotations

import asyncio
import inspect
import json as _json
import logging
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ts4k.commands.registry import (
    CommandResult,
    _ensure_sources,
    _mailbox_identity,
    _make_adapter,
    _prefix_from_id,
    _resolve_prefixes,
    get_spec,
)
from ts4k.core.extract import ExtractError, extract_text
from ts4k.core.filter import apply_filters
from ts4k.core.format import (
    collapse_threads,
    format_listing,
    format_message,
    format_thread,
    format_thread_listing,
)
from ts4k.core.normalize import normalize, normalize_headers
from ts4k.state import cache, filters, media, sources, stats
from ts4k.state.refs import RefTable, message_ref_id

logger = logging.getLogger("ts4k")


# ---------------------------------------------------------------------------
# Pipeline helpers
# ---------------------------------------------------------------------------


def _normalize_message(msg: dict, mode: str = "compact") -> dict:
    """Run the normalizer on a message dict (body + headers)."""
    result = dict(msg)

    if result.get("body"):
        result["body"] = normalize(result["body"], mode=mode)

    headers_to_norm = {}
    for key in ("from", "to", "cc", "date", "subject"):
        if key in result:
            headers_to_norm[key] = result[key]

    if headers_to_norm:
        normed = normalize_headers(headers_to_norm)
        result.update(normed)

    return result


def _normalize_thread(thread: dict) -> dict:
    """Normalize all messages in a thread."""
    result = dict(thread)
    result["messages"] = [_normalize_message(m) for m in thread.get("messages", [])]

    if result.get("subject"):
        normed = normalize_headers({"subject": result["subject"]})
        result["subject"] = normed.get("subject", result["subject"])

    return result


def _since_to_gmail_query(since: str | None, prefix: str = "g") -> str:
    """Convert a --since value to a Gmail search query fragment."""
    if since is None:
        return "newer_than:1d"

    if len(since) >= 2 and since[-1] in ("d", "h") and since[:-1].isdigit():
        return f"newer_than:{since}"

    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        return f"after:{int(dt.timestamp())}"
    except ValueError:
        pass

    return since


def _since_to_iso(since: str | None, prefix: str) -> str | None:
    """Convert a --since value to an ISO timestamp for adapters that take ISO."""
    if since is None:
        return None

    # Support relative time: Nd (days) and Nh (hours)
    if len(since) >= 2 and since[-1] in ("d", "h") and since[:-1].isdigit():
        n = int(since[:-1])
        delta = timedelta(days=n) if since[-1] == "d" else timedelta(hours=n)
        dt = datetime.now(timezone.utc) - delta
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    return since


def _utc_to_gmail_query(since: str | None) -> str:
    """Convert a UTC ISO timestamp to a Gmail ``after:EPOCH`` query fragment.

    Returns ``"newer_than:1d"`` if *since* is None.
    """
    if since is None:
        return "newer_than:1d"
    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        return f"after:{int(dt.timestamp())}"
    except ValueError:
        return "newer_than:1d"


def _resolve_since_to_utc(since: str | None) -> str | None:
    """Convert a relative time or ISO string to a UTC ISO timestamp.

    Accepts ``"2d"``, ``"6h"``, an ISO timestamp, or ``"all"`` (returns None).
    Returns None if *since* is None (caller decides default).
    """
    if since is None:
        return None
    if since.lower() == "all":
        return None
    # Relative: Nd, Nh, or Nw
    if len(since) >= 2 and since[-1] in ("d", "h", "w") and since[:-1].isdigit():
        n = int(since[:-1])
        unit = since[-1]
        if unit == "w":
            delta = timedelta(weeks=n)
        elif unit == "d":
            delta = timedelta(days=n)
        else:
            delta = timedelta(hours=n)
        dt = datetime.now(timezone.utc) - delta
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    # Assume ISO. Message dates are always Z-normalized and compared
    # lexically, so an explicit UTC offset (e.g. "…T12:00:00-04:00") must
    # be converted to UTC here or every downstream comparison applies the
    # wrong cutoff. Naive timestamps and bare dates already compare
    # correctly against Z strings and pass through unchanged.
    try:
        dt = datetime.fromisoformat(since)
    except ValueError:
        return since
    if dt.tzinfo is None:
        return since
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _raw_bytes(messages: list[dict]) -> int:
    """Estimate raw bytes from message dicts (pre-format size)."""
    return sum(len(_json.dumps(m).encode("utf-8")) for m in messages)


def _record_stats(command: str, messages: list[dict], output: str) -> None:
    """Record stats for a batch of messages grouped by source."""
    out_bytes = len(output.encode("utf-8"))
    by_source: dict[str, list[dict]] = {}
    for msg in messages:
        src = msg.get("source", "") or ""
        if not src and "id" in msg:
            mid = msg["id"]
            src = mid.split(":")[0] if ":" in mid else ""
        by_source.setdefault(src, []).append(msg)

    for source, msgs in by_source.items():
        raw = _raw_bytes(msgs)
        proportion = len(msgs) / len(messages) if messages else 0
        stats.record(
            command=command,
            source=source or "?",
            bytes_in=raw,
            bytes_out=round(out_bytes * proportion),
            messages=len(msgs),
        )


# ---------------------------------------------------------------------------
# Ref resolution
# ---------------------------------------------------------------------------


def _resolve_ref(id_or_ref: str, ref_table: RefTable | None) -> str:
    """Translate ``N`` or ``#N`` to a real ID via *ref_table*, or pass through."""
    if ref_table is not None and (id_or_ref.startswith("#") or id_or_ref.isdigit()):
        resolved = ref_table.resolve(id_or_ref)
        if resolved is not None:
            return resolved
    return id_or_ref


def _no_messages_error(prefix: str, cfg: dict[str, Any]) -> str | None:
    """Refusal text for a calendar or contacts source asked for a message."""
    spec = get_spec(cfg.get("provider", ""))
    if spec is None or spec.messaging:
        return None
    return f"Source {prefix!r} ({spec.label}) has no messages."


# ---------------------------------------------------------------------------
# Parallel adapter helpers
# ---------------------------------------------------------------------------


def _matches_post_filters(
    msg: dict, query: str | None = None,
    sender: str | None = None, domain: str | None = None,
) -> bool:
    """Client-side backstop so listing filters always stack (ts4k#105).

    Adapters apply *sender*/*domain*/*query* server-side where they can, but
    support is adapter-specific — WhatsApp's whatsnew ignores all three, so
    without this backstop those filters silently vanish on the time-aware
    fetch path.  ``from`` is normalized to a bare email address for mail
    sources, so *sender*/*domain* naturally exclude sources whose senders
    have no email address (e.g. WhatsApp chat names) rather than matching
    vacuously.
    """
    frm = msg.get("from", "").lower()
    if sender and sender.lower() not in frm:
        return False
    if domain:
        # Require an actual email address — a plain sender name that merely
        # ends in ".domain" (e.g. an HTTP source named "alerts.example.com")
        # must not match. Compare only the address's domain component.
        if "@" not in frm:
            return False
        d = domain.lower().lstrip("@")
        addr_domain = frm.rsplit("@", 1)[1].strip("> ")
        if not (addr_domain == d or addr_domain.endswith("." + d)):
            return False
    if query:
        q = query.lower()
        if not any(
            q in str(msg.get(k, "")).lower()
            for k in ("from", "subject", "snippet")
        ):
            return False
    return True


async def _poll_whatsapp(
    prefix: str, cfg: dict, since: str, count: int, delivered: dict[str, str],
    sender: str | None, domain: str | None, filter_config: dict | None,
) -> list[dict]:
    """Fetch enough *unseen* rows to see truncation, even across bridge pages."""
    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        raise RuntimeError("WhatsApp source unavailable")
    if since in delivered.values():
        # Bridge 'after' is exclusive, with one-second precision. Replay
        # the boundary so a later arrival in the same second is visible.
        since = (datetime.fromisoformat(since) - timedelta(seconds=1)).isoformat()
    result = []
    async with adapter:
        await adapter.require_connected()
        async for page in adapter.message_pages(since, max(200, count + len(delivered) + 1)):
            batch = []
            for entry in page:
                if message_ref_id(entry) in delivered:
                    continue
                msg = _normalize_message(entry)
                msg.setdefault("snippet", msg.get("body", ""))
                if _matches_post_filters(msg, sender=sender, domain=domain):
                    batch.append(msg)
            result.extend(apply_filters(batch, filter_config) if filter_config else batch)
            if len(result) > count:
                break
    return result


async def _fetch_for_source(
    prefix: str, cfg: dict[str, Any], since: str | None, count: int,
    sender: str | None = None, domain: str | None = None,
    query: str | None = None,
) -> list[dict]:
    """Fetch new messages from a single source.

    *since* must be a resolved UTC ISO timestamp (or None for no bound).
    Returns normalized message dicts.
    """
    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return []

    provider = cfg.get("provider", "").lower()
    try:
        async with adapter:
            # Over-fetch past count so the aggregation layer can see
            # truncation (has_more / watermark direction). Everything
            # fetched is returned; _fetch_messages truncates to count.
            # Providers whose list_messages defines its own query semantics
            # (GitHub search syntax; WhatsApp chat:<jid> lookups and
            # bridge-side content search) that a header-substring backstop
            # cannot emulate — whatsnew on these adapters ignores query
            # entirely, so with --since the query would silently match
            # nothing. Search natively; the time bound is applied
            # client-side below.
            native_search = provider in ("github", "whatsapp") and query is not None
            if provider == "gmail":
                gmail_query = _utc_to_gmail_query(since)
                if query:
                    # Gmail search terms AND together, so the user query
                    # rides the same server-side search as the time bound.
                    gmail_query = f"{query} {gmail_query}"
                listing = await adapter.list_messages(
                    query=gmail_query, count=count + 1,
                    sender=sender, domain=domain,
                )
            elif native_search:
                listing = await adapter.list_messages(
                    query=query, count=count + 1, sender=sender, domain=domain,
                )
            else:
                listing = await adapter.whatsnew(
                    since=since, sender=sender, domain=domain,
                    count=max(count + 1, 200),
                )

            if not listing:
                return []
            messages = []
            for entry in listing:
                msg = _normalize_message(entry)
                msg.setdefault("source", prefix)
                # WhatsApp entries carry their preview text in `body` (no
                # separate snippet fetch, unlike Gmail/O365's snippet-only
                # listing calls) — without this, format_listing has nothing
                # to show and WhatsApp rows render with no preview at all.
                msg.setdefault("snippet", msg.get("body", ""))
                cache.store_message(
                    msg.get("id", ""), msg, provider=provider,
                    mailbox=_mailbox_identity(cfg),
                )
                messages.append(msg)
            # Gmail, GitHub, and WhatsApp matched *query* natively (full-text
            # / search syntax invisible to the backstop) — re-filtering it
            # here would drop legitimate matches.
            native_query = provider == "gmail" or native_search
            results = []
            for m in messages:
                if native_search and since and m.get("date", "") < since:
                    continue
                if not _matches_post_filters(
                    m, query=None if native_query else query,
                    sender=sender, domain=domain,
                ):
                    continue
                results.append(m)
            return results

    except Exception as exc:
        logger.warning("[%s] adapter failed: %s", prefix, exc)
        return []


def _format_rows(
    messages: list[dict],
    fmt: str,
    ref_table: RefTable | None,
    threads: bool,
) -> tuple[str, dict[str, int] | None]:
    """Format a listing, collapsing to one row per thread when *threads*.

    Returns ``(output, ref_map)``.  In thread mode the refs are assigned to
    the collapsed rows, so they resolve to threads rather than messages.
    """
    rows = collapse_threads(messages) if threads else messages
    ref_map = ref_table.assign(rows) if ref_table else None
    if threads:
        return format_thread_listing(rows, fmt=fmt, ref_map=ref_map), ref_map
    return format_listing(rows, fmt=fmt, ref_map=ref_map), ref_map


async def _fetch_messages(
    since: dict[str, str | None],
    count: int = 20,
    source: str | None = None,
    fmt: str = "pipe",
    filter: bool = False,
    ref_table: RefTable | None = None,
    stat_cmd: str = "wn",
    sender: str | None = None,
    domain: str | None = None,
    query: str | None = None,
    threads: bool = False,
    delivered: dict[str, dict[str, str]] | None = None,
) -> CommandResult:
    """Shared fetch layer — parallel fetch, collate, format.

    Args:
        since: Mapping of source prefix to resolved UTC ISO timestamp
               (or None for default/no bound).
        count: Maximum messages to return.
        source: Original source arg (for error messages).
        fmt: Output format (pipe, json, xml).
        filter: Whether to apply skip filters.
        ref_table: Optional ref table for short refs.
        stat_cmd: Stats command label (``"wn"`` or ``"l"``).
        query: Free-text filter — server-side for Gmail, client-side
               backstop for the rest (see ``_matches_post_filters``).
        threads: Collapse the fetched messages into one row per thread.

    Returns a CommandResult with ``_messages`` populated (the truncated list).
    Does NOT touch watermarks.
    """
    all_cfg = _ensure_sources()
    active_prefixes = list(since.keys())

    tasks: list[asyncio.Task] = []
    task_prefixes: list[str] = []
    filter_config = filters.get_config() if filter else None

    for prefix in active_prefixes:
        cfg = all_cfg.get(prefix)
        if cfg:
            if delivered is not None and cfg.get("provider") == "whatsapp":
                fetch = _poll_whatsapp(
                    prefix, cfg, since[prefix], count, delivered.get(prefix, {}),
                    sender, domain, filter_config,
                )
            else:
                fetch = _fetch_for_source(prefix, cfg, since[prefix], count,
                                          sender=sender, domain=domain, query=query)
            tasks.append(asyncio.create_task(fetch))
            task_prefixes.append(prefix)

    if not tasks:
        return CommandResult(error="No sources configured. Run: ts4k src add <prefix> <provider> ...")

    results = await asyncio.gather(*tasks, return_exceptions=True)

    all_messages: list[dict] = []
    warnings = []
    for prefix, msgs in zip(task_prefixes, results):
        if isinstance(msgs, BaseException):
            if not isinstance(msgs, Exception) or all_cfg[prefix].get("provider") != "whatsapp":
                raise msgs
            logger.warning("[%s] WhatsApp poll failed: %s", prefix, msgs)
            warnings.append(
                f"Warning [{prefix}] WhatsApp disconnected or poll failed. "
                "Archive may be stale. Read position unchanged."
            )
            continue
        all_messages.extend(msgs)

    all_messages.sort(key=lambda m: m.get("date", ""), reverse=True)

    if filter_config:
        all_messages = apply_filters(all_messages, filter_config)

    total_available = len(all_messages)
    truncated = all_messages[:count]
    has_more = total_available > count
    remaining = total_available - count if has_more else 0

    # Track which sources had messages dropped by count truncation
    truncated_sources: set[str] = set()
    if has_more:
        for m in all_messages[count:]:
            src = m.get("source", "")
            if src:
                truncated_sources.add(src)

    if not truncated:
        return CommandResult(error="\n".join(warnings) or "No new messages.")

    output, ref_map = _format_rows(truncated, fmt, ref_table, threads)

    if has_more:
        output += f"\n--- at least {remaining} more messages available ---"
    if warnings:
        output += "\n" + "\n".join(warnings)

    # Build continuation hint for paginating older results
    continuation_hint = ""
    if has_more and truncated:
        oldest_date = truncated[-1].get("date", "")[:10]  # YYYY-MM-DD
        if oldest_date:
            cmd_name = "list"
            parts = [f"ts4k {cmd_name}"]
            if source and source != "all":
                parts.append(f"--source {source}")
            parts.append(f"--since {oldest_date}")
            parts.append(f"-n {count}")
            if query:
                parts.append(f"-q {shlex.quote(query)}")
            if sender:
                parts.append(f"--from {sender}")
            if domain:
                parts.append(f"--domain {domain}")
            if threads:
                parts.append("--threads")
            continuation_hint = " ".join(parts)

    _record_stats(stat_cmd, truncated, output)

    return CommandResult(
        output=output,
        messages_processed=len(truncated),
        ref_map=ref_map,
        has_more=has_more,
        remaining=remaining,
        _messages=truncated,
        _truncated_sources=truncated_sources or None,
        _continuation_hint=continuation_hint,
    )


# ---------------------------------------------------------------------------
# Command functions
# ---------------------------------------------------------------------------


async def updates(
    source: str | None = None,
    since: str | None = None,
    count: int = 20,
    fmt: str = "pipe",
    filter: bool = False,
    ref_table: RefTable | None = None,
    sender: str | None = None,
    domain: str | None = None,
    threads: bool = False,
) -> CommandResult:
    """Deprecated — use list_messages(since=...) instead."""
    return await list_messages(
        source=source,
        since=since,
        count=count,
        fmt=fmt,
        filter=filter,
        ref_table=ref_table,
        sender=sender,
        domain=domain,
        threads=threads,
    )


async def whatsnew(
    key: str,
    source: str | None = None,
    count: int = 20,
    fmt: str = "pipe",
    filter: bool = False,
    ref_table: RefTable | None = None,
    sender: str | None = None,
    domain: str | None = None,
    threads: bool = False,
) -> CommandResult:
    """Fetch new messages using keyed watermarks."""
    from ts4k.state import keyed_watermarks

    active_prefixes = _resolve_prefixes(source)
    if count <= 0:
        return CommandResult(error="Count must be positive.")
    saved, delivered = keyed_watermarks.snapshot(key)
    all_cfg = _ensure_sources()
    whatsapp = {p for p in active_prefixes if all_cfg.get(p, {}).get("provider") == "whatsapp"}

    default_since = (
        datetime.now(timezone.utc) - timedelta(days=7)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    since_map = {p: saved.get(p, default_since) for p in active_prefixes}

    result = await _fetch_messages(
        since=since_map,
        count=count,
        source=source,
        fmt=fmt,
        filter=filter,
        ref_table=ref_table,
        stat_cmd="wn",
        delivered=delivered,
        sender=sender,
        domain=domain,
        threads=threads,
    )

    # A descending page cannot advance an exclusive lower bound until its
    # backlog is exhausted. For WhatsApp remember exactly which keys were
    # displayed, even if another provider consumed some or all of the slots.
    if result._messages:
        truncated_srcs = result._truncated_sources or set()
        oldest: dict[str, str] = {}
        newest: dict[str, str] = {}
        shown = {p: delivered.get(p, {}).copy() for p in whatsapp}
        for msg in result._messages:
            src = msg.get("source", "")
            date = msg.get("date", "")
            if not src or not date:
                continue
            if src in whatsapp:
                shown[src][message_ref_id(msg)] = date
                continue
            if src not in oldest or date < oldest[src]:
                oldest[src] = date
            if date > newest.get(src, ""):
                newest[src] = date

        new_watermarks: dict[str, str] = {}
        for src in whatsapp:
            if src in truncated_srcs:
                new_watermarks[src] = since_map[src]
            elif shown[src] != delivered.get(src, {}):
                last = max(shown[src].values())
                new_watermarks[src] = last
                shown[src] = {mid: date for mid, date in shown[src].items() if date == last}

        # Other adapters retain their provider-specific timestamp behavior.
        for src in {*oldest, *newest}:
            if src in truncated_srcs:
                new_watermarks[src] = oldest[src]
            else:
                new_watermarks[src] = newest[src]

        if new_watermarks:
            keyed_watermarks.update(
                key, new_watermarks, delivered=shown, expected=(saved, delivered)
            )

    return result


async def get_message(
    id: str, fmt: str = "pipe", ref_table: RefTable | None = None,
    body_mode: str = "compact",
) -> CommandResult:
    """Read a single message by prefixed ID or short ref (``#3``).

    ``body_mode`` selects normalization style: ``"compact"`` (default,
    token-efficient) or ``"readable"`` (preserves paragraph breaks,
    markdown emphasis, and real markdown tables for human display).
    """
    id = _resolve_ref(id, ref_table)

    all_cfg = _ensure_sources()
    try:
        prefix = _prefix_from_id(id, all_cfg)
    except ValueError as exc:
        return CommandResult(error=str(exc))
    cfg = all_cfg.get(prefix)

    if not cfg:
        return CommandResult(error=f"No source configured for prefix {prefix!r}.")
    if error := _no_messages_error(prefix, cfg):
        return CommandResult(error=error)

    # Read-through: check cache first. The cache stores the compact-mode
    # body, so only serve it when compact mode is requested — and only when
    # the entry came from the mailbox this prefix currently points at.
    if body_mode == "compact":
        cached = cache.get_message(id, mailbox=_mailbox_identity(cfg))
        if cached and cached.get("body"):
            output = format_message(cached, fmt=fmt)
            _record_stats("g", [cached], output)
            return CommandResult(output=output, messages_processed=1)

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return CommandResult(error=f"Source {prefix!r} not available.")

    provider = cfg.get("provider", "").lower()
    async with adapter:
        msg = await adapter.read_message(id, prefer_html=(body_mode == "readable"))
        msg = _normalize_message(msg, mode=body_mode)
        if body_mode == "readable" and not (msg.get("body") or "").strip():
            # The preferred HTML alternative normalized to nothing (e.g. an
            # empty shell or tracking-only markup) — retry once with the
            # plain-text alternative instead of returning an empty body.
            plain_msg = await adapter.read_message(id, prefer_html=False)
            plain_msg = _normalize_message(plain_msg, mode=body_mode)
            if (plain_msg.get("body") or "").strip():
                msg = plain_msg
        if body_mode == "compact":
            cache.store_message(
                id, msg, provider=provider, mailbox=_mailbox_identity(cfg)
            )
        output = format_message(msg, fmt=fmt)
        _record_stats("g", [msg], output)

    return CommandResult(output=output, messages_processed=1)


async def get_media(
    id: str, ref_table: RefTable | None = None, attachment: int = 0,
    extract: bool = False, fmt: str = "pipe", body_mode: str = "compact",
) -> CommandResult:
    """Download the media file attached to a message and return its local path.

    Delegates to the adapter's ``download_media()`` (WhatsApp, Gmail, O365;
    others raise ``NotImplementedError``).  Files a bridge staged elsewhere
    are relocated into ts4k's own media store under ``~/.config/ts4k/media/``,
    so callers always get a stable, ts4k-owned path.  *attachment* picks an
    email attachment by index.  With *extract*, the file's text is extracted
    locally (see ``core/extract.py``) and printed below the path.
    """
    id = _resolve_ref(id, ref_table)
    all_cfg = _ensure_sources()
    try:
        prefix = _prefix_from_id(id, all_cfg)
    except ValueError as exc:
        return CommandResult(error=str(exc))
    cfg = all_cfg.get(prefix)

    if not cfg:
        return CommandResult(error=f"No source configured for prefix {prefix!r}.")

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return CommandResult(error=f"Source {prefix!r} not available.")

    kwargs: dict[str, int] = {}
    if attachment:
        params = inspect.signature(adapter.download_media).parameters
        if "attachment_index" not in params:
            return CommandResult(
                error=f"Source {prefix!r} has one media file per message; "
                      "drop the attachment index."
            )
        kwargs["attachment_index"] = attachment

    async with adapter:
        try:
            result = await adapter.download_media(id, **kwargs)
        except NotImplementedError:
            return CommandResult(error=f"Source {prefix!r} does not support media download.")

    if not result.get("success"):
        return CommandResult(error=result.get("message") or "Failed to download media.")

    src_path = result.get("file_path")
    if not src_path:
        return CommandResult(error="Bridge reported success but returned no file path.")

    dest = Path(src_path) if media.in_store(src_path) else media.save_media(src_path, id)
    if not extract:
        return CommandResult(output=str(dest))

    try:
        text = extract_text(dest)
    except ExtractError as exc:
        return CommandResult(output=f"{dest}\nextract: {exc}")
    # Headers take the normal normalize path.  The body skips the email
    # cleanups (signature / reply-chain / unsubscribe stripping), which
    # would delete document content; extract_text already tidied it.
    msg = _normalize_message({
        "id": id, "source": prefix, "from": "", "date": "",
        "subject": result.get("filename") or dest.name,
    }, mode=body_mode)
    msg["body"] = text
    return CommandResult(output=f"{dest}\n{format_message(msg, fmt=fmt)}")


async def get_thread(
    tid: str, fmt: str = "pipe", ref_table: RefTable | None = None
) -> CommandResult:
    """Read a thread/conversation by prefixed ID or short ref (``#3``)."""
    tid = _resolve_ref(tid, ref_table)
    all_cfg = _ensure_sources()
    try:
        prefix = _prefix_from_id(tid, all_cfg)
    except ValueError as exc:
        return CommandResult(error=str(exc))
    cfg = all_cfg.get(prefix)

    if not cfg:
        return CommandResult(error=f"No source configured for prefix {prefix!r}.")
    if error := _no_messages_error(prefix, cfg):
        return CommandResult(error=error)

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return CommandResult(error=f"Source {prefix!r} not available.")

    provider = cfg.get("provider", "").lower()

    # If the ID looks like a message ID (not a thread ID), try resolving
    # via cache — the cached message may have a thread_id field.
    cached_msg = cache.get_message(tid, mailbox=_mailbox_identity(cfg))
    if cached_msg and cached_msg.get("thread_id"):
        tid = cached_msg["thread_id"]

    async with adapter:
        thread = await adapter.read_thread(tid)
        thread = _normalize_thread(thread)
        for msg in thread.get("messages", []):
            mid = msg.get("id")
            if mid:
                cache.store_message(
                    mid, msg, provider=provider, mailbox=_mailbox_identity(cfg)
                )
        output = format_thread(thread, fmt=fmt)
        _record_stats("t", thread.get("messages", []), output)

    return CommandResult(output=output, messages_processed=len(thread.get("messages", [])))


async def list_messages(
    source: str | None = None,
    query: str | None = None,
    count: int = 20,
    fmt: str = "pipe",
    filter: bool = False,
    ref_table: RefTable | None = None,
    sender: str | None = None,
    domain: str | None = None,
    since: str | None = None,
    threads: bool = False,
) -> CommandResult:
    """List messages matching filters. All filters stack.

    When *since* is provided, uses the time-aware fetch path (adapter.whatsnew
    for O365, after: query for Gmail).  Otherwise uses adapter.list_messages.

    When *threads* is set the result collapses to one row per thread, and the
    assigned refs resolve to threads.
    """
    if since is not None:
        # Time-aware path — delegate to _fetch_messages which handles
        # per-provider since conversion and parallel fetch.
        active_prefixes = _resolve_prefixes(source)
        resolved_ts = _resolve_since_to_utc(since)
        since_map = {p: resolved_ts for p in active_prefixes}
        return await _fetch_messages(
            since=since_map,
            count=count,
            source=source,
            fmt=fmt,
            filter=filter,
            ref_table=ref_table,
            stat_cmd="l",
            sender=sender,
            domain=domain,
            query=query,
            threads=threads,
        )

    # Query-only path — no time filter.
    active_prefixes = _resolve_prefixes(source)
    all_cfg = _ensure_sources()

    all_messages: list[dict] = []

    for prefix in active_prefixes:
        cfg = all_cfg.get(prefix)
        if not cfg:
            continue
        adapter = _make_adapter(prefix, cfg)
        if adapter is None:
            continue

        provider = cfg.get("provider", "").lower()
        try:
            async with adapter:
                listing = await adapter.list_messages(query=query, count=count, sender=sender, domain=domain)
                for entry in listing or []:
                    raw_from = str(entry.get("from") or "").lower()
                    msg = _normalize_message(entry)
                    msg.setdefault("source", prefix)
                    msg.setdefault("snippet", msg.get("body", ""))
                    cache.store_message(
                        msg.get("id", ""), msg, provider=provider,
                        mailbox=_mailbox_identity(cfg),
                    )
                    # Backstop: not every adapter applies sender/domain
                    # (query keeps the adapter's own semantics).  A display
                    # name counts as a sender match, as it does server-side;
                    # normalize has reduced ``from`` to the bare address.
                    by_name = bool(sender) and sender.lower() in raw_from
                    if _matches_post_filters(
                        msg, sender=None if by_name else sender, domain=domain,
                    ):
                        all_messages.append(msg)
        except Exception as exc:
            logger.warning("[%s] adapter failed: %s", prefix, exc)

    if not all_messages:
        return CommandResult(error="No messages found.")

    all_messages.sort(key=lambda m: m.get("date", ""), reverse=True)

    if filter:
        all_messages = apply_filters(all_messages, filters.get_config())

    all_messages = all_messages[:count]

    if not all_messages:
        return CommandResult(error="No messages found.")

    output, ref_map = _format_rows(all_messages, fmt, ref_table, threads)
    _record_stats("l", all_messages, output)

    return CommandResult(
        output=output, messages_processed=len(all_messages), ref_map=ref_map
    )


async def get_mailbox_stats(source: str | None = None) -> dict[str, dict | None]:
    """Fetch live mailbox stats from email adapters.

    Returns ``{prefix: stats_dict | None}`` — ``None`` means unreachable.
    Fetches from all sources concurrently.
    """
    all_cfg = _ensure_sources()
    prefixes = _resolve_prefixes(source)

    async def _fetch_one(prefix: str) -> tuple[str, dict | None]:
        cfg = all_cfg.get(prefix)
        if not cfg:
            return prefix, None
        provider = cfg.get("provider", "").lower()
        if provider not in ("gmail", "o365"):
            return prefix, None  # only email adapters support mailbox_stats

        adapter = _make_adapter(prefix, cfg)
        if adapter is None:
            return prefix, None

        try:
            await adapter.connect()
            stats_data = await asyncio.wait_for(
                adapter.mailbox_stats(), timeout=10
            )
            return prefix, stats_data
        except Exception as exc:
            logger.warning("mailbox_stats failed for %s: %s", prefix, exc)
            return prefix, None
        finally:
            try:
                await adapter.disconnect()
            except Exception:
                pass

    email_prefixes = [
        p for p in prefixes
        if all_cfg.get(p, {}).get("provider", "").lower() in ("gmail", "o365")
    ]
    pairs = await asyncio.gather(*[_fetch_one(p) for p in email_prefixes])
    return dict(pairs)


# ---------------------------------------------------------------------------
# Draft commands (#18)
# ---------------------------------------------------------------------------


async def create_draft(
    source: str,
    to: str,
    subject: str,
    body: str,
    reply_to: str | None = None,
    ref_table: RefTable | None = None,
) -> str:
    """Create a draft message on the specified source."""
    cfg = sources.get(source)
    if not cfg:
        # Try provider name
        by_prov = sources.by_provider(source)
        if by_prov:
            source = next(iter(by_prov))
            cfg = by_prov[source]
        else:
            return f"Error: unknown source {source!r}"

    adapter = _make_adapter(source, cfg)
    if not adapter:
        return f"Error: failed to create adapter for {source!r}"

    reply_id = None
    if reply_to:
        reply_id = _resolve_ref(reply_to, ref_table)

    try:
        async with adapter:
            result = await adapter.create_draft(
                to=to, subject=subject, body=body,
                reply_to_message_id=reply_id,
            )
        return f"Draft created: {result['id']} ({result['status']})"
    except PermissionError as e:
        return f"Error: {e}"
    except Exception as e:
        return f"Error creating draft: {e}"


# ---------------------------------------------------------------------------
# Send (WhatsApp only, CLI only — never exposed as an MCP tool)
# ---------------------------------------------------------------------------


async def send_message(
    source: str,
    body: str | None,
    to: str | None = None,
    reply_to: str | None = None,
    ref_table: RefTable | None = None,
    check_only: bool = False,
) -> str:
    """Send a WhatsApp text message.  Guardrails live in the adapter."""
    cfg = sources.get(source)
    if not cfg or cfg.get("provider") != "whatsapp":
        return f"Error: send is WhatsApp-only; {source!r} is not a WhatsApp source"
    if bool(to) == bool(reply_to):
        return "Error: give exactly one of --to or --reply-to"

    adapter = _make_adapter(source, cfg)
    if not adapter:
        return f"Error: failed to create adapter for {source!r}"

    try:
        async with adapter:
            if reply_to:
                from ts4k.adapters.whatsapp import recipient_jid
                target = _resolve_ref(reply_to, ref_table)
                if (":" not in target or _prefix_from_id(target, _ensure_sources()) != source
                        or not target.removeprefix(f"{source}:")):
                    return f"Error: --reply-to must resolve to a message from {source!r}"
                msg = await adapter.read_message(target)
                to = msg.get("chat_jid", "")
                # A reply has to identify the original direct chat, including
                # its namespace. Only an explicit --to can be a phone number.
                if not to or "@" not in to or recipient_jid(to) != to:
                    return f"Error: could not resolve a direct chat for {reply_to!r}"
            if check_only:
                from ts4k.adapters.whatsapp import MIN_OWN_MESSAGES
                from ts4k.core.levels import AccessLevel, parse_level
                jid, own = await adapter.check_recipient(to)
                level = parse_level(cfg.get("level"))
                allowed = level >= AccessLevel.SEND and own >= MIN_OWN_MESSAGES
                return (f"check|{source}:{jid}|distinct_outgoing={own}|minimum={MIN_OWN_MESSAGES}"
                        f"|level={level.name.lower()}|{'eligible' if allowed else 'blocked'}|nothing sent")
            if not body:
                return "Error: message body required"
            result = await adapter.send_text(to, body)
        return f"sent|{source}:{result['chat_jid']}|{result['id'] or '-'}"
    except (PermissionError, ValueError, NotImplementedError) as e:
        return f"Error: {e}"
    except Exception as e:
        return f"Error sending message: {e}"
