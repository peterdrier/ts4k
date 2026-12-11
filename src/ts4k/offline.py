"""Cache-only commands backed by the SQLite message cache — zero API calls.

- :func:`overview` — hierarchical cache summary, aggregated in SQL.
- :func:`list_offline` — ``ts4k list --offline``: FTS search of the cache.
- :func:`cache_prune` — ``ts4k cache prune``.

Lives outside ``commands`` so the command module can be split without
touching this logic; shared helpers are reached through ``commands`` at
call time.
"""

from __future__ import annotations

from typing import Any, Callable

from ts4k import commands
from ts4k.core.filter import apply_filters
from ts4k.core.format import estimate_size, format_overview
from ts4k.state import cache, contacts, filters


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def _sender_resolver(
    sibling_prefixes: dict[str, list[str]],
) -> Callable[[str, str], str]:
    """Memoized equivalent of ``commands._resolve_sender``.

    Same lookup order, but against one in-memory reverse map of the contact
    file instead of re-reading it per lookup — overview resolves thousands
    of distinct senders.
    """
    reverse: dict[str, str] = {}
    for alias, idents in contacts.list_all().items():
        if isinstance(idents, list):
            for ident in idents:
                reverse.setdefault(str(ident), alias)
    canonical = list(commands._SOURCE_LABELS)
    memo: dict[tuple[str, str], str] = {}

    def lookup(ident: str) -> str | None:
        return reverse.get(ident.strip())

    def resolve(from_field: str, source: str) -> str:
        key = (from_field, source)
        if key in memo:
            return memo[key]
        alias = lookup(from_field)
        if not alias and ":" in from_field:
            alias = lookup(from_field.split(":", 1)[1]) or from_field
        if not alias:
            order = [source, *sibling_prefixes.get(source, [])] if source else []
            seen: set[str] = set()
            for prefix in [*order, *canonical]:
                if prefix in seen:
                    continue
                seen.add(prefix)
                alias = lookup(f"{prefix}:{from_field}")
                if alias:
                    break
        memo[key] = alias or from_field
        return memo[key]

    return resolve


def _top_senders(
    rows: list[dict[str, Any]], resolve: Callable[[str, str], str], top: int
) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for r in rows:
        name = resolve(r["sender"], r["source"])
        counts[name] = counts.get(name, 0) + r["count"]
    ranked = sorted(counts.items(), key=lambda x: x[1], reverse=True)[:top]
    return [{"name": n, "count": c} for n, c in ranked]


def _span(rows: list[dict[str, Any]]) -> tuple[str, str]:
    olds = [r["oldest"] for r in rows if r["oldest"]]
    news = [r["newest"] for r in rows if r["newest"]]
    return (min(olds)[:7] if olds else "", max(news)[:7] if news else "")


def _by_source(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r["source"], []).append(r)
    return groups


def _contact_terms(contact: str) -> list[str]:
    """Sender substrings for a contact: its identifiers, else its name."""
    key = contact.lower().strip()
    idents = contacts.query(key)
    if not idents:
        matches = contacts.find(key)
        if matches:
            idents = next(iter(matches.values()))
    if not idents:
        return [contact.lower()]
    terms: set[str] = set()
    for ident in idents:
        terms.add(ident.lower())
        if ":" in ident:
            terms.add(ident.split(":", 1)[1].lower())
    return sorted(terms)


def _quarters(month_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, int] = {}
    for r in month_rows:
        ym = r["month"] or ""
        if len(ym) < 7:
            continue
        try:
            quarter = (int(ym[5:7]) - 1) // 3 + 1
        except ValueError:
            continue
        key = f"{ym[:4]}-Q{quarter}"
        buckets[key] = buckets.get(key, 0) + r["count"]
    return [{"period": k, "count": v} for k, v in sorted(buckets.items())]


