"""Manage commands — contacts, filters, cache, and mailbox actions."""

from __future__ import annotations

from typing import Any

from ts4k.commands.messages import _resolve_ref
from ts4k.commands.registry import (
    _ensure_sources,
    _mailbox_identity,
    _make_adapter,
    get_spec,
    providers_with,
)
from ts4k.core.format import (
    estimate_size,
    format_contact_context,
)
from ts4k.state import cache, contacts, filters, sources
from ts4k.state.refs import RefTable


def manage_contacts(
    action: str | None = None,
    alias: str | None = None,
    identifiers: list[str] | None = None,
    term: str | None = None,
) -> str:
    """Manage contacts (link, unlink, find, list). Returns output string."""
    lines: list[str] = []

    if action == "link":
        if not alias or not identifiers:
            return "Error: alias and at least one identifier required."
        result = contacts.link(alias, *identifiers)
        return f"{alias}: {' | '.join(result)}"

    elif action == "unlink":
        if not alias:
            return "Error: alias required."
        if identifiers:
            result = contacts.unlink(alias, *identifiers)
            if result is None:
                return f"{alias}: (removed)"
            return f"{alias}: {' | '.join(result)}"
        else:
            contacts.unlink(alias)
            return f"{alias}: (removed)"

    elif action == "find":
        if not term:
            return "Error: search term required."
        results = contacts.find(term)
        if not results:
            return "No matches."
        for a, idents in sorted(results.items()):
            lines.append(f"{a}: {' | '.join(idents)}")
        return "\n".join(lines)

    else:  # "list" or default
        all_contacts = contacts.list_all()
        if not all_contacts:
            return "No contacts."
        for a, idents in sorted(all_contacts.items()):
            lines.append(f"{a}: {' | '.join(idents)}")
        return "\n".join(lines)


def _plan_contact_import(
    records: list[dict], existing: dict[str, list[str]]
) -> dict:
    """Turn CardDAV records into proposed identity-map links.

    Returns ``{"links": [(alias, [identifier, ...])], "conflicts": [str],
    "skipped": {reason: count}}``.  Nothing is written — an existing alias
    or an identifier already owned by another alias is reported as a
    conflict and left alone, so hand-made links survive an import.
    """
    from ts4k.adapters.carddav import normalize_phone

    links: list[tuple[str, list[str]]] = []
    conflicts: list[str] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    # Emit identifiers under every configured source of the matching
    # provider, so filtering by source prefix (e.g. _contact_to_query)
    # finds them regardless of what the user named their sources. Fall
    # back to the canonical letter if no such source is configured, so
    # import still works standalone.
    email_prefixes = list(sources.by_provider("gmail")) + list(sources.by_provider("o365"))
    if not email_prefixes:
        email_prefixes = ["g"]
    phone_prefixes = list(sources.by_provider("whatsapp"))
    if not phone_prefixes:
        phone_prefixes = ["w"]

    # identifier -> alias that already owns it (stored links first, then
    # links proposed earlier in this run)
    owner = {ident: alias for alias, idents in existing.items() for ident in idents}
    # aliases already proposed earlier in this run (not yet in `existing`)
    proposed: set[str] = set()

    for record in records:
        alias = " ".join(record.get("display_name", "").lower().split())
        if not alias:
            skip("no name")
            continue

        idents: list[str] = []
        seen: set[str] = set()

        def add_ident(ident: str) -> None:
            if ident not in seen:
                seen.add(ident)
                idents.append(ident)

        for email in record.get("emails", []):
            for p in email_prefixes:
                add_ident(f"{p}:{email}")
        for phone in record.get("phones", []):
            jid = normalize_phone(phone)
            if jid is None:
                skip("phone number without a country code (+ or 00)")
            else:
                for p in phone_prefixes:
                    add_ident(f"{p}:{jid}")

        if not idents:
            skip("no phone or email")
            continue

        if alias in existing:
            if set(idents) <= set(existing[alias]):
                skip("already up to date")
            else:
                conflicts.append(f"{alias}|alias already exists")
            continue

        if alias in proposed:
            conflicts.append(f"{alias}|duplicate in import")
            continue

        taken = [(i, owner[i]) for i in idents if i in owner]
        if taken:
            ident, other = taken[0]
            conflicts.append(f"{alias}|{ident} already linked to '{other}'")
            continue

        links.append((alias, idents))
        proposed.add(alias)
        for ident in idents:
            owner[ident] = alias

    return {"links": links, "conflicts": conflicts, "skipped": skipped}


