"""Provider registry, CommandResult, and source config resolution."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ts4k.adapters import wa_bridge_auth
from ts4k.adapters.caldav_cal import CaldavAdapter, CaldavAdapterConfig
from ts4k.adapters.carddav import CarddavAdapter
from ts4k.adapters.gcal import GcalAdapter, GcalAdapterConfig
from ts4k.adapters.github import GitHubAdapter, GitHubAdapterConfig
from ts4k.adapters.gmail import GmailAdapter, GmailAdapterConfig
from ts4k.adapters.http import HTTPAdapter, HTTPAdapterConfig
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig
from ts4k.adapters.o365cal import O365CalAdapter, O365CalAdapterConfig
from ts4k.adapters.whatsapp import WhatsAppAdapter, WhatsAppAdapterConfig
from ts4k.auth.health import TokenHealth
from ts4k.state import cache, sources

logger = logging.getLogger("ts4k")


# ---------------------------------------------------------------------------
# CommandResult
# ---------------------------------------------------------------------------


@dataclass
class CommandResult:
    """Return type for commands that process messages."""

    output: str = ""
    messages_processed: int = 0
    error: str | None = None
    ref_map: dict[str, int] | None = None  # {full_id: ref_num}
    has_more: bool = False
    remaining: int = 0
    _messages: list[dict] | None = None  # internal: raw messages for watermark tracking
    _truncated_sources: set[str] | None = None  # internal: sources with messages dropped by count
    _continuation_hint: str = ""  # internal: actionable "get more" command


# ---------------------------------------------------------------------------
# Source config resolution
# ---------------------------------------------------------------------------


def _ensure_sources() -> dict[str, dict[str, Any]]:
    """Load source config from sources.json."""
    return sources.list_all()


# ---------------------------------------------------------------------------
# Provider registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderSpec:
    """Everything ts4k knows about one provider, in one place.

    Capability flags describe what the provider's adapter implements today:

    - ``messaging``: message fan-out (whatsnew/list/get/thread)
    - ``calendar``: ``list_events`` and the ``cal`` commands
    - ``contacts``: ``list_contacts`` (``ts4k contacts sync``)
    - ``cacheable``: messages are kept in the local cache
    - ``manage``: at least one mailbox action (archive, label, read, ...)
    - ``draft``: ``create_draft``
    - ``media``: ``download_media``
    - ``thread_ops``: ``modify_thread`` (``manage --thread``)
    """

    name: str
    label: str
    adapter_class: type
    factory: Callable[[str, dict[str, Any]], Any]
    health: Callable[[str, dict[str, Any]], TokenHealth]
    aliases: tuple[str, ...] = ()
    messaging: bool = False
    calendar: bool = False
    contacts: bool = False
    cacheable: bool = False
    manage: bool = False
    draft: bool = False
    media: bool = False
    thread_ops: bool = False


def _make_gmail(prefix: str, cfg: dict[str, Any]) -> GmailAdapter | None:
    email = cfg.get("email")
    if not email:
        return None
    config_dir = cfg.get("config_dir")
    return GmailAdapter(
        GmailAdapterConfig(
            user_email=email,
            config_dir=Path(config_dir) if config_dir else None,
            level=cfg.get("level"),
        ),
        prefix=prefix,
    )


def _make_whatsapp(prefix: str, cfg: dict[str, Any]) -> WhatsAppAdapter | None:
    # "stdio" spawns the Python whatsapp-mcp-server as a subprocess. It is
    # the documented rollback from the HTTP transport (ts4k#71) and stays
    # available while that server exists (whatsapp-mcp#85).
    if (cfg.get("transport") or "http").lower() == "stdio":
        cwd = cfg.get("mcp_cwd", "")
        if not cwd or not os.path.isdir(cwd):
            return None
        cmd = cfg.get("server_command", ["uv", "run", "main.py"])
        if isinstance(cmd, str):
            cmd = cmd.split()
        return WhatsAppAdapter(
            WhatsAppAdapterConfig(
                transport="stdio", server_command=cmd, server_cwd=cwd,
                bridge_store=cfg.get("bridge_store"),
                level=cfg.get("level"),
            ),
            prefix=prefix,
        )
    return WhatsAppAdapter(
        WhatsAppAdapterConfig(
            transport="http",
            bridge_url=cfg.get("bridge_url") or wa_bridge_auth.DEFAULT_BRIDGE_URL,
            bridge_token=cfg.get("bridge_token"),
            bridge_token_file=cfg.get("bridge_token_file"),
            bridge_store=cfg.get("bridge_store"),
            level=cfg.get("level"),
        ),
        prefix=prefix,
    )


def _make_o365(prefix: str, cfg: dict[str, Any]) -> O365Adapter | None:
    client_id = cfg.get("client_id", "")
    if not client_id:
        logger.warning("O365 source %r missing client_id", prefix)
        return None
    return O365Adapter(
        O365AdapterConfig(
            client_id=client_id,
            tenant_id=cfg.get("tenant_id", "common"),
            mailbox=cfg.get("mailbox"),
            email=cfg.get("email"),
            config_dir=Path(cfg["config_dir"]) if cfg.get("config_dir") else None,
            level=cfg.get("level"),
        ),
        prefix=prefix,
    )


def _make_github(prefix: str, cfg: dict[str, Any]) -> GitHubAdapter | None:
    from ts4k.adapters.github import resolve_token
    if not resolve_token(cfg.get("token"), cfg.get("token_file")):
        logger.warning("GitHub source %r has no resolvable token", prefix)
        return None
    return GitHubAdapter(
        GitHubAdapterConfig(
            token=cfg.get("token", ""),
            token_file=cfg.get("token_file"),
            level=cfg.get("level"),
        ),
        prefix=prefix,
    )


def _make_http(prefix: str, cfg: dict[str, Any]) -> HTTPAdapter | None:
    url = cfg.get("url", "")
    if not url:
        logger.warning("HTTP source %r missing url", prefix)
        return None
    return HTTPAdapter(
        HTTPAdapterConfig(url=url, header=cfg.get("header")),
        prefix=prefix,
    )


def _make_gcal(prefix: str, cfg: dict[str, Any]) -> GcalAdapter | None:
    email = cfg.get("email")
    calendar_id = cfg.get("calendar_id")
    if not email or not calendar_id:
        return None
    config = GcalAdapterConfig(
        email=email,
        calendar_id=calendar_id,
        calendar_name=cfg.get("calendar_name", calendar_id),
        timezone=cfg.get("timezone", "UTC"),
        config_dir=Path(cfg["config_dir"]) if cfg.get("config_dir") else None,
        level=cfg.get("level", "readonly"),
    )
    return GcalAdapter(config, prefix=prefix)


def _make_o365cal(prefix: str, cfg: dict[str, Any]) -> O365CalAdapter | None:
    email = cfg.get("email")
    client_id = cfg.get("client_id", "")
    if not email or not client_id:
        return None
    config = O365CalAdapterConfig(
        email=email,
        client_id=client_id,
        tenant_id=cfg.get("tenant_id", "common"),
        calendar_id=cfg.get("calendar_id", "default"),
        calendar_name=cfg.get("calendar_name", ""),
        timezone=cfg.get("timezone", "UTC"),
        config_dir=Path(cfg["config_dir"]) if cfg.get("config_dir") else None,
        level=cfg.get("level", "readonly"),
    )
    return O365CalAdapter(config, prefix=prefix)


def _make_caldav(prefix: str, cfg: dict[str, Any]) -> CaldavAdapter | None:
    email = cfg.get("email")
    calendar_id = cfg.get("calendar_id")
    if not email or not calendar_id:
        return None
    from ts4k.auth.caldav import ICLOUD_CALDAV_URL
    config = CaldavAdapterConfig(
        email=email,
        server_url=cfg.get("server_url", ICLOUD_CALDAV_URL),
        calendar_id=calendar_id,
        calendar_name=cfg.get("calendar_name", ""),
        timezone=cfg.get("timezone", "UTC"),
        config_dir=Path(cfg["config_dir"]) if cfg.get("config_dir") else None,
        level=cfg.get("level", "readonly"),
    )
    return CaldavAdapter(config, prefix=prefix)


def _make_carddav(prefix: str, cfg: dict[str, Any]) -> Any:
    # Looked up at call time so a patched ts4k.adapters.carddav is honoured.
    from ts4k.adapters.carddav import CarddavAdapter, CarddavAdapterConfig
    from ts4k.auth.caldav import ICLOUD_CARDDAV_URL

    return CarddavAdapter(CarddavAdapterConfig(
        email=cfg.get("email", ""),
        server_url=cfg.get("server_url", ICLOUD_CARDDAV_URL),
        config_dir=Path(cfg["config_dir"]) if cfg.get("config_dir") else None,
    ))


# Token-health validators.  Lazy imports so patches on validate_token()
# work correctly in tests.


def _health_whatsapp(prefix: str, cfg: dict[str, Any]) -> TokenHealth:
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


def _health_google(prefix: str, cfg: dict[str, Any]) -> TokenHealth:
    provider = cfg.get("provider", "").lower()
    from ts4k.auth.google import validate_token
    email = cfg.get("email", "")
    if not email:
        return TokenHealth(status="na", expiry=None, scopes=[], detail="no email configured")
    # Pass required scopes so we can detect under-scoped tokens
    from ts4k.core.levels import parse_level, scopes_for
    required = scopes_for(provider, parse_level(cfg.get("level")))
    return validate_token(email, required_scopes=required or None)


def _health_microsoft(prefix: str, cfg: dict[str, Any]) -> TokenHealth:
    provider = cfg.get("provider", "").lower()
    from ts4k.auth.microsoft import validate_token
    client_id = cfg.get("client_id", "")
    tenant_id = cfg.get("tenant_id", "common") or "common"
    username = cfg.get("mailbox") or cfg.get("email")
    # Pass source-specific scopes instead of defaulting to mail-read
    from ts4k.core.levels import parse_level, scopes_for
    required = scopes_for(provider, parse_level(cfg.get("level")))
    return validate_token(client_id, tenant_id=tenant_id, scopes=required or None, username=username)


def _health_github(prefix: str, cfg: dict[str, Any]) -> TokenHealth:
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


def _health_apple(prefix: str, cfg: dict[str, Any]) -> TokenHealth:
    provider = cfg.get("provider", "").lower()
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


def _health_none(prefix: str, cfg: dict[str, Any]) -> TokenHealth:
    # No credential ts4k can check (HTTP sources carry raw headers).
    provider = cfg.get("provider", "").lower()
    return TokenHealth(status="na", expiry=None, scopes=[], detail=f"unknown provider: {provider}")


_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        "gmail", "Gmail", GmailAdapter, _make_gmail, _health_google,
        messaging=True, cacheable=True, manage=True, draft=True, media=True,
        thread_ops=True,
    ),
    ProviderSpec(
        "whatsapp", "WhatsApp", WhatsAppAdapter, _make_whatsapp, _health_whatsapp,
        aliases=("wa",), messaging=True, media=True,
    ),
    ProviderSpec(
        "o365", "O365", O365Adapter, _make_o365, _health_microsoft,
        aliases=("outlook", "office", "365"),
        messaging=True, cacheable=True, manage=True, draft=True, media=True,
        thread_ops=True,
    ),
    ProviderSpec(
        "github", "GitHub", GitHubAdapter, _make_github, _health_github,
        aliases=("gh",), messaging=True, manage=True,
    ),
    ProviderSpec(
        "http", "HTTP", HTTPAdapter, _make_http, _health_none, messaging=True,
    ),
    ProviderSpec(
        "gcal", "GCal", GcalAdapter, _make_gcal, _health_google,
        aliases=("google-calendar", "calendar", "cal"), calendar=True,
    ),
    ProviderSpec(
        "o365cal", "O365 Cal", O365CalAdapter, _make_o365cal, _health_microsoft,
        aliases=("o365-calendar", "outlook-calendar"), calendar=True,
    ),
    ProviderSpec(
        "caldav", "CalDAV", CaldavAdapter, _make_caldav, _health_apple,
        aliases=("apple", "icloud", "apple-calendar"), calendar=True,
    ),
    ProviderSpec(
        "carddav", "CardDAV", CarddavAdapter, _make_carddav, _health_apple,
        contacts=True,
    ),
)

_BY_NAME = {spec.name: spec for spec in _SPECS}
_BY_ALIAS = {alias: spec.name for spec in _SPECS for alias in spec.aliases}


def all_specs() -> tuple[ProviderSpec, ...]:
    """Every registered provider, in registration order."""
    return _SPECS


def get_spec(provider: str) -> ProviderSpec | None:
    """The spec for a provider name (case-insensitive), or ``None``."""
    return _BY_NAME.get((provider or "").lower())


def providers_with(capability: str) -> tuple[str, ...]:
    """Names of providers whose *capability* flag is set."""
    return tuple(spec.name for spec in _SPECS if getattr(spec, capability))


_CAL_PROVIDERS = providers_with("calendar")

# Providers that carry no messages — excluded from message stats.
_NON_MESSAGE_PROVIDERS = tuple(spec.name for spec in _SPECS if not spec.messaging)

_CACHEABLE_PROVIDERS = providers_with("cacheable")


def _make_adapter(
    prefix: str, cfg: dict[str, Any]
) -> GmailAdapter | WhatsAppAdapter | O365Adapter | GitHubAdapter | HTTPAdapter | GcalAdapter | O365CalAdapter | CaldavAdapter | None:
    """Create an adapter instance from a source config entry."""
    provider = cfg.get("provider", "").lower()
    spec = get_spec(provider)
    if spec is None:
        logger.warning("Unknown provider %r for source %r", provider, prefix)
        return None
    if not (spec.messaging or spec.calendar):
        # Contacts are not messages: CardDAV sources are reached only by
        # `ts4k contacts sync`, never by the message fan-out.
        return None
    try:
        return spec.factory(prefix, cfg)
    except Exception as exc:
        # One mistyped source (level=reed) must not take down the others.
        logger.warning("[%s] bad source config: %r", prefix, exc)
        return None


def _resolve_prefixes(source: str | None) -> list[str]:
    """Determine which source prefixes to query.

    Accepts a specific prefix, a provider name, or ``"all"`` (default).
    """
    raw = (source or "all").strip()
    all_cfg = _ensure_sources()

    if raw.lower() == "all":
        return list(all_cfg.keys())

    # Prefixes keep the case they were added with — exact key wins
    if raw in all_cfg:
        return [raw]

    source = raw.lower()
    if source in all_cfg:
        return [source]

    provider = _BY_ALIAS.get(source, source)
    matches = [
        p for p, c in all_cfg.items() if c.get("provider", "").lower() == provider
    ]
    if matches:
        return matches

    return [source]


def _mailbox_identity(cfg: dict[str, Any]) -> str:
    """Stable mailbox identity for cache namespacing (ts4k#87).

    Source prefixes are user-chosen and reassignable, so cached entries are
    validated against the account the prefix currently points at.  Gmail
    sources are identified by their required ``email``; O365 by the
    configured ``mailbox``, or for /me sources the authenticated username
    recorded as ``email`` at source-add time — so re-authing as a different
    account under the same app registration still invalidates the cache.
    ``client_id/tenant_id`` is the last resort for /me sources added before
    ``email`` was recorded.

    The identity is namespaced by provider (``"gmail:…"``, ``"o365:…"``) so
    repointing a prefix between providers that share an address (e.g. a
    mail migration) still invalidates the old provider's entries.  The
    Gmail adapter's internal cache lookup builds the same form.
    """
    provider = cfg.get("provider", "").lower()
    if provider == "gmail":
        email = cfg.get("email", "")
        return f"gmail:{email}" if email else ""
    if provider == "o365":
        identity = cfg.get("mailbox") or cfg.get("email")
        if not identity:
            identity = f"{cfg.get('client_id', '')}/{cfg.get('tenant_id', 'common')}"
        return f"o365:{identity}"
    return ""


def _current_mailboxes() -> dict[str, str]:
    """Map each cacheable source prefix to its current mailbox identity."""
    return {
        prefix: _mailbox_identity(cfg)
        for prefix, cfg in _ensure_sources().items()
        if cfg.get("provider", "").lower() in _CACHEABLE_PROVIDERS
    }


_ACTIVITY_ACTIVE_DAYS = 30


def source_activity(
    prefix: str, provider: str = "", headers: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Cache-derived activity metadata for a source. Local cache only, no network calls.

    Returns a dict with ``count`` (cached message count), ``newest`` (ISO date
    of the newest cached message, or ``None``), and ``tag``:

    - ``"active"``: newest cached message within the last 30 days
    - ``"low"``: cached messages exist, but the newest is older than 30 days
    - ``"empty"``: no cached messages (nothing fetched yet, or genuinely idle)
    - ``"n/a"``: provider isn't cached locally (WhatsApp, calendars) — see
      ``ProviderSpec.cacheable``

    *headers*, if given, is a pre-loaded list of this source's cached headers
    (see ``cached_headers_by_source``) — pass it to avoid reloading the whole
    cache index per call. ``None`` (default) loads just this source's headers.

    Note: this reflects what ts4k has *cached* so far, not a live mailbox
    count — a source that's never been queried also reports "empty".
    """
    if provider and provider.lower() not in _CACHEABLE_PROVIDERS:
        return {"count": 0, "newest": None, "tag": "n/a"}

    if headers is None:
        cfg = _ensure_sources().get(prefix, {})
        headers = cache.list_headers(
            source=prefix, mailboxes={prefix: _mailbox_identity(cfg)}
        )
    if not headers:
        return {"count": 0, "newest": None, "tag": "empty"}

    dates = [h.get("date", "") for h in headers if h.get("date")]
    newest = max(dates) if dates else None
    if newest:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_ACTIVITY_ACTIVE_DAYS)) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        tag = "active" if newest >= cutoff else "low"
    else:
        tag = "low"
    return {"count": len(headers), "newest": newest, "tag": tag}


def cached_headers_by_source() -> dict[str, list[dict[str, Any]]]:
    """Load the entire cache index once and group headers by source prefix.

    Pass the result's per-prefix lists to ``source_activity(..., headers=...)``
    when computing activity for every configured source, so callers don't
    reload and rescan the full cache index once per source.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for h in cache.list_headers(mailboxes=_current_mailboxes()):
        groups.setdefault(h.get("source", ""), []).append(h)
    return groups


def _prefix_from_id(prefixed_id: str, all_cfg: dict[str, dict[str, Any]]) -> str:
    """Extract source prefix from a prefixed ID like ``'g:xxx'``."""
    for prefix in sorted(all_cfg.keys(), key=len, reverse=True):
        if prefixed_id.startswith(f"{prefix}:"):
            return prefix
    if ":" in prefixed_id:
        return prefixed_id.split(":")[0]
    # No colon found — likely wrong syntax (e.g. 'ts4k g inbox')
    known = ", ".join(sorted(all_cfg.keys())) if all_cfg else "none configured"
    raise ValueError(
        f"Invalid message ID {prefixed_id!r} — expected format like 'g:abc123'.\n"
        f"  Configured sources: {known}\n"
        f"  Did you mean: ts4k list --source {prefixed_id}?"
    )
