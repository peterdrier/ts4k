"""Zero-API contact context — who someone is and what the cache holds from them.

Everything here reads only the local SQLite cache and ``contacts.json``
(including aliases imported from CardDAV).  No adapter is constructed and
no network call is made, so enrichment is free to run on every
``cal event`` and costs nothing when the cache is cold.

- :func:`attendee_context` — one row per attendee for ``cal`` views.
- :func:`contact_dossier` — ``ts4k contacts context ALIAS``.

Counts cover cached providers (Gmail, O365); WhatsApp is never cached, so
its identities are listed but not counted.  ``unread`` is the state as of
when each message was cached.  Dates are UTC; ``core/format.py`` converts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from ts4k import commands
from ts4k.state import cache, contacts, sources

_DIGITS = re.compile(r"\D")
_PHONE = re.compile(r"^\+?[\d\s().-]+$")
_MIN_PHONE_DIGITS = 7
THREADS_PER_SOURCE = 3


@dataclass
class Person:
    """An attendee or contact resolved against the identity map."""

    label: str                      # alias, or the raw address when unknown
    alias: str | None = None
    idents: list[str] = field(default_factory=list)
    terms: list[str] = field(default_factory=list)   # ascii-lowered addresses


def _value(ident: str) -> str:
    """``g:bob@x.com`` → ``bob@x.com`` (identifiers without a prefix pass through)."""
    return ident.split(":", 1)[1] if ":" in ident else ident


def _phone_key(text: str) -> str | None:
    """Digits of a phone number or WhatsApp JID user part, if it looks like one."""
    user, _, domain = text.strip().partition("@")
    if domain and not domain.endswith("whatsapp.net"):
        return None
    if not _PHONE.match(user):
        return None
    digits = _DIGITS.sub("", user)
    return digits if len(digits) >= _MIN_PHONE_DIGITS else None


class IdentityMap:
    """In-memory view of ``contacts.json`` for case-insensitive lookups."""

    def __init__(self) -> None:
        self.aliases: dict[str, list[str]] = {}
        self._by_value: dict[str, str] = {}
        for alias, idents in contacts.list_all().items():
            if not isinstance(idents, list):
                continue
            key = str(alias).lower().strip()
            self.aliases[key] = [str(i) for i in idents]
            for ident in self.aliases[key]:
                for k in (ident, _value(ident)):
                    self._by_value.setdefault(k.strip().lower(), key)
                phone = _phone_key(_value(ident))
                if phone:
                    self._by_value.setdefault(f"tel:{phone}", key)

    def alias_for(self, who: str) -> str | None:
        """Alias for an alias name, identifier, address or phone number."""
        low = who.strip().lower()
        if low in self.aliases:
            return low
        for k in (low, _value(low)):
            if k in self._by_value:
                return self._by_value[k]
        phone = _phone_key(_value(low))
        return self._by_value.get(f"tel:{phone}") if phone else None

    def person(self, who: str) -> Person:
        """Resolve *who*; unknown people degrade to their raw address."""
        alias = self.alias_for(who)
        if alias is None:
            raw = who.strip()
            return Person(label=raw, terms=[cache.ascii_lower(_value(raw))] if raw else [])
        idents = self.aliases[alias]
        terms = list(dict.fromkeys(
            cache.ascii_lower(_value(i).strip()) for i in idents if _value(i).strip()
        ))
        return Person(label=alias, alias=alias, idents=idents, terms=terms)


def self_addresses() -> set[str]:
    """The user's own addresses (configured source accounts), ascii-lowered."""
    own: set[str] = set()
    for cfg in sources.list_all().values():
        for key in ("email", "mailbox"):
            val = cfg.get(key)
            if isinstance(val, str) and "@" in val:
                own.add(cache.ascii_lower(val.strip()))
    return own


def _activity(people: list[Person]) -> dict[int, list[dict[str, Any]]]:
    """Per-person ``sender_activity`` rows, two SQL queries for everyone."""
    mailboxes = commands._current_mailboxes()
    senders = cache.matching_senders([t for p in people for t in p.terms])
    rows = cache.sender_activity(senders, mailboxes=mailboxes)
    out: dict[int, list[dict[str, Any]]] = {i: [] for i in range(len(people))}
    for row in rows:
        for i, p in enumerate(people):
            if any(cache.sender_matches(row["sender"], t) for t in p.terms):
                out[i].append(row)
    return out


