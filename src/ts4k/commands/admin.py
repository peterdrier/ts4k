"""Admin commands — status, preload, and cache overview."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from ts4k.commands.auth import check_token_health
from ts4k.commands.messages import _normalize_message, _since_to_gmail_query
from ts4k.commands.registry import (
    _NON_MESSAGE_PROVIDERS,
    _current_mailboxes,
    _ensure_sources,
    _mailbox_identity,
    _make_adapter,
    _resolve_prefixes,
)
from ts4k.core.format import (
    estimate_size,
    format_mailbox_stats,
    format_overview,
)
from ts4k.state import batch, cache, contacts, filters, meters, sources, stats

logger = logging.getLogger("ts4k")


def _resolve_o365_username(cfg: dict[str, Any]) -> str | None:
    """Resolve the /me account username from the MSAL token cache."""
    try:
        import json as _json
        client_id = cfg.get("client_id", "")
        if not client_id:
            return None
        config_dir = Path(os.environ.get("TS4K_CONFIG_DIR", "~/.config/ts4k")).expanduser()
        cache_file = config_dir / "microsoft" / client_id / "token_cache.json"
        if not cache_file.is_file():
            return None
        data = _json.loads(cache_file.read_text(encoding="utf-8"))
        accounts = data.get("Account", {})
        if accounts:
            first = next(iter(accounts.values()))
            return first.get("username")
    except Exception:
        pass
    return None


def get_status(
    mailbox_stats_data: dict[str, dict | None] | None = None,
    fmt: str = "pipe",
) -> str:
    """Return operational status summary as a string.

    When *mailbox_stats_data* is provided (from ``get_mailbox_stats()``),
    appends a Mailbox section after Sources.
    """
    from ts4k import state

    config_dir = state.get_config_dir()
    all_cfg = _ensure_sources()
    lines: list[str] = []

    # Sources — check_token_health() may attempt network-based token refresh
    # for expired tokens. This is intentional: accurate status > fast status.
    lines.append("Sources:")
    if all_cfg:
        for prefix, cfg in sorted(all_cfg.items()):
            provider = cfg.get("provider", "?")
            detail = cfg.get("email") or cfg.get("mailbox") or cfg.get("mcp_cwd") or ""
            # For O365 /me sources missing email, resolve once and persist
            if provider == "o365" and not detail:
                username = _resolve_o365_username(cfg)
                if username:
                    detail = username
                    extra = {k: v for k, v in cfg.items() if k != "provider"}
                    sources.add(prefix, provider=provider, **extra, email=username)
            health = check_token_health(prefix, cfg)
            tag = health.status  # ok, auth, error, na
            suffix = ""
            if health.status == "auth":
                reason = f" — {health.detail}" if health.detail else ""
                suffix = f"{reason} — ts4k auth {prefix}"
            elif health.status == "error":
                suffix = f" — {health.detail}"

            lines.append(f"  {prefix:<4}{provider:<10}{detail:<30}[{tag}]{suffix}")
    else:
        lines.append("  (none — run: ts4k src add <prefix> <provider> ...)")

    # Mailbox stats (live, when provided)
    if mailbox_stats_data:
        lines.append("")
        lines.append(format_mailbox_stats(mailbox_stats_data, fmt=fmt))

    # Whatsnew keys
    from ts4k.state import keyed_watermarks
    keys = keyed_watermarks.list_keys()
    if keys:
        lines.append("")
        lines.append("Whatsnew keys:")
        for key in keys:
            wm_data = keyed_watermarks.get_all(key)
            num_sources = len(wm_data)
            last_run = max(wm_data.values()) if wm_data else "never"
            lines.append(f"  {key}: {num_sources} sources, last run {last_run}")

    # Contacts
    all_contacts = contacts.list_all()
    total_idents = sum(len(ids) for ids in all_contacts.values())
    lines.append("")
    lines.append(f"Contacts: {len(all_contacts)} aliases, {total_idents} identifiers")

    # Filters
    fconfig = filters.get_config()
    active_rules = (
        len(fconfig.get("skip_senders", []))
        + len(fconfig.get("skip_domains", []))
        + len(fconfig.get("skip_patterns", []))
        + (1 if fconfig.get("skip_groups") else 0)
    )
    lines.append(f"Filters:  {active_rules} active rules")

    # Stats
    st = stats.get_all()
    total_in = st.get("total_bytes_in", 0)
    total_out = st.get("total_bytes_out", 0)
    total_msgs = st.get("total_messages", 0)
    pct = stats.savings_pct()

    _provider_labels = {"gmail": "Gmail", "whatsapp": "WhatsApp", "o365": "O365", "github": "GitHub", "http": "HTTP", "o365cal": "O365 Cal", "gcal": "GCal", "caldav": "CalDAV", "carddav": "CardDAV"}

    lines.append("")
    lines.append("Stats:")
    if total_msgs > 0:
        lines.append(f"  Messages processed: {total_msgs}")
        lines.append(f"  Bytes in:  {estimate_size(total_in)} ({total_in:,})")
        lines.append(f"  Bytes out: {estimate_size(total_out)} ({total_out:,})")
        lines.append(f"  Savings:   {pct}%")

        # Show all configured sources, even those with 0 messages
        by_source = st.get("by_source", {})
        lines.append("")
        lines.append("  By source:")
        for src in sorted(all_cfg.keys()):
            provider = all_cfg[src].get("provider", "")
            if provider in _NON_MESSAGE_PROVIDERS:
                continue  # Calendars and contacts carry no messages
            base_label = _provider_labels.get(provider, provider)
            label = base_label if src == provider[0:1] else f"{base_label}({src})"
            data = by_source.get(src, {})
            src_in = data.get("bytes_in", 0)
            src_msgs = data.get("messages", 0)
            src_pct = (
                round((1 - data.get("bytes_out", 0) / src_in) * 100, 1) if src_in else 0
            )
            if src_msgs:
                lines.append(
                    f"    {label}: {src_msgs} msgs, "
                    f"{estimate_size(src_in)} in, {src_pct}% savings"
                )
            else:
                lines.append(f"    {label}: 0 msgs")

        by_cmd = st.get("by_command", {})
        if by_cmd:
            _cmd_labels = {"wn": "whatsnew", "g": "get", "l": "list", "t": "thread"}
            lines.append("")
            lines.append("  By command:")
            for cmd, data in sorted(by_cmd.items()):
                cmd_label = _cmd_labels.get(cmd, cmd)
                lines.append(
                    f"    {cmd_label}: {data.get('calls', 0)} calls, "
                    f"{estimate_size(data.get('bytes_in', 0))} in -> "
                    f"{estimate_size(data.get('bytes_out', 0))} out"
                )
    else:
        lines.append("  (no data yet — run some commands first)")

    # Cache
    cs = cache.stats()
    disk_size = estimate_size(cs['index_bytes'] + cs['bodies_bytes'])
    lines.append("")
    lines.append(f"Cache: {cs['total']} headers, {cs['bodies']} bodies, {disk_size} on disk")
    if cs["total"]:
        for src, n in sorted(cs["by_source"].items()):
            provider = all_cfg.get(src, {}).get("provider", "")
            label = _provider_labels.get(provider, provider) if provider else src
            if src != provider[0:1]:
                label = f"{label}({src})"
            lines.append(f"  {label}: {n}")

    lines.append("")
    lines.append(f"Config: {config_dir.path}  ({config_dir.reason})")

    return "\n".join(lines)


async def preload(
    source: str,
    query: str | None = None,
    contact: str | None = None,
    since: str | None = None,
    pages: int = 100,
    batch_size: int = 50,
    bodies: bool = False,
    resume: str | None = None,
    throttle: float = 0.2,
) -> str:
    """Paginate through message history, caching results page by page.

    Returns a summary string describing what was cached.
    """
    all_cfg = _ensure_sources()
    prefixes = _resolve_prefixes(source)
    if not prefixes:
        return "Error: no source configured for {!r}.".format(source)
    prefix = prefixes[0]
    cfg = all_cfg.get(prefix)
    if not cfg:
        return f"Error: source {prefix!r} not found."

    provider = cfg.get("provider", "").lower()
    cacheable = provider in cache.CACHEABLE_PROVIDERS

    # Gate on the provider, never the prefix: prefixes are user-chosen, so
    # a GitHub source could be named "g" or "o" and slip through a
    # prefix-based check even though nothing about it is cacheable.
    if not cacheable:
        # Fail closed: only gmail/o365 messages reach the cache, so any
        # other provider's headers would be discarded and its bodies left
        # as unreachable orphan files — reject rather than report a fake
        # success.
        return (
            f"Error: source {prefix!r} ({provider}) doesn't support preload — "
            "only Gmail and O365 messages are cached locally."
        )

    # Contact auto-expand
    if contact:
        resolved_query = _contact_to_query(contact, prefix, provider)
        if resolved_query is None:
            return f"Error: no {prefix}: identifiers found for contact {contact!r}."
        query = resolved_query

    # Since → query fragment
    if since and not query:
        if provider == "gmail":
            query = _since_to_gmail_query(since, prefix)
        elif provider == "o365":
            query = since  # O365 will use $search
    elif since and query:
        if provider == "gmail":
            query = f"{query} {_since_to_gmail_query(since, prefix)}"

    effective_query = query or ("in:inbox" if provider == "gmail" else "")

    # Resume or create job
    if resume:
        job = batch.get_job(resume)
        if job is None:
            return f"Error: job {resume!r} not found."
        if job["status"] not in ("in_progress", "failed", "stopped_disk_low"):
            return f"Error: job {resume!r} has status {job['status']!r} — cannot resume."
        job_id = resume
        page_token = job.get("next_page_token")
        pages_fetched = job.get("pages_fetched", 0)
        messages_cached = job.get("messages_cached", 0)
        batch.update_job(job_id, status="in_progress", error=None)
    else:
        if not cache.check_disk_space():
            return "Error: less than 5 GB free disk space. Free space and retry."
        job_id = batch.create_job(prefix, effective_query)
        page_token = None
        pages_fetched = 0
        messages_cached = 0

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        batch.update_job(job_id, status="failed", error="adapter not available")
        return f"Error: source {prefix!r} not available."

    try:
        async with adapter:
            while pages_fetched < pages:
                # Disk check every 10 pages
                if pages_fetched > 0 and pages_fetched % 10 == 0:
                    if not cache.check_disk_space():
                        batch.update_job(
                            job_id,
                            status="stopped_disk_low",
                            pages_fetched=pages_fetched,
                            messages_cached=messages_cached,
                            next_page_token=page_token,
                        )
                        return (
                            f"Preload stopped — low disk space. "
                            f"{pages_fetched} pages, {messages_cached} messages cached. "
                            f"Resume: ts4k preload --resume {job_id}"
                        )

                listing = await adapter.list_messages(
                    query=effective_query, count=batch_size, page_token=page_token
                )

                if not listing:
                    break

                # Cache each entry (batch header writes — one index.json
                # write per page instead of per message)
                with cache.CacheBatch() as cb:
                    for entry in listing:
                        msg_id = entry.get("id", "")
                        if not msg_id:
                            continue
                        cb.store_header(
                            msg_id, entry, provider=provider,
                            mailbox=_mailbox_identity(cfg),
                        )

                        if bodies and cacheable:
                            try:
                                msg = await adapter.read_message(msg_id)
                                msg = _normalize_message(msg)
                                # store_header via batch; body as individual file
                                cb.store_header(
                                    msg_id, msg, provider=provider,
                                    mailbox=_mailbox_identity(cfg),
                                )
                                cache.store_body(msg_id, msg.get("body", ""))
                            except Exception as exc:
                                logger.warning("[%s] body fetch %s: %s", prefix, msg_id, exc)

                        if cacheable:
                            messages_cached += 1

                pages_fetched += 1

                # Extract next page token
                next_token = listing[-1].get("_next_page_token")
                page_token = next_token

                # Checkpoint
                batch.update_job(
                    job_id,
                    pages_fetched=pages_fetched,
                    messages_cached=messages_cached,
                    next_page_token=page_token,
                )

                if not next_token:
                    break

                # Throttle
                if throttle > 0:
                    await asyncio.sleep(throttle)

    except Exception as exc:
        batch.update_job(
            job_id,
            status="failed",
            error=str(exc),
            pages_fetched=pages_fetched,
            messages_cached=messages_cached,
            next_page_token=page_token,
        )
        return (
            f"Preload failed: {exc}\n"
            f"{pages_fetched} pages, {messages_cached} messages cached. "
            f"Resume: ts4k preload --resume {job_id}"
        )

    batch.update_job(job_id, status="done")
    return (
        f"Preload complete: {pages_fetched} pages, {messages_cached} messages cached "
        f"(job {job_id})."
    )


def _contact_to_query(
    contact: str, prefix: str, provider: str
) -> str | None:
    """Expand a contact alias into a platform-specific bidirectional query."""
    idents = contacts.query(contact.lower().strip())
    if not idents:
        # Try find (substring match)
        matches = contacts.find(contact.lower().strip())
        if matches:
            # Use first match
            idents = next(iter(matches.values()))
        else:
            return None

    # Filter by source prefix
    matching = [i for i in idents if i.startswith(f"{prefix}:")]
    if not matching:
        return None

    # Strip prefix
    raw_ids = [i[len(prefix) + 1 :] for i in matching]

    if provider == "gmail":
        # Gmail: {from:addr OR to:addr}
        clauses = []
        for addr in raw_ids:
            clauses.append(f"from:{addr}")
            clauses.append(f"to:{addr}")
        return "{" + " OR ".join(clauses) + "}"

    if provider == "o365":
        # O365: quoted search across all fields
        return " OR ".join(f'"{addr}"' for addr in raw_ids)

    return None


def spawn_background_preload(
    source: str,
    query: str | None = None,
    contact: str | None = None,
    since: str | None = None,
    pages: int = 100,
    batch_size: int = 50,
    bodies: bool = False,
    throttle: float = 0.2,
) -> str:
    """Spawn a detached subprocess to run preload in the background.

    Creates a batch job, launches ``python -m ts4k preload --resume <job_id>``,
    and returns immediately with the job ID.
    """
    all_cfg = _ensure_sources()
    prefixes = _resolve_prefixes(source)
    if not prefixes:
        return f"Error: no source configured for {source!r}."
    prefix = prefixes[0]
    cfg = all_cfg.get(prefix)
    if not cfg:
        return f"Error: source {prefix!r} not found."

    provider = cfg.get("provider", "").lower()

    # Resolve contact / since into effective query (same logic as preload())
    effective_query = query
    if contact and not effective_query:
        resolved = _contact_to_query(contact, prefix, provider)
        if resolved is None:
            return f"Error: no {prefix}: identifiers found for contact {contact!r}."
        effective_query = resolved
    if since and not effective_query:
        if provider == "gmail":
            effective_query = _since_to_gmail_query(since, prefix)
        elif provider == "o365":
            effective_query = since
    elif since and effective_query:
        if provider == "gmail":
            effective_query = f"{effective_query} {_since_to_gmail_query(since, prefix)}"
    if not effective_query:
        effective_query = "in:inbox" if provider == "gmail" else ""

    job_id = batch.create_job(prefix, effective_query)

    # Log directory
    from ts4k import state

    config_dir = state.get_config_dir().path
    log_dir = config_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{job_id}.log"
    log_fh = open(log_path, "w", encoding="utf-8")

    # Build child argv
    argv = [sys.executable, "-m", "ts4k", "preload", "--resume", job_id, "--source", source]
    if query:
        argv += ["--query", query]
    if contact:
        argv += ["--contact", contact]
    if since:
        argv += ["--since", since]
    argv += ["--max-pages", str(pages)]
    argv += ["--page-size", str(batch_size)]
    if bodies:
        argv.append("--bodies")
    argv += ["--throttle", str(throttle)]

    # Platform-specific detach kwargs
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True

    # Propagate resolved config dir to child process
    child_env = os.environ.copy()
    child_env["TS4K_CONFIG_DIR"] = str(config_dir)

    proc = subprocess.Popen(
        argv, stdout=log_fh, stderr=subprocess.STDOUT, env=child_env, **kwargs
    )

    batch.update_job(job_id, pid=proc.pid, log_file=str(log_path))

    return (
        f"Background preload started: {job_id} (pid {proc.pid})\n"
        f"Log: {log_path}\n"
        f"Check: ts4k preload --status"
    )


def manage_preload(action: str, job_id: str | None = None) -> str:
    """Manage preload jobs: status or cancel."""
    if action == "status":
        jobs = batch.list_jobs()
        if not jobs:
            return "No preload jobs."
        lines = []
        for jid, job in sorted(jobs.items(), key=lambda x: x[1].get("started_at", "")):
            status = job.get("status", "?")
            pages = job.get("pages_fetched", 0)
            msgs = job.get("messages_cached", 0)
            src = job.get("source", "?")
            query = job.get("query", "")
            error = job.get("error")
            line = f"{jid}|{src}|{status}|{pages} pages|{msgs} msgs|{query}"
            if error:
                line += f"|err: {error}"
            pid = job.get("pid")
            if pid:
                state = "running" if batch.is_running(jid) else "exited"
                line += f"|pid:{pid}({state})"
            lines.append(line)
        return "\n".join(lines)

    if action == "cancel":
        if not job_id:
            return "Error: job_id required for cancel."
        job = batch.get_job(job_id)
        if job is None:
            return f"Error: job {job_id!r} not found."
        killed = False
        if job["status"] == "in_progress":
            killed = batch.kill_job(job_id)
            batch.update_job(job_id, status="failed", error="cancelled by user")
        if killed:
            return f"Job {job_id} cancelled (process killed)."
        return f"Job {job_id} cancelled."

    return f"Unknown preload action: {action!r}"


_SOURCE_LABELS = {"g": "gmail", "o": "o365", "w": "whatsapp"}


def _parse_period(period: str) -> tuple[str, str]:
    """Parse a period string into ``(start_iso, end_iso)`` date strings.

    Supported formats:
    - ``"2025"`` → full year
    - ``"2025-Q1"`` .. ``"2025-Q4"`` → quarter
    - ``"2025-03"`` → single month
    - ``"2025-01..2025-06"`` → explicit range

    Returns ISO date strings suitable for ``<`` comparison (exclusive end).
    """
    period = period.strip()

    # Explicit range: "2025-01..2025-06"
    if ".." in period:
        parts = period.split("..", 1)
        start = parts[0].strip()
        end = parts[1].strip()
        # Compute exclusive end: next month after end
        return start, _next_month(end)

    # Quarter: "2025-Q1" .. "2025-Q4"
    upper = period.upper()
    if len(upper) == 7 and upper[4] == "-" and upper[5] == "Q" and upper[6] in "1234":
        year = upper[:4]
        q = int(upper[6])
        start_month = (q - 1) * 3 + 1
        end_month = start_month + 3
        if end_month > 12:
            return f"{year}-{start_month:02d}", f"{int(year) + 1}-01"
        return f"{year}-{start_month:02d}", f"{year}-{end_month:02d}"

    # Year: "2025"
    if len(period) == 4 and period.isdigit():
        return f"{period}-01", f"{int(period) + 1}-01"

    # Month: "2025-03"
    if len(period) == 7 and period[4] == "-" and period[5:].isdigit():
        return period, _next_month(period)

    # Fallback: treat as start, no end
    return period, "9999-99"


def _next_month(ym: str) -> str:
    """Given ``'YYYY-MM'``, return the next month as ``'YYYY-MM'``."""
    try:
        year = int(ym[:4])
        month = int(ym[5:7])
    except (ValueError, IndexError):
        return "9999-99"
    month += 1
    if month > 12:
        month = 1
        year += 1
    return f"{year}-{month:02d}"


def _sibling_prefixes(sources_cfg: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Map each configured source prefix to every prefix sharing its provider.

    Built once per overview/list call (not per message) so a contact
    imported under one configured source of a provider (e.g. a custom
    prefix like "gw" for Gmail) still resolves for messages arriving
    under a sibling source of the same provider type.
    """
    by_provider: dict[str, list[str]] = {}
    for prefix, cfg in sources_cfg.items():
        by_provider.setdefault(cfg.get("provider", "").lower(), []).append(prefix)
    return {
        prefix: by_provider.get(cfg.get("provider", "").lower(), [prefix])
        for prefix, cfg in sources_cfg.items()
    }


