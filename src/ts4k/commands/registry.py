"""Provider registry, CommandResult, and source config resolution."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ts4k.adapters import wa_bridge_auth
from ts4k.adapters.caldav_cal import CaldavAdapter, CaldavAdapterConfig
from ts4k.adapters.gcal import GcalAdapter, GcalAdapterConfig
from ts4k.adapters.github import GitHubAdapter, GitHubAdapterConfig
from ts4k.adapters.gmail import GmailAdapter, GmailAdapterConfig
from ts4k.adapters.http import HTTPAdapter, HTTPAdapterConfig
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig
from ts4k.adapters.o365cal import O365CalAdapter, O365CalAdapterConfig
from ts4k.adapters.whatsapp import WhatsAppAdapter, WhatsAppAdapterConfig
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


_CAL_PROVIDERS = ("gcal", "o365cal", "caldav")

# Providers that carry no messages — excluded from message stats.
_NON_MESSAGE_PROVIDERS = (*_CAL_PROVIDERS, "carddav")


def _make_adapter(
    prefix: str, cfg: dict[str, Any]
) -> GmailAdapter | WhatsAppAdapter | O365Adapter | GitHubAdapter | HTTPAdapter | GcalAdapter | O365CalAdapter | CaldavAdapter | None:
    """Create an adapter instance from a source config entry."""
    provider = cfg.get("provider", "").lower()

    if provider == "gmail":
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

    if provider == "whatsapp":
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
                level=cfg.get("level"),
            ),
            prefix=prefix,
        )

    if provider == "o365":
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

    if provider == "github":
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

    if provider == "http":
        url = cfg.get("url", "")
        if not url:
            logger.warning("HTTP source %r missing url", prefix)
            return None
        return HTTPAdapter(
            HTTPAdapterConfig(url=url, header=cfg.get("header")),
            prefix=prefix,
        )

    if provider == "gcal":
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

    if provider == "o365cal":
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

    if provider == "caldav":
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

    if provider == "carddav":
        # Contacts are not messages: CardDAV sources are reached only by
        # `ts4k contacts sync`, never by the message fan-out.
        return None

    logger.warning("Unknown provider %r for source %r", provider, prefix)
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

    provider_map = {
        "wa": "whatsapp", "outlook": "o365", "office": "o365", "365": "o365",
        "gh": "github",
        "google-calendar": "gcal", "calendar": "gcal", "cal": "gcal",
        "o365-calendar": "o365cal", "outlook-calendar": "o365cal",
        "apple": "caldav", "icloud": "caldav", "apple-calendar": "caldav",
    }
    provider = provider_map.get(source, source)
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
        if cfg.get("provider", "").lower() in cache.CACHEABLE_PROVIDERS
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
      ``cache.CACHEABLE_PROVIDERS``

    *headers*, if given, is a pre-loaded list of this source's cached headers
    (see ``cached_headers_by_source``) — pass it to avoid reloading the whole
    cache index per call. ``None`` (default) loads just this source's headers.

    Note: this reflects what ts4k has *cached* so far, not a live mailbox
    count — a source that's never been queried also reports "empty".
    """
    if provider and provider.lower() not in cache.CACHEABLE_PROVIDERS:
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
