"""Auth command handlers."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _cmd_auth(args: argparse.Namespace) -> None:
    """Handle the unified auth command — authenticate or validate tokens."""
    from ts4k.state import sources as src_mod

    target = getattr(args, "target", None)
    check_only = getattr(args, "check", False)
    no_calendar = getattr(args, "no_calendar", False)

    all_sources = src_mod.list_all()

    # Resolve target -> list of (prefix, cfg) pairs to process
    targets: list[tuple[str, dict]] = []
    if target:
        # 1. Try as source prefix
        cfg = src_mod.get(target)
        if cfg:
            targets = [(target, cfg)]
        else:
            # 2. Try as provider name
            by_prov = src_mod.by_provider(target)
            if by_prov:
                targets = list(by_prov.items())
            else:
                print(f"Error: '{target}' is not a known source prefix or provider.")
                print(f"Sources: {', '.join(all_sources.keys()) or '(none)'}")
                print("Providers: gmail, o365 (gcal/o365cal share auth with gmail/o365)")
                sys.exit(1)
    elif check_only:
        # --check with no target -> check all
        targets = list(all_sources.items())
    else:
        # No target, no --check -> show help
        print("Usage: ts4k auth [target] [--check] [--no-calendar]")
        print()
        print("Target resolution:")
        print("  1. Source prefix first (g, gn, o, oc) — auths that specific source")
        print("  2. Provider name (gmail, o365) — auths all sources of that provider")
        print("  3. Omitted + --check — validates all sources")
        print("  4. Omitted without --check — shows this help")
        print()
        print("Examples:")
        print("  ts4k auth g                  Auth source 'g' (resolves email from config)")
        print("  ts4k auth gmail              Auth all Gmail sources")
        print("  ts4k auth o                  Auth source 'o' (O365, device code flow)")
        print("  ts4k auth --check            Validate all sources, no re-auth")
        print("  ts4k auth g --check          Validate just source 'g'")
        sys.exit(0)

    if not targets:
        print("No sources configured. Add one first: ts4k src add <prefix> <provider> ...")
        sys.exit(1)

    if check_only:
        _auth_check(targets)
    else:
        _auth_interactive(targets, no_calendar)


def _auth_check(targets: list[tuple[str, dict]]) -> None:
    """Validate tokens for one or more sources — no interactive flows."""
    from ts4k.commands import check_token_health

    any_bad = False
    for prefix, cfg in targets:
        health = check_token_health(prefix, cfg)
        provider = cfg.get("provider", "?")
        detail = cfg.get("email") or cfg.get("mailbox") or ""
        suffix = ""
        if health.status == "auth":
            reason = f" — {health.detail}" if health.detail else ""
            suffix = f"{reason} — ts4k auth {prefix}"
            any_bad = True
        elif health.status == "error":
            suffix = f" — {health.detail}"
            any_bad = True
        print(f"  {prefix:<4}{provider:<10}{detail:<30}[{health.status}]{suffix}")

    if any_bad:
        sys.exit(1)


def _auth_interactive(targets: list[tuple[str, dict]], no_calendar: bool) -> None:
    """Run interactive auth for one or more sources.

    Processes all targets even if some fail — reports errors inline
    and exits 1 at the end if any source failed.
    """
    any_failed = False
    for prefix, cfg in targets:
        provider = cfg.get("provider", "").lower()

        try:
            if provider in ("gmail", "gcal"):
                _auth_google(prefix, cfg, no_calendar)
            elif provider in ("o365", "o365cal"):
                _auth_o365(prefix, cfg, no_calendar)
            elif provider == "whatsapp":
                _auth_whatsapp(prefix, cfg)
            elif provider in ("caldav", "carddav"):
                from ts4k.auth.caldav import (
                    ICLOUD_CARDDAV_URL,
                    credentials_path,
                    is_icloud_carddav_url,
                )
                email = cfg.get("email", "<your-apple-id>")
                server_url = cfg.get("server_url", ICLOUD_CARDDAV_URL)
                is_generic_carddav = provider == "carddav" and not is_icloud_carddav_url(server_url)
                print(f"  {prefix}: {provider} — no OAuth; uses an app-specific password")
                print("        Generate one at https://account.apple.com "
                      "(Sign-In and Security → App-Specific Passwords),")
                if is_generic_carddav:
                    from ts4k.adapters.carddav import carddav_credential_key
                    key = carddav_credential_key(email, server_url)
                    print(f"        then store it with: ts4k src add {prefix} carddav "
                          f"email={email} server_url={server_url}")
                else:
                    alias = "apple-contacts" if provider == "carddav" else "apple"
                    key = email
                    print(f"        then store it with: ts4k src add {prefix} {alias} email={email}")
                # src add only prompts when no credential is stored, so a revoked
                # password has to be removed first or the re-run is a no-op.
                config_dir = Path(cfg["config_dir"]) if cfg.get("config_dir") else None
                print(f"        Replacing a revoked password? delete "
                      f"{credentials_path(key, config_dir)} first.")
            else:
                print(f"  {prefix}: unknown provider '{provider}' — skipping")
        except SystemExit:
            any_failed = True
        except Exception as exc:
            print(f"  {prefix}: error — {exc}")
            any_failed = True

    if any_failed:
        sys.exit(1)


def _auth_whatsapp(prefix: str, cfg: dict) -> None:
    """Report how a WhatsApp source authenticates — there is nothing to run.

    The WhatsApp session lives in the bridge (paired by QR, once). What ts4k
    needs is the bridge's HMAC key, which the operator pastes in rather than
    obtains through a flow.
    """
    from ts4k.adapters import wa_bridge_auth

    if (cfg.get("transport") or "http").lower() == "stdio":
        print(f"  {prefix}: whatsapp (stdio) — session-based, no auth needed")
        return
    if wa_bridge_auth.resolve_bridge_token(cfg.get("bridge_token"), cfg.get("bridge_token_file")):
        print(f"  {prefix}: whatsapp — bridge key configured, nothing to authorize")
        return
    print(f"  {prefix}: whatsapp — no bridge key configured")
    print("        The bridge mints one at <whatsapp-bridge>/store/api_token on first run.")
    print(f"        ts4k src add {prefix} whatsapp "
          "bridge_token_file=/path/to/whatsapp-bridge/store/api_token")


def _auth_google(prefix: str, cfg: dict, no_calendar: bool) -> None:
    """Authenticate a Google source (gmail or gcal)."""
    from ts4k.auth.google import get_credentials, union_scopes_for_email
    from ts4k.core.levels import parse_level, scopes_for

    email = cfg.get("email", "")
    if not email:
        print(f"Error: source '{prefix}' has no email configured.")
        sys.exit(1)

    # Build scopes: union of ALL Google sources for this email.
    # Gmail and gcal share one token per email, so authing any source
    # must request scopes for all sources to avoid overwriting.
    source_level = cfg.get("level")
    provider = cfg.get("provider", "gmail")
    scopes = scopes_for(provider, parse_level(source_level)) or []
    scopes.extend(
        s for s in union_scopes_for_email(email, include_calendar_readonly=not no_calendar)
        if s not in scopes
    )

    try:
        creds = get_credentials(email, scopes=scopes or None)
        print(f"Authenticated {prefix} ({email}) successfully.")

        # Show granted scopes — creds.scopes echoes the REQUESTED set even
        # when Google under-grants; the actual grant is in granted_scopes.
        if creds.granted_scopes is not None:
            granted = set(creds.granted_scopes)
        else:
            granted = set(creds.scopes or [])
        scope_labels = sorted(s.rsplit("/", 1)[-1] for s in granted)
        print(f"Scopes: {', '.join(scope_labels)}")

        # Verify Google granted everything we asked for
        missing = set(scopes) - granted
        if missing:
            missing_labels = ", ".join(sorted(s.rsplit("/", 1)[-1] for s in missing))
            print(f"Warning: Google granted fewer scopes than requested — missing: {missing_labels}")
            print("  The OAuth app registration (Google Cloud console → OAuth consent screen)")
            print("  or the Workspace admin policy for this domain likely blocks these scopes.")

    except FileNotFoundError as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    except Exception as exc:
        print(f"Authentication failed for {prefix}: {exc}")
        sys.exit(1)


def _auth_o365(prefix: str, cfg: dict, no_calendar: bool) -> None:
    """Authenticate an O365 source (o365 or o365cal)."""
    from ts4k.auth.microsoft import get_credentials as get_ms_credentials
    from ts4k.core.levels import AccessLevel, parse_level, scopes_for
    from ts4k.state import sources as src_mod

    client_id = cfg.get("client_id", "")
    tenant_id = cfg.get("tenant_id", "common") or "common"

    if not client_id:
        print(f"Error: source '{prefix}' is missing client_id.")
        print(f"Fix it: ts4k src add {prefix} o365 client_id=<id> tenant_id=<tid>")
        sys.exit(1)

    # Build scopes from source level
    source_level = cfg.get("level")
    provider = cfg.get("provider", "o365")
    scopes = scopes_for(provider, parse_level(source_level)) or []

    # Include calendar scopes by default
    if not no_calendar:
        cal_readonly_scopes = scopes_for("o365cal", AccessLevel.READONLY)
        scopes.extend(s for s in cal_readonly_scopes if s not in scopes)

        # Collect higher o365cal scopes if they exist for this client_id
        all_sources = src_mod.list_all()
        for pfx, src_cfg in all_sources.items():
            if src_cfg.get("provider") == "o365cal" and src_cfg.get("client_id") == client_id:
                cal_level = parse_level(src_cfg.get("level"))
                cal_scopes = scopes_for("o365cal", cal_level)
                scopes.extend(s for s in cal_scopes if s not in scopes)

    try:
        result = get_ms_credentials(client_id, tenant_id=tenant_id, scopes=scopes or None)
        print(f"Authenticated {prefix} (client {client_id[:8]}...) successfully.")

    except Exception as exc:
        print(f"Authentication failed for {prefix}: {exc}")
        sys.exit(1)

    # Re-auth may have signed in a different account under the same app
    # registration. /me sources are identified by the recorded email for
    # cache invalidation (ts4k#87), so record the account from the token
    # result that just authenticated — the raw cache scan is only a
    # fallback, since with multiple cached accounts its first entry need
    # not be the one these credentials represent.
    if provider == "o365" and not cfg.get("mailbox"):
        username = (result.get("id_token_claims") or {}).get("preferred_username")
        if not username:
            from ts4k.commands import _resolve_o365_username
            username = _resolve_o365_username(cfg)
        if username and username != cfg.get("email"):
            src_mod.update_fields(prefix, email=username)
            print(f"Recorded account: {username}")