def _resolve_sender(
    from_field: str,
    source: str = "",
    sibling_prefixes: dict[str, list[str]] | None = None,
) -> str:
    """Collapse a from-field to a contact alias if linked, otherwise raw.

    *source* is the message's own configured source prefix (e.g. "gw" for
    a custom-prefixed Gmail source) — tried first, since imported
    identifiers are stored under whatever prefix the source actually uses,
    not necessarily the canonical letter. *sibling_prefixes* (see
    ``_sibling_prefixes``) extends the search to every other configured
    source of the same provider type before falling back to the static
    canonical letters, which still cover an unconfigured/standalone lookup.
    """
    # Direct match (e.g. from_field is already "g:alice@x.com")
    alias = contacts.resolve(from_field)
    if alias:
        return alias
    # Try stripping source prefix (e.g. "g:alice@x.com" → "alice@x.com")
    if ":" in from_field:
        raw = from_field.split(":", 1)[1]
        alias = contacts.resolve(raw)
        if alias:
            return alias
        return from_field

    tried: set[str] = set()

    def try_prefix(prefix: str) -> str | None:
        if prefix in tried:
            return None
        tried.add(prefix)
        return contacts.resolve(f"{prefix}:{from_field}")

    if source:
        alias = try_prefix(source)
        if alias:
            return alias
        for prefix in (sibling_prefixes or {}).get(source, []):
            alias = try_prefix(prefix)
            if alias:
                return alias

    # Fall back to the canonical letters, for callers that don't have
    # (or don't need) a sources config — e.g. direct tests.
    for prefix in _SOURCE_LABELS:
        alias = try_prefix(prefix)
        if alias:
            return alias
    return from_field


