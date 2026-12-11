"""CalDAV calendar adapter — generic RFC 4791, Apple/iCloud preset.

Wraps the synchronous ``caldav`` library in ``asyncio.to_thread`` (same
wrap-a-sync-client pattern as the Google adapter).  Auth is HTTP Basic
with an app-specific password loaded from
``~/.config/ts4k/caldav/<email>/credentials.json``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ts4k.adapters.base import BaseAdapter
from ts4k.auth.caldav import load_credentials
from ts4k.core.levels import AccessLevel, check_level, parse_level
from ts4k.core.normalize import utc_date

logger = logging.getLogger(__name__)

_PARTSTAT_MAP = {
    "ACCEPTED": "accepted",
    "DECLINED": "declined",
    "TENTATIVE": "tentative",
    "NEEDS-ACTION": "needsAction",
    "DELEGATED": "delegated",
}


def _strip_mailto(value: Any) -> str:
    s = str(value)
    return s[7:] if s.lower().startswith("mailto:") else s


def _attendees_of(comp: Any) -> list:
    """ATTENDEE is absent, a single vCalAddress, or a list — always yield a list."""
    raw = comp.get("ATTENDEE")
    if raw is None:
        return []
    return list(raw) if isinstance(raw, list) else [raw]


def _stamp(prop: Any) -> str:
    """UTC string for CREATED / LAST-MODIFIED; ``""`` when absent or junk."""
    dt = getattr(prop, "dt", None)
    return utc_date(dt.isoformat()) if isinstance(dt, date) else ""


@dataclass
class CaldavAdapterConfig:
    """Configuration for a CalDAV calendar source."""

    email: str            # account identity (Apple ID)
    server_url: str       # e.g. https://caldav.icloud.com
    calendar_id: str      # CalDAV calendar URL
    calendar_name: str = ""
    timezone: str = "UTC"
    config_dir: Path | None = None
    level: str = "readonly"


class CaldavAdapter(BaseAdapter):
    """Generic CalDAV calendar adapter (iCloud, Fastmail, Nextcloud, ...)."""

    def __init__(self, config: CaldavAdapterConfig, prefix: str = "cc") -> None:
        self._config = config
        self._prefix = prefix
        self._access_level = parse_level(config.level)
        self._client: Any = None
        self._principal: Any = None
        self._calendar: Any = None

    @property
    def source_prefix(self) -> str:
        return self._prefix

    # -- Connection ------------------------------------------------------------

    async def connect(self) -> None:
        import caldav
        from caldav.lib.error import AuthorizationError

        email = self._config.email
        creds = load_credentials(email, self._config.config_dir)
        if creds is None:
            raise RuntimeError(
                f"No CalDAV credentials for {email} — an app-specific password is "
                f"required (generate at https://account.apple.com, then run: "
                f"ts4k src add <prefix> apple email={email})"
            )

        def _connect() -> tuple[Any, Any]:
            client = caldav.DAVClient(
                url=creds.get("server_url") or self._config.server_url,
                username=creds["username"],
                password=creds["app_password"],
            )
            return client, client.principal()

        try:
            self._client, self._principal = await asyncio.to_thread(_connect)
        except AuthorizationError as e:
            raise RuntimeError(
                f"CalDAV auth failed for {email} — the app-specific password may be "
                f"revoked (they expire when the Apple ID password changes). Generate "
                f"a new one at https://account.apple.com, delete "
                f"~/.config/ts4k/caldav/{email}/credentials.json, and re-run "
                f"ts4k src add."
            ) from e

    async def disconnect(self) -> None:
        if self._client is not None:
            await asyncio.to_thread(self._client.close)
        self._client = None
        self._principal = None
        self._calendar = None

    async def __aenter__(self) -> CaldavAdapter:
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.disconnect()

    async def _get_calendar(self) -> Any:
        """Resolve and cache the configured calendar by URL."""
        if self._calendar is None:
            wanted = self._config.calendar_id.rstrip("/")

            def _find() -> Any:
                for c in self._principal.calendars():
                    if str(c.url).rstrip("/") == wanted:
                        return c
                raise RuntimeError(
                    f"Calendar {self._config.calendar_id!r} not found for "
                    f"{self._config.email}"
                )

            self._calendar = await asyncio.to_thread(_find)
        return self._calendar

    # -- Calendar methods ------------------------------------------------------

    async def list_events(
        self,
        time_min: str,
        time_max: str,
        count: int = 250,
    ) -> list[dict]:
        """Fetch events in a time range, expanded to instances, sorted by start."""
        cal = await self._get_calendar()
        start = datetime.fromisoformat(time_min)
        end = datetime.fromisoformat(time_max)
        results = await asyncio.to_thread(
            lambda: cal.search(start=start, end=end, event=True, expand=True)
        )
        events = []
        for r in results:
            try:
                events.append(self._parse(r))
            except ValueError as exc:
                logger.warning("[%s] skipping event: %s", self._prefix, exc)
        events.sort(key=lambda e: e.get("start", ""))
        return events[:count]

    def _normalize_component(self, comp: Any) -> dict:
        """Convert an icalendar VEVENT to the ts4k normalized event dict.

        Same keys as GcalAdapter._normalize_event so format.py needs no changes.
        """
        uid = str(comp.get("UID", ""))
        tzinfo = self._tzinfo()

        dtstart = comp.get("DTSTART")
        start_dt = dtstart.dt if dtstart is not None else None
        all_day = isinstance(start_dt, date) and not isinstance(start_dt, datetime)

        dtend = comp.get("DTEND")
        if dtend is not None:
            end_dt = dtend.dt
        elif comp.get("DURATION") is not None and start_dt is not None:
            end_dt = start_dt + comp.get("DURATION").dt
        else:
            end_dt = start_dt

        # Floating (zone-less) times mean "the source's configured zone"; from
        # there everything is stored in UTC and rendered by the format layer.
        # ``date`` values are all-day and stay dates.
        if isinstance(start_dt, datetime) and start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=tzinfo)
        if isinstance(end_dt, datetime) and end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=tzinfo)
        if isinstance(start_dt, datetime):
            start_dt = start_dt.astimezone(timezone.utc)
        if isinstance(end_dt, datetime):
            end_dt = end_dt.astimezone(timezone.utc)

        start = start_dt.isoformat() if start_dt is not None else ""
        end = end_dt.isoformat() if end_dt is not None else start
        if all_day:
            duration_minutes = None
        elif start_dt is not None and end_dt is not None:
            duration_minutes = max(0, int((end_dt - start_dt).total_seconds() / 60))
        else:
            duration_minutes = None

        attendees = _attendees_of(comp)

        your_status = None
        my_email = self._config.email.lower()
        for a in attendees:
            if _strip_mailto(a).lower() == my_email:
                partstat = str(a.params.get("PARTSTAT", "NEEDS-ACTION")).upper()
                your_status = _PARTSTAT_MAP.get(partstat, partstat.lower())
                break

        organizer_prop = comp.get("ORGANIZER")
        organizer = _strip_mailto(organizer_prop) if organizer_prop is not None else ""

        recurrence_id = comp.get("RECURRENCE-ID")
        if recurrence_id is not None:
            rid = recurrence_id.dt
            if isinstance(rid, datetime) and rid.tzinfo is None:
                rid = rid.replace(tzinfo=tzinfo)
            if isinstance(rid, datetime):
                rid = rid.astimezone(timezone.utc)
            event_id = f"{uid}::{rid.isoformat()}"
            recurring_event_id = f"{self._prefix}:{uid}"
        else:
            event_id = uid
            recurring_event_id = None

        summary = comp.get("SUMMARY")
        status_prop = comp.get("STATUS")
        location_prop = comp.get("LOCATION")

        return {
            "id": f"{self._prefix}:{event_id}",
            "source": self._prefix,
            "title": str(summary) if summary else "(No title)",
            "start": start,
            "end": end,
            "all_day": all_day,
            "duration_minutes": duration_minutes,
            "location": str(location_prop) if location_prop else "",
            "organizer": organizer,
            "attendees_summary": f"{len(attendees)} people" if attendees else "",
            # Addresses for zero-API context; stripped before any output.
            "_attendees": [
                _strip_mailto(a) for a in attendees
                if str(a.params.get("CUTYPE", "")).upper() not in ("ROOM", "RESOURCE")
            ],
            "status": str(status_prop).lower() if status_prop else "confirmed",
            "your_status": your_status,
            "recurring_event_id": recurring_event_id,
        }

    def _parse(self, resource: Any) -> dict:
        """Normalize one server object, raising ``ValueError`` if unusable."""
        try:
            comp = resource.icalendar_component
            if not str(comp.get("UID", "")):
                raise ValueError("event has no UID")
            return self._normalize_component(comp)
        except (AttributeError, TypeError, KeyError, OverflowError) as exc:
            raise ValueError(f"malformed event: {exc}") from exc

    def _tzinfo(self) -> ZoneInfo | timezone:
        try:
            return ZoneInfo(self._config.timezone)
        except Exception:
            return timezone.utc

    async def _fetch_by_uid(self, uid: str) -> Any:
        """Fetch an event by UID.

        iCloud rejects UID-filter REPORT queries with 412 Precondition
        Failed, but stores events at ``<calendar>/<uid>.ics`` — so try the
        conventional object URL first (verifying the UID matches) and fall
        back to the standard REPORT for servers where the resource name
        differs from the UID.
        """
        from urllib.parse import quote

        cal = await self._get_calendar()
        url = f"{str(cal.url).rstrip('/')}/{quote(uid, safe='')}.ics"
        try:
            obj = await asyncio.to_thread(lambda: cal.event_by_url(url))
            if str(obj.icalendar_component.get("UID", "")) == uid:
                return obj
        except Exception:
            pass
        return await asyncio.to_thread(lambda: cal.event_by_uid(uid))

    async def read_event(self, event_id: str) -> dict:
        """Fetch full detail for a single event by UID.

        Instance IDs (``uid::<recurrence-id>``) resolve to the series master.
        """
        raw = self._strip_prefix(event_id)
        uid = raw.split("::")[0]
        obj = await self._fetch_by_uid(uid)
        base = self._parse(obj)
        comp = obj.icalendar_component

        attendees_full = []
        for a in _attendees_of(comp):
            email = _strip_mailto(a)
            params = getattr(a, "params", {})
            partstat = str(params.get("PARTSTAT", "NEEDS-ACTION")).upper()
            attendees_full.append({
                "name": str(params.get("CN", email)),
                "email": email,
                "status": _PARTSTAT_MAP.get(partstat, partstat.lower()),
            })
        base["attendees"] = attendees_full

        desc = comp.get("DESCRIPTION")
        base["description"] = str(desc) if desc else ""
        url = comp.get("URL")
        base["meeting_link"] = str(url) if url else ""

        from ts4k.adapters.gcal import rrule_to_human

        rrule_prop = comp.get("RRULE")
        rrule = rrule_prop.to_ical().decode() if rrule_prop is not None else ""
        base["recurrence"] = rrule
        base["recurrence_summary"] = rrule_to_human(rrule) if rrule else ""

        base["created"] = _stamp(comp.get("CREATED"))
        base["updated"] = _stamp(comp.get("LAST-MODIFIED"))
        return base

    async def list_calendars(self) -> list[dict]:
        """List event-capable calendars on the principal.

        Apple exposes legacy VTODO-only collections (Reminders) alongside real
        calendars; they can't hold events, so they're filtered out of the
        picker.  Servers that won't answer the propfind fail open.
        """

        def _holds_events(c: Any) -> bool:
            try:
                return "VEVENT" in c.get_supported_components()
            except Exception:
                return True

        def _list() -> list[dict]:
            out = []
            for c in self._principal.calendars():
                if not _holds_events(c):
                    continue
                out.append({
                    "id": str(c.url),
                    "summary": c.name or str(c.url),
                    "access_role": "owner",
                    "timezone": self._config.timezone,
                    "primary": False,
                })
            return out

        return await asyncio.to_thread(_list)

    # -- Messaging stubs (calendar sources have no messages) -------------------

    async def whatsnew(self, since: str | None = None,
                       sender: str | None = None,
                       domain: str | None = None,
                       count: int = 200) -> list[dict]:
        return []

    async def list_messages(self, query: str | None = None,
                            count: int = 20,
                            page_token: str | None = None,
                            sender: str | None = None,
                            domain: str | None = None) -> list[dict]:
        return []

    async def read_message(self, msg_id: str, prefer_html: bool = False) -> dict:
        raise NotImplementedError("CaldavAdapter does not support read_message")

    async def read_thread(self, thread_id: str) -> dict:
        raise NotImplementedError("CaldavAdapter does not support read_thread")

    # -- Level checks ----------------------------------------------------------

    def _check_modify(self, operation: str) -> None:
        check_level(self._access_level, AccessLevel.MODIFY, operation, provider="caldav")

    def _check_draft(self, operation: str) -> None:
        check_level(self._access_level, AccessLevel.DRAFT, operation, provider="caldav")

    def _check_send(self, operation: str) -> None:
        check_level(self._access_level, AccessLevel.SEND, operation, provider="caldav")

    # -- Write methods ---------------------------------------------------------

    async def create_event(
        self,
        title: str,
        start: str,
        end: str,
        description: str | None = None,
        location: str | None = None,
        attendees: list[str] | None = None,
    ) -> dict:
        """Create a calendar event with level-gated attendee support."""
        if attendees:
            self._check_send("create_event")
        else:
            self._check_draft("create_event")

        import uuid

        from icalendar import Calendar as IcsCalendar
        from icalendar import Event as IcsEvent
        from icalendar import vCalAddress

        vevent = IcsEvent()
        vevent.add("UID", str(uuid.uuid4()))
        vevent.add("SUMMARY", title)
        vevent.add("DTSTAMP", datetime.now(timezone.utc))

        tzinfo = self._tzinfo()
        if "T" not in start:
            # All-day: user provides inclusive end, iCal DTEND is exclusive
            end_date = date.fromisoformat(end) + timedelta(days=1)
            vevent.add("DTSTART", date.fromisoformat(start))
            vevent.add("DTEND", end_date)
        else:
            start_dt = datetime.fromisoformat(start)
            end_dt = datetime.fromisoformat(end)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=tzinfo)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=tzinfo)
            vevent.add("DTSTART", start_dt)
            vevent.add("DTEND", end_dt)

        if description:
            vevent.add("DESCRIPTION", description)
        if location:
            vevent.add("LOCATION", location)
        if attendees:
            # RFC 6638 scheduling requires ORGANIZER on invite-bearing events;
            # without it iCloud stores attendees inertly and never sends invites.
            org = vCalAddress(f"mailto:{self._config.email}")
            org.params["CN"] = self._config.email
            vevent.add("ORGANIZER", org, encode=0)

            self_att = vCalAddress(f"mailto:{self._config.email}")
            self_att.params["PARTSTAT"] = "ACCEPTED"
            self_att.params["ROLE"] = "CHAIR"
            vevent.add("ATTENDEE", self_att, encode=0)

        for email in attendees or []:
            att = vCalAddress(f"mailto:{email}")
            att.params["PARTSTAT"] = "NEEDS-ACTION"
            att.params["ROLE"] = "REQ-PARTICIPANT"
            vevent.add("ATTENDEE", att, encode=0)

        ics = IcsCalendar()
        ics.add("VERSION", "2.0")
        ics.add("PRODID", "-//ts4k//caldav//EN")
        ics.add_component(vevent)

        cal = await self._get_calendar()
        saved = await asyncio.to_thread(
            lambda: cal.save_event(ics.to_ical().decode())
        )
        return self._normalize_component(saved.icalendar_component)

    async def update_event(self, event_id: str, **fields: Any) -> dict:
        """Update an existing event. Requires MODIFY level."""
        self._check_modify("update_event")
        raw = self._strip_prefix(event_id)
        uid = raw.split("::")[0]
        obj = await self._fetch_by_uid(uid)
        comp = obj.icalendar_component
        tzinfo = self._tzinfo()

        def _set(key: str, value: Any) -> None:
            comp.pop(key, None)
            comp.add(key, value)

        if "title" in fields:
            _set("SUMMARY", fields["title"])
        if "description" in fields:
            _set("DESCRIPTION", fields["description"])
        if "location" in fields:
            _set("LOCATION", fields["location"])
        if "start" in fields:
            s = fields["start"]
            if "T" not in s:
                _set("DTSTART", date.fromisoformat(s))
            else:
                dt = datetime.fromisoformat(s)
                _set("DTSTART", dt.replace(tzinfo=tzinfo) if dt.tzinfo is None else dt)
        if "end" in fields:
            e = fields["end"]
            if "T" not in e:
                # All-day: user provides inclusive end, iCal DTEND is exclusive
                _set("DTEND", date.fromisoformat(e) + timedelta(days=1))
            else:
                dt = datetime.fromisoformat(e)
                _set("DTEND", dt.replace(tzinfo=tzinfo) if dt.tzinfo is None else dt)

        await asyncio.to_thread(obj.save)
        return self._normalize_component(comp)

    async def rsvp(self, event_id: str, status: str) -> dict:
        """RSVP to an event. Requires MODIFY level.

        Prefers the caldav library's scheduling helpers (accept_invite etc.)
        when present; falls back to editing PARTSTAT directly.  iCloud often
        rejects scheduling writes on externally-organized invites — surfaced
        as a clean RuntimeError, never a stack trace.
        """
        self._check_modify("rsvp")

        helper_names = {
            "accepted": "accept_invite",
            "declined": "decline_invite",
            "tentative": "tentatively_accept_invite",
        }
        partstat_values = {
            "accepted": "ACCEPTED",
            "declined": "DECLINED",
            "tentative": "TENTATIVE",
        }
        if status not in partstat_values:
            raise ValueError(
                f"Invalid RSVP status {status!r} — use accepted, declined, or tentative"
            )

        raw = self._strip_prefix(event_id)
        uid = raw.split("::")[0]
        obj = await self._fetch_by_uid(uid)
        comp = obj.icalendar_component

        my_email = self._config.email.lower()
        me = next(
            (a for a in _attendees_of(comp) if _strip_mailto(a).lower() == my_email), None
        )
        if me is None:
            raise ValueError(
                f"{self._config.email} is not an attendee on this event — "
                f"cannot RSVP"
            )

        helper = getattr(obj, helper_names[status], None)
        if callable(helper):
            try:
                await asyncio.to_thread(helper)
                return self._normalize_component(comp)
            except Exception as e:
                logger.info("caldav invite helper failed (%s); falling back to PARTSTAT edit", e)

        me.params["PARTSTAT"] = partstat_values[status]
        try:
            await asyncio.to_thread(obj.save)
        except Exception as e:
            raise RuntimeError(
                f"RSVP not accepted by the server ({e}) — iCloud often blocks "
                f"programmatic replies to external invites; respond in the "
                f"Calendar app instead"
            ) from e
        return self._normalize_component(comp)

    # -- Helpers ---------------------------------------------------------------

    def _strip_prefix(self, prefixed_id: str) -> str:
        if prefixed_id.startswith(f"{self._prefix}:"):
            return prefixed_id[len(self._prefix) + 1:]
        return prefixed_id
