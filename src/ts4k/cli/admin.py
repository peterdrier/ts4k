"""Admin command handlers — status, sources, preload, overview."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ts4k import commands
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig
from ts4k.cli.calendar import _suggest_cal_prefix
from ts4k.cli.common import _shown
from ts4k.state import sources


def _cmd_status(args: argparse.Namespace) -> None:
    sessions = asyncio.run(commands.whatsapp_sessions())
    if getattr(args, "live", False):
        mbox = asyncio.run(
            commands.get_mailbox_stats(
                source=getattr(args, "source", None),
            )
        )
        print(commands.get_status(
            sessions=sessions,
            mailbox_stats_data=mbox,
            fmt=getattr(args, "format", "pipe") or "pipe",
        ))
    else:
        print(commands.get_status(sessions=sessions))


def _local_timezone() -> str:
    """Best-effort IANA name for the system's local timezone; falls back to UTC."""
    import zoneinfo
    tz = os.environ.get("TZ")
    if tz:
        try:
            zoneinfo.ZoneInfo(tz)
            return tz
        except Exception:
            pass
    try:
        resolved = Path("/etc/localtime").resolve()
        parts = resolved.parts
        if "zoneinfo" in parts:
            name = "/".join(parts[parts.index("zoneinfo") + 1:])
            zoneinfo.ZoneInfo(name)
            return name
    except Exception:
        pass
    return "UTC"


def _prompt_password(prompt: str) -> str:
    """Prompt for a secret, echoing '*' per character; getpass fallback off-TTY."""
    if not sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt)
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    print(prompt, end="", flush=True)
    chars: list[str] = []
    try:
        tty.setraw(fd)
        while True:
            ch = sys.stdin.read(1)
            if ch in ("\r", "\n"):
                break
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch in ("\x7f", "\b"):
                if chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            chars.append(ch)
            sys.stdout.write("*")
            sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print()
    return "".join(chars)


def _ensure_apple_password(
    email: str, *, is_icloud: bool, server_url: str, username: str | None = None,
    store_server_url: bool = True, config_dir: Path | None = None,
    credential_key: str | None = None,
) -> str | None:
    """Make sure an app-specific password is stored for *email*.

    Returns ``"existing"`` when one was already on disk, ``"saved"`` when
    the user entered a new one, or ``None`` if the prompt was aborted.

    CalDAV and CardDAV share one credential file because Apple issues one
    app-specific password per Apple ID, not per service.  Its
    ``server_url`` is read back by the CalDAV adapter, so an iCloud
    contacts setup stores the CalDAV sibling endpoint, not the contacts
    host — the CardDAV adapter takes its base URL from the source config.
    Generic (non-iCloud) CardDAV setups pass ``store_server_url=False`` for
    the same reason: the CardDAV adapter never reads the shared file's
    ``server_url``, so writing the CardDAV endpoint there would only risk
    poisoning a CalDAV source that later reuses the same email.

    ``credential_key`` overrides the credential file's directory name
    (default: *email*).  Generic CardDAV setups pass an endpoint-scoped key
    (``<email>#carddav#<hash>``, see ``carddav_credential_key``) so they
    neither silently reuse a CalDAV credential for the same email — which
    may be a different password for a different service — nor collide
    with another generic CardDAV server that happens to share the same
    email.
    """
    from ts4k.auth.caldav import ICLOUD_CALDAV_URL, load_credentials, save_credentials

    key = credential_key or email
    if load_credentials(key, config_dir) is not None:
        return "existing"

    print("An app-specific password is required "
          "(https://account.apple.com → Sign-In and Security → "
          "App-Specific Passwords; needs 2FA).")
    pw = None
    for _attempt in range(3):
        raw = _prompt_password(f"App-specific password for {email}: ")
        # Apple's app-specific passwords are pasted as "xxxx xxxx xxxx xxxx"
        # and stripped to "xxxx-xxxx-xxxx-xxxx"; a generic server's password
        # has no such format and must be stored exactly as entered.
        stripped = "".join(raw.split())
        looks_apple = bool(re.fullmatch(r"[a-z]{4}-[a-z]{4}-[a-z]{4}-[a-z]{4}", stripped))
        if is_icloud and not looks_apple and re.fullmatch(r"[a-z]{16}", stripped):
            # Apple's account page also renders the password space-grouped
            # ("xxxx xxxx xxxx xxxx"); stripping whitespace above collapses
            # that to 16 contiguous letters instead of the hyphenated form
            # — re-hyphenate so it passes the format check below and is
            # stored the same way as a hyphenated paste.
            stripped = "-".join(stripped[i:i + 4] for i in range(0, 16, 4))
            looks_apple = True
        # Apple-format normalization applies ONLY to iCloud — a generic
        # server's password may legitimately be 16 lowercase letters (or
        # Apple-shaped) and must be stored byte-for-byte as entered
        candidate = stripped if is_icloud else raw
        if not candidate.strip():
            print("No password entered — aborting.")
            return None
        if is_icloud and not looks_apple:
            print("That doesn't look like an Apple app-specific password "
                  f"(expected xxxx-xxxx-xxxx-xxxx, got {len(stripped)} characters) "
                  "— try again.")
            continue
        pw = candidate
        break
    if pw is None:
        print("Too many failed attempts — aborting.")
        return None

    save_credentials(
        key, username=username or email, app_password=pw,
        server_url=ICLOUD_CALDAV_URL if is_icloud
        else (server_url if store_server_url else ""),
        config_dir=config_dir,
    )
    print(f"Saved credentials for {email}.")
    return "saved"