def _filter_by_contact(
    headers: list[dict], contact: str
) -> list[dict]:
    """Expand contact → identifiers, filter headers by from-field match."""
    idents = contacts.query(contact.lower().strip())
    if not idents:
        matches = contacts.find(contact.lower().strip())
        if matches:
            idents = next(iter(matches.values()))

    if not idents:
        # Fallback: substring match on from field
        term = contact.lower()
        return [h for h in headers if term in h.get("from", "").lower()]

    # Build a set of raw identifiers (strip source prefix)
    raw_set: set[str] = set()
    for ident in idents:
        raw_set.add(ident.lower())
        if ":" in ident:
            raw_set.add(ident.split(":", 1)[1].lower())

    return [
        h for h in headers
        if h.get("from", "").lower() in raw_set
        or any(r in h.get("from", "").lower() for r in raw_set)
    ]


def _live_meters(all_cfg: dict[str, dict[str, Any]]) -> dict[str, list[dict]]:
    """Meter snapshots (#31) for prefixes still configured as HTTP sources.

    ``src rm`` doesn't touch meters.json, so filtering here — rather than
    deleting the snapshot on removal — keeps a removed (or repurposed)
    source's stale snapshot from lingering in `overview()` forever, and
    also heals any snapshot files that already went stale before this fix.
    """
    return {
        src: m for src, m in meters.all_meters().items()
        if m and all_cfg.get(src, {}).get("provider", "").lower() == "http"
    }


