"""Token health checks."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from ts4k.adapters import wa_bridge_auth

if TYPE_CHECKING:
    from ts4k.auth.health import TokenHealth


def check_token_health(prefix: str, cfg: dict[str, Any]) -> "TokenHealth":
    """Check token health for a source, dispatching by provider.

    Returns a TokenHealth with status ok/auth/error/na.
    WhatsApp returns ok (session-based, no token to validate).
    Unknown providers return na.

    Uses lazy imports so patches on validate_token() work correctly in tests.
    """
    from ts4k.auth.health import TokenHealth

    provider = cfg.get("provider", "").lower()

    if provider == "whatsapp":
        # The WhatsApp session itself lives in the bridge and has no token ts4k
        # can validate. The HTTP transport does have one — the bridge's HMAC
        # key — and a missing key is the failure an operator hits first.
        if (cfg.get("transport") or "http").lower() == "stdio":
            return TokenHealth(status="ok", expiry=None, scopes=[], detail="session-based")
        if wa_bridge_auth.resolve_bridge_token(
            cfg.get("bridge_token"), cfg.get("bridge_token_file")
        ):
            return TokenHealth(status="ok", expiry=None, scopes=[], detail="bridge key configured")
        return TokenHealth(
            status="auth", expiry=None, scopes=[],
            detail="no bridge key: set bridge_token_file=<bridge>/store/api_token",
        )

    if provider in ("gmail", "gcal"):
        from ts4k.auth.google import validate_token
        email = cfg.get("email", "")
        if not email:
            return TokenHealth(status="na", expiry=None, scopes=[], detail="no email configured")
        # Pass required scopes so we can detect under-scoped tokens
        from ts4k.core.levels import parse_level, scopes_for
        required = scopes_for(provider, parse_level(cfg.get("level")))
        return validate_token(email, required_scopes=required or None)

    if provider in ("o365", "o365cal"):
        from ts4k.auth.microsoft import validate_token
        client_id = cfg.get("client_id", "")
        tenant_id = cfg.get("tenant_id", "common") or "common"
        username = cfg.get("mailbox") or cfg.get("email")
        # Pass source-specific scopes instead of defaulting to mail-read
        from ts4k.core.levels import parse_level, scopes_for
        required = scopes_for(provider, parse_level(cfg.get("level")))
        return validate_token(client_id, tenant_id=tenant_id, scopes=required or None, username=username)

    if provider == "github":
        # A PAT can only be validated by spending an API call, and this runs
        # on every `ts4k status` — report whether one resolves, not whether
        # GitHub still accepts it.  A revoked token surfaces as a 401 on use.
        from ts4k.adapters.github import resolve_token
        if resolve_token(cfg.get("token"), cfg.get("token_file")):
            return TokenHealth(status="ok", expiry=None, scopes=[], detail="PAT configured")
        return TokenHealth(
            status="auth", expiry=None, scopes=[],
            detail=f"no token — run: ts4k src add {prefix} github token_file=<path>",
        )

    if provider in ("caldav", "carddav"):
        # Both share one app-specific password per Apple ID — except a
        # generic (non-iCloud) CardDAV source, which is keyed separately.
        from ts4k.auth.caldav import ICLOUD_CARDDAV_URL, load_credentials
        email = cfg.get("email", "")
        if not email:
            return TokenHealth(status="na", expiry=None, scopes=[], detail="no email configured")
        if provider == "carddav":
            from ts4k.adapters.carddav import carddav_credential_key
            key = carddav_credential_key(email, cfg.get("server_url", ICLOUD_CARDDAV_URL))
        else:
            key = email
        if load_credentials(key, Path(cfg["config_dir"]) if cfg.get("config_dir") else None) is None:
            from ts4k.auth.caldav import is_icloud_carddav_url
            server_url = cfg.get("server_url", ICLOUD_CARDDAV_URL)
            if provider == "carddav" and not is_icloud_carddav_url(server_url):
                # Suggesting the apple-contacts preset here would store an
                # iCloud credential under a different key and clobber the
                # generic source's endpoint
                repair = f"ts4k src add <prefix> carddav email={email} server_url={server_url}"
            else:
                alias = "apple-contacts" if provider == "carddav" else "apple"
                repair = f"ts4k src add <prefix> {alias} email={email}"
            return TokenHealth(status="na", expiry=None, scopes=[],
                               detail=f"no credentials — run: {repair}")
        return TokenHealth(status="ok", expiry=None, scopes=[], detail="app-specific password")

    return TokenHealth(status="na", expiry=None, scopes=[], detail=f"unknown provider: {provider}")


def _sources_needing_auth(all_cfg: dict[str, dict[str, Any]]) -> list[str]:
    """Return prefixes of sources that likely need (re-)authentication."""
    needs: list[str] = []
    for prefix, cfg in all_cfg.items():
        health = check_token_health(prefix, cfg)
        if health.status in ("auth", "error"):
            needs.append(prefix)
    return needs