def _cmd_sources(args: argparse.Namespace) -> None:
    """Handle the src command — manage source config."""
    action = getattr(args, "action", None)

    if action == "add":
        prefix = args.prefix
        provider = args.provider.lower()
        kwargs: dict[str, Any] = {}
        # Fields that must be stored as lists (space-split from CLI string)
        _LIST_FIELDS = {"server_command"}
        # Fields that accumulate across repeated key=value occurrences
        # instead of the last one winning (http source auth headers, #31).
        _APPEND_FIELDS = {"header"}
        for kv in (args.params or []):
            if "=" in kv:
                k, v = kv.split("=", 1)
                k, v = k.strip(), v.strip()
                if k in _LIST_FIELDS:
                    kwargs[k] = v.split()
                elif k in _APPEND_FIELDS:
                    kwargs.setdefault(k, []).append(v)
                else:
                    kwargs[k] = v
            elif "@" in kv:
                # Bare email address — treat as email=value
                kwargs["email"] = kv.strip()

        # Apple/iCloud preset → generic caldav provider
        from ts4k.auth.caldav import ICLOUD_CALDAV_URL
        _CALDAV_ALIASES = {"apple": ICLOUD_CALDAV_URL, "icloud": ICLOUD_CALDAV_URL,
                           "apple-calendar": ICLOUD_CALDAV_URL}
        if provider in _CALDAV_ALIASES:
            kwargs.setdefault("server_url", _CALDAV_ALIASES[provider])
            provider = "caldav"

        if provider == "caldav":
            email = kwargs.get("email")
            if not email:
                print("Error: email is required for CalDAV sources.")
                print(f"Usage: ts4k src add {prefix} apple email=you@icloud.com")
                return
            kwargs.setdefault("server_url", ICLOUD_CALDAV_URL)
            config_dir_path = Path(kwargs["config_dir"]) if kwargs.get("config_dir") else None

            stored = _ensure_apple_password(
                email,
                is_icloud=kwargs["server_url"] == ICLOUD_CALDAV_URL,
                server_url=kwargs["server_url"],
                username=kwargs.get("username"),
                config_dir=config_dir_path,
            )
            if stored is None:
                return
            fresh = stored == "saved"

            tz_default = kwargs.get("timezone") or _local_timezone()

            if "calendar_id" not in kwargs:
                print(f"Fetching calendars for {email}...")
                try:
                    cals = asyncio.run(
                        commands.cal_list_caldav_calendars(email, config_dir_path)
                    )
                except Exception as e:
                    print(f"Error: could not list calendars — {e}")
                    if fresh:
                        from ts4k.auth.caldav import credentials_path
                        credentials_path(email, config_dir_path).unlink(missing_ok=True)
                        print("Could not connect with that password — discarded the "
                              "saved credentials; run the command again to retry.")
                    return
                if not cals:
                    print("No calendars found.")
                    return
                for i, cal in enumerate(cals, 1):
                    print(f"  {i}. {cal['summary']}")
                choice = input("Which calendars? (comma-separated, or 'all'): ").strip()
                if choice.lower() == "all":
                    selected = cals
                else:
                    indices = [int(i.strip()) - 1
                               for i in choice.split(",") if i.strip().isdigit()]
                    selected = [cals[i] for i in indices if 0 <= i < len(cals)]
                if not selected:
                    print("No calendars selected.")
                    return
                all_sources = sources.list_all()
                for n, cal in enumerate(selected):
                    if n == 0 and prefix not in all_sources:
                        pfx = prefix
                    else:
                        suggested = _suggest_cal_prefix(cal["summary"], all_sources,
                                                        provider="caldav")
                        pfx = input(f"Prefix for '{cal['summary']}'? [{suggested}]: ").strip() or suggested
                    if pfx in all_sources:
                        print(f"  Prefix '{pfx}' already in use — skipping.")
                        continue
                    add_kwargs: dict[str, Any] = dict(
                        provider="caldav", email=email,
                        server_url=kwargs["server_url"],
                        calendar_id=cal["id"], calendar_name=cal["summary"],
                        timezone=tz_default, level="readonly",
                    )
                    if kwargs.get("config_dir"):
                        add_kwargs["config_dir"] = kwargs["config_dir"]
                    sources.add(pfx, **add_kwargs)
                    all_sources[pfx] = {}
                    print(f"  Added '{cal['summary']}' as '{pfx}' (readonly)")
                return
            # calendar_id given explicitly → fall through to generic sources.add
            kwargs.setdefault("timezone", tz_default)

        # Apple/iCloud contacts preset → generic carddav provider
        from ts4k.auth.caldav import ICLOUD_CARDDAV_URL, is_icloud_carddav_url
        if provider in ("apple-contacts", "icloud-contacts"):
            kwargs.setdefault("server_url", ICLOUD_CARDDAV_URL)
            provider = "carddav"

        if provider == "carddav":
            email = kwargs.get("email")
            if not email:
                print("Error: email is required for CardDAV sources.")
                print(f"Usage: ts4k src add {prefix} apple-contacts email=you@icloud.com")
                return
            kwargs.setdefault("server_url", ICLOUD_CARDDAV_URL)
            if urlsplit(kwargs["server_url"]).scheme != "https":
                print(f"Error: {kwargs['server_url']} is not HTTPS — CardDAV requires "
                      f"HTTPS, since credentials would otherwise be sent in cleartext. "
                      f"Use an https:// URL for server_url.")
                return

            from ts4k.adapters.carddav import carddav_credential_key
            is_icloud_contacts = is_icloud_carddav_url(kwargs["server_url"])
            stored = _ensure_apple_password(
                email,
                is_icloud=is_icloud_contacts,
                server_url=kwargs["server_url"],
                username=kwargs.get("username"),
                store_server_url=False,
                config_dir=Path(kwargs["config_dir"]) if kwargs.get("config_dir") else None,
                credential_key=carddav_credential_key(email, kwargs["server_url"]),
            )
            if stored is None:
                return
            if stored == "existing":
                print(f"Reusing the app-specific password already stored for {email}.")
            # Falls through to generic sources.add — contacts are imported by
            # `ts4k contacts sync`, not by any message command.

        if provider == "github":
            from ts4k.adapters.github import resolve_token
            if not resolve_token(kwargs.get("token"), kwargs.get("token_file")):
                print("Error: a GitHub personal access token is required.")
                print(f"Usage: ts4k src add {prefix} github token_file=<path>")
                print("       (or token=<pat>, or set GITHUB_TOKEN)")
                return

        # For O365: inherit client_id/tenant_id from existing O365 source
        # if not explicitly provided (same app registration for all mailboxes).
        if provider == "o365":
            _INHERITABLE = ("client_id", "tenant_id")
            missing = [f for f in _INHERITABLE if f not in kwargs]
            if missing:
                existing = sources.by_provider("o365")
                if existing:
                    donor = next(iter(existing.values()))
                    for f in missing:
                        if f in donor:
                            kwargs[f] = donor[f]
                    inherited = [f for f in missing if f in donor]
                    if inherited:
                        donor_prefix = next(iter(existing))
                        print(f"Inherited {', '.join(inherited)} from source {donor_prefix!r}.")

            if "client_id" not in kwargs:
                print("Error: client_id is required for the first O365 source.")
                print(f"Usage: ts4k src add {prefix} o365 client_id=<id> tenant_id=<tid>")
                return

            # For /me sources (no mailbox), resolve username from MSAL cache
            if "mailbox" not in kwargs:
                from ts4k.commands import _resolve_o365_username
                username = _resolve_o365_username(kwargs)
                if username:
                    kwargs["email"] = username

        if provider == "http":
            if "url" not in kwargs:
                print("Error: url is required for HTTP sources.")
                print(f'Usage: ts4k src add {prefix} http url=<url> header="Name: value"')
                return

        existed = prefix in sources.list_all()
        entry = sources.add(prefix, provider=provider, **kwargs)
        verb = "Updated" if existed else "Added"
        print(f"{verb} source {prefix!r}:")
        for k, v in sorted(entry.items()):
            print(f"  {k}: {_shown(k, v)}")

    elif action == "rm":
        prefix = args.prefix
        if sources.remove(prefix):
            print(f"Removed source {prefix!r}.")
        else:
            print(f"Source {prefix!r} not found.")

    elif action == "note":
        prefix = args.prefix
        text = " ".join(args.text or []).strip()
        updated = sources.set_note(prefix, text)
        if updated is None:
            print(f"Source {prefix!r} not found.")
        elif text:
            print(f"Set note for {prefix!r}: {text}")
        else:
            print(f"Cleared note for {prefix!r}.")

    elif action == "list":
        all_cfg = sources.list_all()
        if not all_cfg:
            print("No sources configured.")
            print("Add one:  ts4k src add g gmail email=you@gmail.com")
            return
        headers_by_source = commands.cached_headers_by_source()
        for prefix, cfg in sorted(all_cfg.items()):
            provider = cfg.get("provider", "?")
            detail = cfg.get("email") or cfg.get("mailbox") or cfg.get("mcp_cwd") or ""
            level = cfg.get("level", "readonly")
            print(f"  {prefix}: {provider} ({detail}) [{level}]")
            act = commands.source_activity(
                prefix, provider, headers=headers_by_source.get(prefix, [])
            )
            if act["tag"] == "n/a":
                print("    activity: n/a (not cached locally)")
            elif act["tag"] == "empty":
                print("    activity: empty (no cached messages yet)")
            else:
                newest = act["newest"][:10] if act["newest"] else "unknown"
                print(f"    activity: {act['tag']} — {act['count']} cached, newest {newest}")
            note = cfg.get("note")
            if note:
                print(f"    note: {note}")
            for k, v in sorted(cfg.items()):
                # "note" is rendered above as its own line; secrets never print.
                if k not in ("provider", "email", "mailbox", "mcp_cwd", "note"):
                    print(f"    {k}: {_shown(k, v)}")

    elif action == "discover":
        asyncio.run(_cmd_discover_o365(args))

    else:
        _cmd_sources(argparse.Namespace(action="list", prefix=None, provider=None, params=None))