def _build_top_view(headers: list[dict], top: int) -> dict:
    """Build the top-level overview: group by source, count senders."""
    by_source: dict[str, list[dict]] = {}
    for h in headers:
        src = h.get("source", "?")
        by_source.setdefault(src, []).append(h)

    all_cfg = _ensure_sources()
    sibling_prefixes = _sibling_prefixes(all_cfg)
    live_meters = _live_meters(all_cfg)

    sources_list = []
    for src in sorted(by_source.keys()):
        msgs = by_source[src]
        dates = [m.get("date", "") for m in msgs if m.get("date")]
        sender_counts: dict[str, int] = {}
        for m in msgs:
            sender = _resolve_sender(m.get("from", ""), m.get("source", ""), sibling_prefixes)
            sender_counts[sender] = sender_counts.get(sender, 0) + 1
        top_senders = sorted(sender_counts.items(), key=lambda x: x[1], reverse=True)[:top]
        entry = {
            "prefix": src,
            "label": _SOURCE_LABELS.get(src, src),
            "count": len(msgs),
            "date_start": min(dates)[:7] if dates else "",
            "date_end": max(dates)[:7] if dates else "",
            "top_senders": [{"name": n, "count": c} for n, c in top_senders[:5]],
        }
        # Same staleness filter as the meter-only loop below — a prefix that
        # once served an HTTP source but now has cached messages under a
        # different provider must not keep showing the old snapshot.
        src_meters = live_meters.get(src)
        if src_meters:
            entry["meters"] = src_meters
        sources_list.append(entry)

    # Sources with a live meter snapshot (#31) but no cached messages — HTTP
    # notification sources poll live and aren't written to the message
    # cache (like WhatsApp), so they'd otherwise be invisible here.
    for src, src_meters in sorted(live_meters.items()):
        if src in by_source:
            continue
        sources_list.append({
            "prefix": src,
            "label": _SOURCE_LABELS.get(src, src),
            "count": 0,
            "date_start": "",
            "date_end": "",
            "top_senders": [],
            "meters": src_meters,
        })

    return {
        "level": "top",
        "total": len(headers),
        "source_count": len(by_source),
        "sources": sources_list,
    }