def _format_contact_plan(
    prefix: str, email: str, records: list[dict], plan: dict, applied: bool
) -> str:
    """Render an import plan as the preview (or the applied summary)."""
    lines = [f"CardDAV {prefix} ({email}): {len(records)} records"]

    if plan["links"]:
        header = "LINKED" if applied else "LINKS"
        lines.append("")
        lines.append(f"{header} ({len(plan['links'])}):")
        for alias, idents in plan["links"]:
            lines.append("|".join([alias, *idents]))

    if plan["conflicts"]:
        lines.append("")
        lines.append(
            f"CONFLICTS ({len(plan['conflicts'])} — stored values left unchanged):"
        )
        lines.extend(plan["conflicts"])

    if plan["skipped"]:
        lines.append("")
        lines.append("SKIPPED:")
        for reason, count in sorted(plan["skipped"].items()):
            lines.append(f"{count}|{reason}")

    lines.append("")
    if applied:
        lines.append(f"Applied {len(plan['links'])} links to the contact map.")
    else:
        lines.append("Preview only — nothing written. Re-run with --apply to commit.")
    return "\n".join(lines)


async def sync_contacts(source: str | None = None, apply: bool = False) -> str:
    """Import an address book from a CardDAV source into the identity map.

    Preview-first: without *apply* this fetches, plans, and prints — the
    contact map is not touched.
    """
    all_cfg = _ensure_sources()
    books = {
        p: c for p, c in all_cfg.items()
        if c.get("provider", "").lower() in providers_with("contacts")
    }

    if source:
        cfg = books.get(source)
        if cfg is None:
            configured = ", ".join(sorted(books)) or "none"
            return (
                f"Error: {source!r} is not a CardDAV source "
                f"(configured: {configured})."
            )
        prefix = source
    elif not books:
        return (
            "Error: no CardDAV source configured. Add one with:\n"
            "  ts4k src add ic apple-contacts email=you@icloud.com"
        )
    elif len(books) > 1:
        return (
            f"Error: multiple CardDAV sources ({', '.join(sorted(books))}) — "
            f"pick one with --source."
        )
    else:
        prefix, cfg = next(iter(books.items()))

    email = cfg.get("email", "")
    if not email:
        return f"Error: CardDAV source {prefix!r} has no email configured."

    adapter = get_spec(cfg["provider"]).factory(prefix, cfg)
    async with adapter:
        records = await adapter.list_contacts()

    plan = _plan_contact_import(records, contacts.list_all())

    if apply:
        for alias, idents in plan["links"]:
            contacts.link(alias, *idents)

    return _format_contact_plan(prefix, email, records, plan, applied=apply)


def contact_context(who: str, fmt: str = "pipe") -> str:
    """Cross-platform dossier for one person — cache + contact map only."""
    from ts4k import enrich

    return format_contact_context(enrich.contact_dossier(who), fmt=fmt)