def _summary(person: Person, rows: list[dict[str, Any]]) -> dict[str, Any]:
    newest = max((r for r in rows if r["last"]), key=lambda r: r["last"], default=None)
    return {
        "who": person.label,
        "alias": person.alias,
        "count": sum(r["count"] for r in rows),
        "unread": sum(r["unread"] for r in rows),
        "last": newest["last"] if newest else None,
        "subject": newest["subject"] if newest else "",
        "source": newest["source"] if newest else "",
    }


def attendee_context(
    addresses: Iterable[str], idmap: IdentityMap | None = None
) -> list[dict[str, Any]]:
    """One context row per attendee (own addresses and duplicates dropped).

    Rows: ``who`` (alias, else the address), ``alias``, ``count``,
    ``unread``, ``last`` (UTC ISO), ``subject`` and ``source`` of the newest
    cached message from them.
    """
    idmap = idmap or IdentityMap()
    own = self_addresses()
    people: list[Person] = []
    seen: set[str] = set()
    for addr in addresses:
        if not addr or cache.ascii_lower(addr.strip()) in own:
            continue
        person = idmap.person(addr)
        if person.label in seen:
            continue
        seen.add(person.label)
        people.append(person)
    if not people:
        return []
    activity = _activity(people)
    return [_summary(p, activity[i]) for i, p in enumerate(people)]


def event_addresses(event: dict) -> list[str]:
    """Attendee addresses of an event (detail or listing form) plus organizer."""
    addrs = [a.get("email", "") for a in event.get("attendees") or [] if isinstance(a, dict)]
    addrs += list(event.get("_attendees") or [])
    if event.get("organizer"):
        addrs.append(event["organizer"])
    return [a for a in addrs if a]


def events_context(
    events: list[dict], attendees: dict[str, list[str]]
) -> dict[str, list[dict[str, Any]]]:
    """Context rows per event id, computed in one batch for all events."""
    idmap = IdentityMap()
    addrs = {a for eid in attendees for a in attendees[eid]}
    rows = {r["who"]: r for r in attendee_context(sorted(addrs), idmap)}
    out: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        eid = ev.get("id", "")
        labels = dict.fromkeys(idmap.person(a).label for a in attendees.get(eid, []))
        out[eid] = [rows[label] for label in labels if label in rows]
    return out


def contact_dossier(who: str) -> dict[str, Any]:
    """Cross-platform dossier for one person, or ``{"error": ...}``.

    *who* is an alias (case-insensitive, CardDAV display names included),
    an identifier, an address or a phone number; a unique partial alias
    match is accepted too.  Unknown addresses get a dossier of their own.
    """
    idmap = IdentityMap()
    alias = idmap.alias_for(who)
    if alias is None and "@" not in who and not _phone_key(who):
        matches = sorted(contacts.find(who))
        if len(matches) > 1:
            return {"error": f"'{who}' matches several contacts: {', '.join(matches)}"}
        if not matches:
            return {"error": f"No contact '{who}'. Try: ts4k contacts find {who}"}
        alias = matches[0]
    person = idmap.person(alias or who)

    mailboxes = commands._current_mailboxes()
    senders = cache.matching_senders(person.terms)
    activity = cache.sender_activity(senders, mailboxes=mailboxes)
    by_source: dict[str, dict[str, Any]] = {}
    for r in activity:
        s = by_source.setdefault(r["source"], {"source": r["source"], "count": 0,
                                               "unread": 0, "last": None})
        s["count"] += r["count"]
        s["unread"] += r["unread"]
        if r["last"] and (s["last"] is None or r["last"] > s["last"]):
            s["last"] = r["last"]
    threads: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for t in cache.sender_threads(senders, mailboxes=mailboxes):
        if per_source.get(t["source"], 0) < THREADS_PER_SOURCE:
            per_source[t["source"]] = per_source.get(t["source"], 0) + 1
            threads.append(t)
    summary = _summary(person, activity)
    return {
        **summary,
        "idents": person.idents or [person.label],
        "by_source": sorted(by_source.values(), key=lambda s: s["last"] or "", reverse=True),
        "threads": threads,
    }
