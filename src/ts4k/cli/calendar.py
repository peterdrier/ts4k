"""Calendar command handlers."""

from __future__ import annotations

import argparse

from ts4k import commands
from ts4k.cli.common import _refs_path
from ts4k.state.refs import RefTable


async def _cmd_cal(args: argparse.Namespace) -> None:
    """Default: show today's events."""
    return await _cmd_cal_today(args)


async def _cmd_cal_today(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    result = await commands.cal_today(
        source=getattr(args, "source", None),
        fmt=getattr(args, "format", "pipe") or "pipe",
        ref_table=refs, context=getattr(args, "context", False),
    )
    refs.save(_refs_path(getattr(args, "key", None)))
    print(result.output)


async def _cmd_cal_tomorrow(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    result = await commands.cal_tomorrow(
        source=getattr(args, "source", None),
        fmt=getattr(args, "format", "pipe") or "pipe",
        ref_table=refs, context=getattr(args, "context", False),
    )
    refs.save(_refs_path(getattr(args, "key", None)))
    print(result.output)


async def _cmd_cal_week(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    result = await commands.cal_week(
        source=getattr(args, "source", None),
        fmt=getattr(args, "format", "pipe") or "pipe",
        ref_table=refs, context=getattr(args, "context", False),
    )
    refs.save(_refs_path(getattr(args, "key", None)))
    print(result.output)


async def _cmd_cal_next(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    result = await commands.cal_next(
        source=getattr(args, "source", None),
        count=args.count or args.n or 10,
        fmt=getattr(args, "format", "pipe") or "pipe",
        ref_table=refs,
    )
    refs.save(_refs_path(getattr(args, "key", None)))
    print(result.output)


async def _cmd_cal_range(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    result = await commands.cal_range(
        source=getattr(args, "source", None),
        from_date=args.from_date, to_date=args.to_date,
        fmt=getattr(args, "format", "pipe") or "pipe",
        ref_table=refs,
    )
    refs.save(_refs_path(getattr(args, "key", None)))
    print(result.output)


async def _cmd_cal_event(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    output = await commands.cal_event(
        ref_or_id=args.ref,
        source=getattr(args, "source", None),
        fmt=getattr(args, "format", "pipe") or "pipe",
        ref_table=refs, context=getattr(args, "context", True),
    )
    print(output)


async def _cmd_cal_create(args: argparse.Namespace) -> None:
    attendees = [e.strip() for e in args.attendees.split(",")] if args.attendees else None
    output = await commands.cal_create(
        source=args.source, title=args.title, start=args.start, end=args.end,
        description=args.description, location=args.location,
        attendees=attendees,
    )
    print(output)


async def _cmd_cal_update(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    fields = {}
    for f in ("title", "start", "end", "description", "location"):
        val = getattr(args, f, None)
        if val is not None:
            fields[f] = val
    output = await commands.cal_update(
        ref_or_id=args.ref,
        source=getattr(args, "source", None),
        ref_table=refs, **fields,
    )
    print(output)


async def _cmd_cal_rsvp(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(getattr(args, "key", None)))
    output = await commands.cal_rsvp(
        ref_or_id=args.ref,
        source=getattr(args, "source", None),
        status=args.status, ref_table=refs,
    )
    print(output)


async def _cmd_cal_setup(args: argparse.Namespace) -> None:
    """Interactive calendar setup wizard."""
    from ts4k.state import sources as src_mod

    all_sources = src_mod.list_all()

    # Find Google accounts from gmail sources
    google_emails = {}
    for pfx, cfg in all_sources.items():
        if cfg.get("provider") == "gmail":
            email = cfg.get("email")
            if email:
                google_emails[email] = pfx

    # Find O365 accounts from o365 sources (skip shared-mailbox sources)
    o365_accounts = {}
    for pfx, cfg in all_sources.items():
        if cfg.get("provider") == "o365":
            if cfg.get("mailbox"):
                continue  # Shared mailbox — O365CalAdapter only supports /me
            email = cfg.get("email") or ""
            if not email:
                # Resolve from MSAL token cache
                from ts4k.commands import _resolve_o365_username
                email = _resolve_o365_username(cfg) or ""
            client_id = cfg.get("client_id", "")
            tenant_id = cfg.get("tenant_id", "common")
            if client_id and email:
                o365_accounts[email] = (pfx, client_id, tenant_id)

    if not google_emails and not o365_accounts:
        print("No Gmail or O365 sources found. Add a source first.")
        return

    # Collect all available calendars
    all_cals = []
    for email, gmail_prefix in google_emails.items():
        print(f"\nFound Google account: {email} (from source '{gmail_prefix}')")
        print(f"Fetching calendars for {email}...")
        try:
            cals = await commands.cal_list_calendars(email)
        except Exception as e:
            print(f"  Error: {e}")
            continue
        for cal in cals:
            # Skip already-configured calendars
            already = any(
                c.get("provider") == "gcal" and c.get("email") == email and c.get("calendar_id") == cal["id"]
                for c in all_sources.values()
            )
            if already:
                print(f"  (skipped: {cal['summary']} — already configured)")
                continue
            all_cals.append({"email": email, **cal})
            print(f"  {len(all_cals)}. {cal['summary']}" + (" (primary)" if cal.get("primary") else ""))

    for email, (o365_prefix, client_id, tenant_id) in o365_accounts.items():
        email_display = email
        print(f"\nFound O365 account: {email_display}")
        print("Fetching calendars...")
        try:
            cals = await commands.cal_list_o365_calendars(email, client_id, tenant_id)
        except Exception as e:
            print(f"  Error: {e}")
            continue
        for cal in cals:
            already = any(
                c.get("provider") == "o365cal" and c.get("client_id") == client_id and c.get("calendar_id") == cal["id"]
                for c in all_sources.values()
            )
            if already:
                print(f"  (skipped: {cal['summary']} — already configured)")
                continue
            all_cals.append({"email": email, "client_id": client_id, "tenant_id": tenant_id, "provider": "o365cal", **cal})
            print(f"  {len(all_cals)}. {cal['summary']}" + (" (primary)" if cal.get("primary") else "") + " [O365]")

    if not all_cals:
        print("\nNo new calendars to add.")
        return

    # Selection
    choice = input("\nWhich calendars? (comma-separated, or 'all'): ").strip()
    if choice.lower() == "all":
        selected = all_cals
    else:
        indices = [int(i.strip()) - 1 for i in choice.split(",") if i.strip().isdigit()]
        selected = [all_cals[i] for i in indices if 0 <= i < len(all_cals)]

    if not selected:
        print("No calendars selected.")
        return

    # Assign prefixes and add
    for cal in selected:
        suggested = _suggest_cal_prefix(cal["summary"], all_sources, provider=cal.get("provider", "gcal"))
        prefix = input(f"Prefix for '{cal['summary']}'? [{suggested}]: ").strip() or suggested

        if prefix in all_sources:
            print(f"  Prefix '{prefix}' already in use — skipping.")
            continue

        provider = cal.get("provider", "gcal")
        if provider == "o365cal":
            src_mod.add(
                prefix,
                provider="o365cal",
                email=cal["email"],
                client_id=cal["client_id"],
                tenant_id=cal["tenant_id"],
                calendar_id=cal["id"],
                calendar_name=cal["summary"],
                timezone=cal.get("timezone", "UTC"),
                level="readonly",
            )
        else:
            src_mod.add(
                prefix,
                provider="gcal",
                email=cal["email"],
                calendar_id=cal["id"],
                calendar_name=cal["summary"],
                timezone=cal.get("timezone", "UTC"),
                level="readonly",
            )
        all_sources[prefix] = {}  # Track for collision detection
        print(f"  Added '{cal['summary']}' as '{prefix}' (readonly)")

    print(f"\nAdded {len(selected)} calendar source(s).")


def _suggest_cal_prefix(name: str, existing: dict, provider: str = "gcal") -> str:
    """Suggest a short prefix for a calendar name."""
    base = {"o365cal": "oc", "caldav": "cc"}.get(provider, "gc")
    # Use first letter of each word after base
    words = name.lower().replace("@", " ").replace(".", " ").split()
    if words and words[0] not in ("primary", "my"):
        suffix = words[0][:1]
        candidate = f"{base}{suffix}"
    else:
        candidate = base

    # Avoid collisions
    if candidate not in existing:
        return candidate
    for i in range(2, 10):
        if f"{candidate}{i}" not in existing:
            return f"{candidate}{i}"
    return candidate