def _build_source_view(
    headers: list[dict], source: str, top: int
) -> dict:
    """Top senders + top threads for a single source."""
    filtered = [h for h in headers if h.get("source") == source]
    dates = [m.get("date", "") for m in filtered if m.get("date")]

    sibling_prefixes = _sibling_prefixes(_ensure_sources())

    # Top senders
    sender_counts: dict[str, int] = {}
    for m in filtered:
        sender = _resolve_sender(m.get("from", ""), source, sibling_prefixes)
        sender_counts[sender] = sender_counts.get(sender, 0) + 1
    top_senders = sorted(sender_counts.items(), key=lambda x: x[1], reverse=True)[:top]

    # Top threads (only when enough entries have thread_id)
    thread_counts: dict[str, dict] = {}
    for m in filtered:
        tid = m.get("thread_id")
        if tid:
            if tid not in thread_counts:
                thread_counts[tid] = {
                    "id": tid,
                    "subject": m.get("subject", ""),
                    "count": 0,
                }
            thread_counts[tid]["count"] += 1

    top_threads = []
    if len(thread_counts) >= 3:
        top_threads = sorted(
            thread_counts.values(), key=lambda x: x["count"], reverse=True
        )[:top]

    return {
        "level": "source",
        "prefix": source,
        "label": _SOURCE_LABELS.get(source, source),
        "total": len(filtered),
        "date_start": min(dates)[:7] if dates else "",
        "date_end": max(dates)[:7] if dates else "",
        "top_senders": [{"name": n, "count": c} for n, c in top_senders],
        "top_threads": top_threads,
    }


