# src/ts4k/core/levels.py
"""Permission levels for ts4k source connections.

Each source has an access level that gates which operations are allowed
and determines which OAuth scopes are requested at auth time.

Levels are cumulative — each level includes all capabilities of lower levels:
  readonly (default) — read messages, list, search
  modify             — readonly + archive, label, mark read/unread, trash
  draft              — modify + create draft messages
  send               — draft + send (calendar invites; WhatsApp text only)

Email send is intentionally not implemented — ts4k never sends email.
WhatsApp send is the one messaging exception: CLI-only, text-only,
allowlisted and robot-prefixed (see ts4k.adapters.whatsapp).
"""

from __future__ import annotations

from enum import IntEnum


class AccessLevel(IntEnum):
    """Permission tier for a source connection."""
    READONLY = 0
    MODIFY = 1
    DRAFT = 2
    SEND = 3  # Calendar + WhatsApp only. ts4k never sends email.


def parse_level(value: str | None) -> AccessLevel:
    """Parse a level string to an AccessLevel. None defaults to READONLY."""
    if value is None:
        return AccessLevel.READONLY
    return AccessLevel[value.upper()]


def check_level(current: AccessLevel, required: AccessLevel, operation: str,
                *, provider: str | None = None) -> None:
    """Raise PermissionError if current level is below required.

    SEND level is blocked for email (ts4k never sends email) but permitted
    for calendar providers (invites are a normal workflow) and for WhatsApp,
    whose adapter enforces its own guardrails (text only, allowlist, prefix).
    """
    if required >= AccessLevel.SEND:
        if provider not in ("gcal", "o365cal", "caldav", "whatsapp"):
            raise NotImplementedError(
                f"Operation '{operation}' requires level 'send', which is "
                "intentionally not implemented for email. "
                "ts4k never sends email."
            )
    if current < required:
        raise PermissionError(
            f"Operation '{operation}' requires level='{required.name.lower()}', "
            f"but source is configured as level='{current.name.lower()}'. "
            f"Update with: ts4k src add <prefix> <provider> level={required.name.lower()}"
        )


# -- OAuth scope maps per provider per level --------------------------------

_GMAIL_SCOPES: dict[AccessLevel, list[str]] = {
    AccessLevel.READONLY: ["https://www.googleapis.com/auth/gmail.readonly"],
    AccessLevel.MODIFY: ["https://www.googleapis.com/auth/gmail.modify"],
    AccessLevel.DRAFT: ["https://www.googleapis.com/auth/gmail.modify"],
    AccessLevel.SEND: ["https://www.googleapis.com/auth/gmail.modify"],
}

_GCAL_SCOPES: dict[AccessLevel, list[str]] = {
    AccessLevel.READONLY: ["https://www.googleapis.com/auth/calendar.readonly"],
    AccessLevel.MODIFY: ["https://www.googleapis.com/auth/calendar"],
    AccessLevel.DRAFT: ["https://www.googleapis.com/auth/calendar"],
    AccessLevel.SEND: ["https://www.googleapis.com/auth/calendar"],
}

_O365_CAL_SCOPES: dict[AccessLevel, list[str]] = {
    AccessLevel.READONLY: [
        "https://graph.microsoft.com/Calendars.Read",
        "https://graph.microsoft.com/User.Read",
    ],
    AccessLevel.MODIFY: [
        "https://graph.microsoft.com/Calendars.ReadWrite",
        "https://graph.microsoft.com/User.Read",
    ],
    AccessLevel.DRAFT: [
        "https://graph.microsoft.com/Calendars.ReadWrite",
        "https://graph.microsoft.com/User.Read",
    ],
    AccessLevel.SEND: [
        "https://graph.microsoft.com/Calendars.ReadWrite",
        "https://graph.microsoft.com/User.Read",
    ],
}

_O365_SCOPES: dict[AccessLevel, list[str]] = {
    AccessLevel.READONLY: [
        "https://graph.microsoft.com/Mail.Read",
        "https://graph.microsoft.com/Mail.Read.Shared",
        "https://graph.microsoft.com/User.Read",
    ],
    AccessLevel.MODIFY: [
        "https://graph.microsoft.com/Mail.ReadWrite",
        "https://graph.microsoft.com/Mail.ReadWrite.Shared",
        "https://graph.microsoft.com/User.Read",
    ],
    AccessLevel.DRAFT: [
        "https://graph.microsoft.com/Mail.ReadWrite",
        "https://graph.microsoft.com/Mail.ReadWrite.Shared",
        "https://graph.microsoft.com/User.Read",
    ],
    AccessLevel.SEND: [
        "https://graph.microsoft.com/Mail.ReadWrite",
        "https://graph.microsoft.com/Mail.Send",
        "https://graph.microsoft.com/Mail.ReadWrite.Shared",
        "https://graph.microsoft.com/User.Read",
    ],
}


def scopes_for(provider: str, level: AccessLevel) -> list[str]:
    """Return the OAuth scopes required for a provider at a given level."""
    provider = provider.lower()
    if provider == "gmail":
        return list(_GMAIL_SCOPES.get(level, []))
    if provider == "o365":
        return list(_O365_SCOPES.get(level, []))
    if provider == "gcal":
        return list(_GCAL_SCOPES.get(level, []))
    if provider == "o365cal":
        return list(_O365_CAL_SCOPES.get(level, []))
    return []