async def _cmd_discover_o365(args: argparse.Namespace) -> None:
    """Discover O365 mailboxes for the authenticated user."""
    all_cfg = sources.list_all()

    client_id = tenant_id = None
    for cfg in all_cfg.values():
        if cfg.get("provider", "").lower() == "o365":
            client_id = cfg.get("client_id")
            tenant_id = cfg.get("tenant_id", "common")
            if client_id:
                break

    if not client_id:
        print("Error: No O365 source with client_id configured.")
        sys.exit(1)

    adapter = O365Adapter(
        O365AdapterConfig(client_id=client_id, tenant_id=tenant_id),
        prefix="_discover",
    )

    print("Discovering O365 mailboxes for authenticated user...")
    try:
        async with adapter:
            result = await adapter.discover_mailboxes()
    except Exception as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    primary = result.get("primary", "")
    aliases = result.get("aliases", [])
    display_name = result.get("display_name", "")

    if not primary:
        print("  No mailbox found.")
        return

    print(f"  User:     {display_name}")
    print(f"  Primary:  {primary}")
    if aliases:
        print(f"  Aliases:  {', '.join(aliases)}")
    else:
        print("  Aliases:  (none)")

    all_emails = [primary] + aliases
    existing_mailboxes = {
        cfg.get("mailbox", "").lower()
        for cfg in all_cfg.values()
        if cfg.get("provider", "").lower() == "o365"
    }
    used_prefixes = set(all_cfg.keys())

    print()

    # Generate suggested commands for mailboxes not yet configured.
    next_suffix = ord("a")
    suggestions: list[str] = []
    for email in all_emails:
        if email.lower() in existing_mailboxes:
            continue
        while True:
            candidate = f"o{chr(next_suffix)}"
            next_suffix += 1
            if candidate not in used_prefixes:
                break
        suggestions.append(
            f"  ts4k src add {candidate} o365 mailbox={email}"
        )

    if suggestions:
        print("To add these mailboxes, run:")
        for s in suggestions:
            print(s)
        print()
        print("No extra sign-in needed — your existing auth covers all of them.")
    else:
        print("All discovered mailboxes are already configured.")


