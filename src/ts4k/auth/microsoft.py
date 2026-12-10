"""Microsoft OAuth credential management for ts4k.

Handles OAuth 2.0 via MSAL device code flow for Microsoft Graph API.
Credentials are cached per-client under ~/.config/ts4k/microsoft/<client_id>/.

Device code flow is used (no browser redirect needed) — suitable for
headless servers, WSL, and SSH sessions.
"""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

from datetime import datetime, timedelta, timezone

import httpx
import msal

from ts4k.auth.health import TokenHealth
from ts4k.state._io import write_secret_atomic

logger = logging.getLogger(__name__)

GRAPH_MAIL_READ_SCOPES = [
    "https://graph.microsoft.com/Mail.Read",
    "https://graph.microsoft.com/Mail.Read.Shared",
    "https://graph.microsoft.com/User.Read",
]

def _default_config_dir() -> Path:
    """Resolve auth config dir: env var → global default.

    Auth intentionally ignores ``.ts4k/`` in cwd — credentials stay global
    unless ``TS4K_CONFIG_DIR`` is explicitly set (e.g. Docker).
    """
    import os

    env = os.environ.get("TS4K_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "ts4k"


def _cache_path(client_id: str, config_dir: Path) -> Path:
    """Return the token cache path for a given client_id."""
    return config_dir / "microsoft" / client_id / "token_cache.json"


def _load_cache(cache_file: Path) -> tuple[msal.SerializableTokenCache, bool]:
    """Load the MSAL token cache, tolerating a corrupt file.

    Returns ``(cache, corrupt)``.  On a parse failure the cache comes back
    empty and *corrupt* is True — callers fall through to device-code
    re-auth instead of crashing on the same file forever (ts4k#104).
    """
    cache = msal.SerializableTokenCache()
    if not cache_file.is_file():
        return cache, False
    try:
        cache.deserialize(cache_file.read_text(encoding="utf-8"))
        logger.debug("Loaded token cache from %s", cache_file)
        return cache, False
    except ValueError as exc:
        logger.warning(
            "Token cache at %s is corrupt (%s) — starting with an empty "
            "cache; re-authentication will be required",
            cache_file, exc,
        )
        return msal.SerializableTokenCache(), True


def get_credentials(
    client_id: str,
    tenant_id: str = "common",
    scopes: list[str] | None = None,
    config_dir: Path | None = None,
    username: str | None = None,
) -> dict:
    """Load or create OAuth credentials for the given app registration.

    Tries ``acquire_token_silent()`` first.  Falls back to device code flow
    (prints instructions to stderr so they don't pollute stdout/pipe output).

    When *username* is provided (e.g. a mailbox email), the cached account
    matching that username is preferred.  This matters when multiple Microsoft
    accounts are authenticated under the same app registration.

    Returns a dict with at least ``access_token``.

    Raises ``ValueError`` if *client_id* is empty.
    Raises ``RuntimeError`` if the auth flow fails.
    """
    if not client_id:
        raise ValueError(
            "client_id is required for Microsoft auth. "
            "Setup guide: https://github.com/peterdrier/ts4k/blob/main/docs/setup-o365.md"
        )

    scopes = scopes or GRAPH_MAIL_READ_SCOPES
    config_dir = config_dir or _default_config_dir()

    # Load or create token cache.  A corrupt file yields an empty cache so
    # the device-code flow below can re-establish auth.
    cache_file = _cache_path(client_id, config_dir)
    cache, _ = _load_cache(cache_file)

    authority = f"https://login.microsoftonline.com/{tenant_id}"
    app = msal.PublicClientApplication(
        client_id, authority=authority, token_cache=cache
    )

    # Try silent acquisition first.
    accounts = app.get_accounts()
    if accounts:
        # Pick the account matching the requested username, or fall back
        # to the first account if no username was specified.
        account = _find_account(accounts, username)
        result = app.acquire_token_silent_with_error(scopes, account=account)
        if result and "access_token" in result:
            _persist_cache(cache, cache_file)
            logger.debug("Token acquired silently for %s", account.get("username", "?"))
            return result
        logger.warning(
            "Silent token acquisition failed (%s); falling back to device flow",
            _silent_failure_reason(result),
        )

    # Fall back to device code flow.
    flow = app.initiate_device_flow(scopes=scopes)
    if "user_code" not in flow:
        raise RuntimeError(
            f"Device flow initiation failed: {flow.get('error_description', flow)}"
        )

    # Print device code instructions to stderr (not stdout).
    print(flow["message"], file=sys.stderr)

    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise RuntimeError(
            f"Authentication failed: {result.get('error_description', result)}"
        )

    _persist_cache(cache, cache_file)
    logger.info("Authenticated via device code flow, token cached at %s", cache_file)
    return result


_AADSTS_RE = re.compile(r"AADSTS\d+")


def _silent_failure_reason(result: dict | None) -> str:
    """Short, token-free reason from a failed silent-acquisition result.

    Keeps the AADSTS code plus the first sentence of the description; drops
    the Trace ID / Correlation ID / Timestamp lines MSAL appends.
    """
    if not isinstance(result, dict):
        return "no refresh token in cache"
    desc = str(result.get("error_description") or "")
    desc = re.split(r"\s*(?:\r?\n|Trace ID:|Correlation ID:|Timestamp:)", desc, maxsplit=1)[0].strip()
    code = _AADSTS_RE.search(desc)
    if code:
        rest = desc.replace(code.group(0), "", 1).lstrip(" :-")
        desc = f"{code.group(0)} {rest}".strip()
    if not desc:
        desc = str(result.get("error") or "unknown error")
    return desc


def _find_account(accounts: list[dict], username: str | None) -> dict:
    """Find the MSAL account matching *username*, or return the first one."""
    if username and len(accounts) > 1:
        needle = username.lower()
        for acct in accounts:
            if acct.get("username", "").lower() == needle:
                return acct
    return accounts[0]


def validate_token(
    client_id: str,
    tenant_id: str = "common",
    scopes: list[str] | None = None,
    config_dir: Path | None = None,
    username: str | None = None,
) -> TokenHealth:
    """Check token health via silent acquisition — no device code flow.

    Returns a TokenHealth with status:
      - "ok": silent token acquisition succeeded
      - "auth": no cached token or refresh failed — needs re-auth
      - "na": client_id is empty (not configured)
      - "error": unexpected error during validation
    """
    if not client_id:
        return TokenHealth(status="na", expiry=None, scopes=[], detail="no client_id")

    scopes = scopes or GRAPH_MAIL_READ_SCOPES
    config_dir = config_dir or _default_config_dir()

    cache_file = _cache_path(client_id, config_dir)
    if not cache_file.is_file():
        return TokenHealth(
            status="auth", expiry=None, scopes=[], detail="no token cache"
        )

    try:
        cache, corrupt = _load_cache(cache_file)
        if corrupt:
            return TokenHealth(
                status="auth",
                expiry=None,
                scopes=[],
                detail=(
                    "token cache corrupt — re-auth needed "
                    "(run: ts4k auth <prefix>)"
                ),
            )

        authority = f"https://login.microsoftonline.com/{tenant_id}"
        app = msal.PublicClientApplication(
            client_id, authority=authority, token_cache=cache
        )

        accounts = app.get_accounts()
        if not accounts:
            return TokenHealth(
                status="auth", expiry=None, scopes=[], detail="no cached accounts"
            )

        account = _find_account(accounts, username)
        result = app.acquire_token_silent_with_error(scopes, account=account)

        if result and "access_token" in result:
            _persist_cache(cache, cache_file)
            expires_in = result.get("expires_in", 3600)
            expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
            return TokenHealth(
                status="ok",
                expiry=expiry,
                scopes=scopes,
                detail="valid",
            )

        return TokenHealth(
            status="auth",
            expiry=None,
            scopes=scopes,
            detail=f"silent acquisition failed: {_silent_failure_reason(result)}",
        )
    except Exception as exc:
        return TokenHealth(
            status="error", expiry=None, scopes=[], detail=f"validation error: {exc}"
        )


def _persist_cache(cache: msal.SerializableTokenCache, cache_file: Path) -> None:
    """Write the token cache to disk if it has changed.

    All O365 sources share this file and ts4k processes overlap (dashboard
    polls vs. CLI runs), so the write must be atomic: a plain truncate+write
    interleaved across two writers left a stale tail behind and took every
    O365 source down at once (ts4k#104).
    """
    if cache.has_state_changed:
        write_secret_atomic(cache_file, cache.serialize())


def build_graph_client(
    client_id: str,
    tenant_id: str = "common",
    config_dir: Path | None = None,
    scopes: list[str] | None = None,
    username: str | None = None,
) -> httpx.AsyncClient:
    """Build an authenticated ``httpx.AsyncClient`` for Microsoft Graph.

    The client has ``base_url`` set to ``https://graph.microsoft.com/v1.0``
    and a default ``Authorization: Bearer <token>`` header.

    When *username* is provided, the matching cached account is preferred
    (relevant when multiple Microsoft accounts share one app registration).

    This is a synchronous call (token acquisition may block for device code
    flow).  The returned client is async and must be used with ``await``.
    """
    creds = get_credentials(
        client_id, tenant_id=tenant_id, scopes=scopes, config_dir=config_dir,
        username=username,
    )
    token = creds["access_token"]

    return httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