def _build_period_breakdown(headers: list[dict]) -> list[dict]:
    """Group headers into quarterly buckets."""
    buckets: dict[str, int] = {}
    for h in headers:
        d = h.get("date", "")
        if len(d) >= 7:
            year = d[:4]
            try:
                month = int(d[5:7])
            except ValueError:
                continue
            quarter = (month - 1) // 3 + 1
            key = f"{year}-Q{quarter}"
            buckets[key] = buckets.get(key, 0) + 1

    return [{"period": k, "count": v} for k, v in sorted(buckets.items())]


def _build_contact_view(
    headers: list[dict], contact: str, top: int
) -> dict:
    """By-source + by-period breakdown for a contact."""
    by_source: dict[str, list[dict]] = {}
    for h in headers:
        src = h.get("source", "?")
        by_source.setdefault(src, []).append(h)

    sources_list = []
    for src in sorted(by_source.keys()):
        msgs = by_source[src]
        dates = [m.get("date", "") for m in msgs if m.get("date")]
        sources_list.append({
            "prefix": src,
            "label": _SOURCE_LABELS.get(src, src),
            "count": len(msgs),
            "date_start": min(dates)[:7] if dates else "",
            "date_end": max(dates)[:7] if dates else "",
        })

    periods = _build_period_breakdown(headers)

    return {
        "level": "contact",
        "contact": contact,
        "total": len(headers),
        "source_count": len(by_source),
        "sources": sources_list,
        "periods": periods,
    }