def manage_filters(action: str | None = None, value: str | None = None) -> str:
    """Manage skip filters. Returns output string."""
    if action == "add-sender":
        result = filters.add_sender(value or "")
        return f"skip_senders: {', '.join(result)}"
    elif action == "rm-sender":
        result = filters.remove_sender(value or "")
        return f"skip_senders: {', '.join(result) or '(empty)'}"
    elif action == "add-domain":
        result = filters.add_domain(value or "")
        return f"skip_domains: {', '.join(result)}"
    elif action == "rm-domain":
        result = filters.remove_domain(value or "")
        return f"skip_domains: {', '.join(result) or '(empty)'}"
    elif action == "add-pattern":
        result = filters.add_pattern(value or "")
        return f"skip_patterns: {', '.join(result)}"
    elif action == "rm-pattern":
        result = filters.remove_pattern(value or "")
        return f"skip_patterns: {', '.join(result) or '(empty)'}"
    elif action == "add-category":
        result = filters.add_category(value or "")
        return f"skip_categories: {', '.join(result)}"
    elif action == "rm-category":
        result = filters.remove_category(value or "")
        return f"skip_categories: {', '.join(result) or '(empty)'}"
    elif action == "skip-groups":
        val = (value or "").lower() in ("true", "yes", "on", "1")
        result = filters.set_skip_groups(val)
        return f"skip_groups: {result}"
    elif action == "reset":
        filters.reset()
        return "Filters reset to defaults."
    else:  # "show" or default
        config = filters.get_config()
        lines = [
            f"skip_senders:  {', '.join(config['skip_senders']) or '(none)'}",
            f"skip_domains:  {', '.join(config['skip_domains']) or '(none)'}",
            f"skip_groups:   {config['skip_groups']}",
            f"skip_patterns: {', '.join(config['skip_patterns']) or '(none)'}",
            f"skip_categories: {', '.join(config['skip_categories']) or '(none)'}",
        ]
        return "\n".join(lines)