def overview(
    source: str | None = None,
    contact: str | None = None,
    period: str | None = None,
    fmt: str = "pipe",
    top: int = 10,
) -> str:
    """Hierarchical overview of cached messages, aggregated in SQL.

    Same views and output as before: top-level (per source), source
    drill-down (senders + threads), contact drill-down (sources + quarters).
    """
    all_cfg = commands._ensure_sources()
    start, end = commands._parse_period(period) if period else (None, None)
    where = {
        "start": start,
        "end": end,
        # Drop entries from mailboxes their prefix no longer points at (ts4k#87).
        "mailboxes": commands._current_mailboxes(),
    }
    labels = commands._SOURCE_LABELS

    if contact:
        rows = cache.group_counts(
            ("source", "month"), source=source,
            sender_terms=_contact_terms(contact), **where,
        )
        if not rows:
            return f"No cached messages for contact {contact!r}."
        groups = _by_source(rows)
        data: dict[str, Any] = {
            "level": "contact",
            "contact": contact,
            "total": sum(r["count"] for r in rows),
            "source_count": len(groups),
            "sources": [
                {
                    "prefix": src,
                    "label": labels.get(src, src),
                    "count": sum(r["count"] for r in groups[src]),
                    "date_start": _span(groups[src])[0],
                    "date_end": _span(groups[src])[1],
                }
                for src in sorted(groups)
            ],
            "periods": _quarters(rows),
        }
        return format_overview(data, fmt=fmt)

    resolve = _sender_resolver(commands._sibling_prefixes(all_cfg))

    if source:
        rows = cache.group_counts(("source", "sender"), source=source, **where)
        if not rows:
            return f"No cached messages for source {source!r}."
        n_threads, top_threads = cache.thread_counts(source=source, top=top, **where)
        if n_threads < 3:
            top_threads = []
        date_start, date_end = _span(rows)
        data = {
            "level": "source",
            "prefix": source,
            "label": labels.get(source, source),
            "total": sum(r["count"] for r in rows),
            "date_start": date_start,
            "date_end": date_end,
            "top_senders": _top_senders(rows, resolve, top),
            "top_threads": top_threads,
        }
        return format_overview(data, fmt=fmt)

    rows = cache.group_counts(("source", "sender"), **where)
    live_meters = commands._live_meters(all_cfg)
    if not rows and not live_meters:
        return "Cache is empty. Run: ts4k preload --source <prefix>"

    groups = _by_source(rows)
    sources_list = []
    for src in sorted(groups):
        date_start, date_end = _span(groups[src])
        entry: dict[str, Any] = {
            "prefix": src,
            "label": labels.get(src, src),
            "count": sum(r["count"] for r in groups[src]),
            "date_start": date_start,
            "date_end": date_end,
            "top_senders": _top_senders(groups[src], resolve, top)[:5],
        }
        if live_meters.get(src):
            entry["meters"] = live_meters[src]
        sources_list.append(entry)
    # HTTP notification sources poll live and aren't cached (#31) — show
    # their meter snapshots even with no cached messages.
    for src, src_meters in sorted(live_meters.items()):
        if src not in groups:
            sources_list.append({
                "prefix": src, "label": labels.get(src, src), "count": 0,
                "date_start": "", "date_end": "", "top_senders": [],
                "meters": src_meters,
            })
    data = {
        "level": "top",
        "total": sum(r["count"] for r in rows),
        "source_count": len(groups),
        "sources": sources_list,
    }
    return format_overview(data, fmt=fmt)


# ---------------------------------------------------------------------------
# list --offline
# ---------------------------------------------------------------------------


async def list_offline(
    source: str | None = None,
    query: str | None = None,
    count: int = 20,
    fmt: str = "pipe",
    filter: bool = False,
    ref_table: Any = None,
    sender: str | None = None,
    domain: str | None = None,
    since: str | None = None,
    threads: bool = False,
) -> commands.CommandResult:
    """``ts4k list --offline``: same filters and output as ``list``, from the cache.

    *query* is full-text searched (FTS5) over subject, sender and body;
    every word must match (prefix match).  No adapter is contacted.
    """
    all_sources = (source or "all").strip().lower() == "all"
    # Domain and skip-list filters run after the query, so they need the
    # full match set to still return *count* rows.
    post = bool(domain or filter)
    rows = cache.search_fts(
        query or "",
        sources=None if all_sources else commands._resolve_prefixes(source),
        since=commands._resolve_since_to_utc(since),
        sender=sender,
        mailboxes=commands._current_mailboxes(),
        limit=None if post else count,
    )
    if domain:
        rows = [r for r in rows if commands._matches_post_filters(r, domain=domain)]
    if filter:
        rows = apply_filters(rows, filters.get_config())
    rows = rows[:count]
    if not rows:
        return commands.CommandResult(error="No cached messages found.")

    output, ref_map = commands._format_rows(rows, fmt, ref_table, threads)
    return commands.CommandResult(
        output=output, messages_processed=len(rows), ref_map=ref_map
    )


# ---------------------------------------------------------------------------
# cache prune
# ---------------------------------------------------------------------------


def cache_prune(max_age_days: int | None = None, max_bytes: int | None = None) -> str:
    """``ts4k cache prune``: drop old messages and/or cap cache size."""
    if max_age_days is None and max_bytes is None:
        return "Nothing to prune: pass --max-age-days N and/or --max-bytes N."
    if (max_age_days is not None and max_age_days < 0) or (max_bytes is not None and max_bytes < 0):
        return "Error: --max-age-days and --max-bytes must be 0 or more."
    r = cache.prune(max_age_days=max_age_days, max_bytes=max_bytes)
    return (
        f"Pruned {r['removed']} cached messages "
        f"({estimate_size(r['bytes_before'])} -> {estimate_size(r['bytes_after'])})."
    )