async def _cmd_preload(args: argparse.Namespace) -> None:
    """Handle the preload command — paginate history into cache."""
    # Management actions
    if getattr(args, "status", False):
        print(commands.manage_preload("status"))
        return
    cancel_id = getattr(args, "cancel", None)
    if cancel_id:
        print(commands.manage_preload("cancel", cancel_id))
        return

    source = getattr(args, "source", None)
    if not source and not getattr(args, "resume", None):
        print("Error: --source is required (or --resume to continue a job).")
        sys.exit(1)

    if getattr(args, "bg", False):
        if not source:
            print("Error: --source is required with --bg.")
            sys.exit(1)
        result = commands.spawn_background_preload(
            source=source,
            query=getattr(args, "query", None),
            contact=getattr(args, "contact", None),
            since=getattr(args, "since", None),
            pages=getattr(args, "max_pages", 100) or 100,
            batch_size=getattr(args, "page_size", 50) or 50,
            bodies=getattr(args, "bodies", False),
            throttle=getattr(args, "throttle", 0.2) or 0.2,
        )
        print(result)
        return

    result = await commands.preload(
        source=source or "",
        query=getattr(args, "query", None),
        contact=getattr(args, "contact", None),
        since=getattr(args, "since", None),
        pages=getattr(args, "max_pages", 100) or 100,
        batch_size=getattr(args, "page_size", 50) or 50,
        bodies=getattr(args, "bodies", False),
        resume=getattr(args, "resume", None),
        throttle=getattr(args, "throttle", 0.2) or 0.2,
    )
    print(result)


def _cmd_overview(args: argparse.Namespace) -> None:
    output = commands.overview(
        source=getattr(args, "source", None),
        contact=getattr(args, "contact", None),
        period=getattr(args, "period", None),
        fmt=getattr(args, "format", "pipe") or "pipe",
        top=getattr(args, "top", 10) or 10,
    )
    print(output)