def overview(
    source: str | None = None,
    contact: str | None = None,
    period: str | None = None,
    fmt: str = "pipe",
    top: int = 10,
) -> str:
    """Hierarchical overview of cached messages. Cache-only, no adapter calls.

    Three view levels based on arguments:
    - Top-level (no flags): group by source → count, date range, top senders
    - Source drill-down (--source g): top senders, top threads
    - Contact drill-down (--contact alice): messages across sources, quarterly breakdown
    """
    # Load all cached headers, dropping entries from mailboxes their
    # prefix no longer points at (ts4k#87).
    headers = cache.list_headers(
        source=source if source and not contact else None,
        mailboxes=_current_mailboxes(),
    )

    # Period filter
    if period:
        start, end = _parse_period(period)
        headers = [
            h for h in headers
            if h.get("date", "") >= start and h.get("date", "") < end
        ]

    # Contact filter
    if contact:
        headers = _filter_by_contact(headers, contact)
        if source:
            headers = [h for h in headers if h.get("source") == source]

    if not headers:
        if contact:
            return f"No cached messages for contact {contact!r}."
        if source:
            return f"No cached messages for source {source!r}."
        # An HTTP-only setup (#31) has no cached messages — it polls live —
        # but still has meter snapshots to show; only bail out to the
        # cache-empty message when there's truly nothing to display.
        if not _live_meters(_ensure_sources()):
            return "Cache is empty. Run: ts4k preload --source <prefix>"

    # Build the appropriate view
    if contact:
        data = _build_contact_view(headers, contact, top)
    elif source:
        data = _build_source_view(headers, source, top)
    else:
        data = _build_top_view(headers, top)

    return format_overview(data, fmt=fmt)