def manage_cache(
    action: str | None = None,
    source: str | None = None,
    stale: bool = False,
) -> str:
    """Manage message cache. Returns output string."""
    if action == "clear":
        removed = cache.clear(source=source, stale_only=stale)
        scope = f"source {source}" if source else "all sources"
        qualifier = " stale" if stale else ""
        return f"Cleared {removed}{qualifier} cached messages ({scope})."

    # Default: stats
    s = cache.stats()
    lines = [f"Cache: {s['total']} messages, {s['bodies']} bodies"]
    if s["stale"]:
        lines[0] += f" ({s['stale']} stale)"

    if s["by_source"]:
        for src, n in sorted(s["by_source"].items()):
            label = {"g": "Gmail", "o": "O365"}.get(src, src)
            lines.append(f"  {label}: {n} messages")

    lines.append(f"  Index: {estimate_size(s['index_bytes'])}")
    lines.append(f"  Bodies: {estimate_size(s['bodies_bytes'])}")

    if s["oldest"]:
        lines.append(f"  Range: {s['oldest'][:10]} .. {s['newest'][:10]}")

    lines.append(f"  Schema: v{s['schema_version']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Manage commands (#19)
# ---------------------------------------------------------------------------


async def _thread_id_for(
    adapter: Any, mid: str, mailbox: str | None = None
) -> str:
    """Map a message ID to its thread ID.

    Cache first; one read as fallback.  A ref from a ``--threads`` listing is
    already a thread ID — the read fails there, so *mid* passes through.
    """
    cached = cache.get_message(mid, mailbox=mailbox)
    tid = (cached or {}).get("thread_id")
    if tid:
        return tid
    try:
        msg = await adapter.read_message(mid)
    except Exception:
        return mid
    return msg.get("thread_id") or mid


async def manage_message(
    action: str,
    msg_id: str,
    label: str | None = None,
    folder: str | None = None,
    dry_run: bool = False,
    ref_table: RefTable | None = None,
    thread: bool = False,
) -> str:
    """Execute a management action on one or more messages.

    msg_id can be comma-separated for batch operations.
    Actions: archive, unarchive, label, unlabel, read, unread, trash, list-labels.

    When *thread* is set the action covers every message in each thread
    (Gmail: one API call per thread; O365: $batch).
    """
    # Resolve refs to full IDs
    ids = [_resolve_ref(mid.strip(), ref_table) for mid in msg_id.split(",")]

    if action == "list-labels":
        prefix = ids[0].split(":")[0] if ids else None
        if not prefix:
            return "Error: provide a source-prefixed ID (e.g. g:123)"
        cfg = sources.get(prefix)
        if not cfg:
            return f"Error: unknown source {prefix!r}"
        adapter = _make_adapter(prefix, cfg)
        if not adapter:
            return f"Error: failed to create adapter for {prefix!r}"
        try:
            async with adapter:
                labels = await adapter.list_labels()
            lines = [f"{lbl['name']} ({lbl.get('type', '')})" for lbl in labels]
            return "\n".join(lines) if lines else "No labels found."
        except PermissionError as e:
            return f"Error: {e}"
        except NotImplementedError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error listing labels: {e}"

    thread_calls: dict[tuple[str, str], tuple[str, dict]] = {}

    async def _apply(adapter: Any, prefix: str, cfg: dict[str, Any], mid: str) -> str:
        if thread:
            if action in ("label", "unlabel") and not label:
                return f"{mid}: error — --label required"
            tid = await _thread_id_for(
                adapter, mid, mailbox=_mailbox_identity(cfg)
            )
            key = (prefix, tid)
            if key in thread_calls:
                first_mid, prev_r = thread_calls[key]
                return (
                    f"{mid}: {prev_r.get('status', 'ok')} "
                    f"(same thread as {first_mid}, already {action}ed)"
                )
            r = await adapter.modify_thread(tid, action, label)
            thread_calls[key] = (mid, r)
        elif action == "archive":
            r = await adapter.archive_message(mid)
        elif action == "unarchive":
            r = await adapter.unarchive_message(mid)
        elif action == "label":
            if not label:
                return f"{mid}: error — --label required"
            r = await adapter.label_message(mid, label)
        elif action == "unlabel":
            if not label:
                return f"{mid}: error — --label required"
            r = await adapter.unlabel_message(mid, label)
        elif action == "read":
            r = await adapter.mark_read(mid)
        elif action == "unread":
            r = await adapter.mark_unread(mid)
        elif action == "trash":
            r = await adapter.trash_message(mid)
        elif action == "move":
            if not folder:
                return f"{mid}: error — --folder required"
            r = await adapter.move_to_folder(mid, folder)
        else:
            return f"{mid}: error — unknown action {action!r}"
        return f"{mid}: {r.get('status', 'ok')}"

    def _error(mid: str, prefix: str, e: Exception) -> str:
        if isinstance(e, PermissionError):
            return f"{mid}: {e}"
        if isinstance(e, NotImplementedError) and thread:
            return (
                f"{mid}: error — thread operations not supported for "
                f"source {prefix!r} (Gmail and O365 only)"
            )
        return f"{mid}: error — {e}"

    # Output keeps input order; the work is grouped by source so each
    # adapter connects once per batch rather than once per message.
    results: list[str | None] = [None] * len(ids)
    groups: dict[str, list[tuple[int, str]]] = {}
    for i, mid in enumerate(ids):
        prefix = mid.split(":")[0] if ":" in mid else None
        if not prefix:
            results[i] = f"{mid}: error — missing source prefix"
            continue

        if dry_run:
            detail = ""
            if label:
                detail += f" label={label}"
            if folder:
                detail += f" folder={folder}"
            scope = " (whole thread)" if thread else ""
            results[i] = f"{mid}: would {action}{scope}{detail}"
            continue

        groups.setdefault(prefix, []).append((i, mid))

    for prefix, group in groups.items():
        cfg = sources.get(prefix)
        if not cfg:
            for i, mid in group:
                results[i] = f"{mid}: error — unknown source {prefix!r}"
            continue

        adapter = _make_adapter(prefix, cfg)
        if not adapter:
            for i, mid in group:
                results[i] = f"{mid}: error — failed to create adapter"
            continue

        try:
            async with adapter:
                for i, mid in group:
                    try:
                        results[i] = await _apply(adapter, prefix, cfg, mid)
                    except Exception as e:
                        results[i] = _error(mid, prefix, e)
        except Exception as e:
            # Connect (or disconnect) failed: every unfinished message in
            # this source's group reports it.
            for i, mid in group:
                if results[i] is None:
                    results[i] = _error(mid, prefix, e)

    return "\n".join(r for r in results if r is not None)
