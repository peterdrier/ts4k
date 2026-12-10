"""Token health checks."""

from __future__ import annotations

from typing import Any

from ts4k.auth.health import TokenHealth
from ts4k.commands.registry import get_spec


def check_token_health(prefix: str, cfg: dict[str, Any]) -> "TokenHealth":
    """Check token health for a source, dispatching by provider.

    Returns a TokenHealth with status ok/auth/error/na.
    WhatsApp returns ok (session-based, no token to validate).
    Unknown providers return na.

    Each provider's validator is its ``ProviderSpec.health``.
    """
    provider = cfg.get("provider", "").lower()
    spec = get_spec(provider)
    if spec is None:
        return TokenHealth(status="na", expiry=None, scopes=[], detail=f"unknown provider: {provider}")
    return spec.health(prefix, cfg)


def _sources_needing_auth(all_cfg: dict[str, dict[str, Any]]) -> list[str]:
    """Return prefixes of sources that likely need (re-)authentication."""
    needs: list[str] = []
    for prefix, cfg in all_cfg.items():
        health = check_token_health(prefix, cfg)
        if health.status in ("auth", "error"):
            needs.append(prefix)
    return needs
