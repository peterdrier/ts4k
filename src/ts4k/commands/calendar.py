"""Calendar commands."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ts4k.adapters.caldav_cal import CaldavAdapter, CaldavAdapterConfig
from ts4k.adapters.gcal import GcalAdapter, GcalAdapterConfig
from ts4k.adapters.o365cal import O365CalAdapter, O365CalAdapterConfig
from ts4k.commands.registry import (
    _CAL_PROVIDERS,
    CommandResult,
    _make_adapter,
    _resolve_prefixes,
)
from ts4k.core.format import (
    format_event_detail,
    format_events,
)
from ts4k.core.tz import display_tzinfo, parse_utc
from ts4k.state.refs import RefTable

if TYPE_CHECKING:
    from datetime import tzinfo


logger = logging.getLogger("ts4k")


# ---------------------------------------------------------------------------
# Calendar commands
# ---------------------------------------------------------------------------


async def _cal_fetch_events(
    source: str | None,
    time_min: str,
    time_max: str,
    count: int = 250,
    tz: "tzinfo | None" = None,
    attendees: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Fetch events from all calendar sources (or a specific one), merge by start time.

    Adapters' private ``_attendees`` address lists are always removed from
    the events; pass an *attendees* dict to collect them by event id.
    """
    from ts4k.state import sources as src_mod

    all_sources = src_mod.list_all()
    # Route through _resolve_prefixes so provider aliases (apple, icloud, ...)
    # work on cal commands the same way they do on message commands.
    wanted = set(_resolve_prefixes(source)) if source else None
    prefixes = []
    for pfx, cfg in all_sources.items():
        if cfg.get("provider") not in _CAL_PROVIDERS:
            continue
        if wanted is not None and pfx not in wanted:
            continue
        prefixes.append((pfx, cfg))

    if not prefixes:
        return []

    async def _fetch(pfx: str, adapter: Any) -> tuple[list[dict], str | None]:
        # A failing source is logged and reported, never fatal to the others.
        try:
            async with adapter:
                events = await adapter.list_events(
                    time_min=time_min, time_max=time_max,
                    count=count + _CAL_ALL_DAY_MARGIN,
                )
            return events, None
        except Exception as exc:
            logger.warning("[%s] calendar adapter failed: %s", pfx, exc)
            return [], f"[{pfx}] {exc}"

    adapters = []
    for pfx, cfg in prefixes:
        adapter = _make_adapter(pfx, cfg)
        if adapter is not None:
            adapters.append((pfx, adapter))
    attempted = len(adapters)

    # Sources are fetched concurrently; gather keeps source order, so the
    # merged list (and the error text) is deterministic.
    all_events: list[dict] = []
    errors: list[str] = []
    for events, error in await asyncio.gather(
        *(_fetch(pfx, adapter) for pfx, adapter in adapters)
    ):
        all_events.extend(events)
        if error:
            errors.append(error)

    if source and attempted and len(errors) == attempted:
        raise RuntimeError("; ".join(errors))

    zone = tz or display_tzinfo()
    all_events = _cal_trim_all_day(all_events, time_min, time_max, zone)

    # Sort by the day the reader sees, all-day events first within that day,
    # then timed events by their UTC instant.  A plain string sort would put
    # a 00:30+01:00 event (stored as the previous UTC day) ahead of the
    # all-day entry it should follow.
    all_events.sort(key=lambda e: _cal_sort_key(e, zone))
    for event in all_events:
        addrs = event.pop("_attendees", None) or []
        if attendees is not None:
            attendees[event.get("id", "")] = addrs
    return all_events[:count]


def _safe_context(compute: Any) -> Any:
    """Run a cache-only enrichment; a broken cache never fails the calendar view."""
    from ts4k import enrich

    try:
        return compute(enrich)
    except Exception as exc:
        logger.warning("attendee context unavailable: %s", exc)
        return None


def _cal_listing(
    events: list[dict], attendees: dict[str, list[str]] | None, fmt: str,
    ref_table: RefTable | None, tz: "tzinfo",
) -> CommandResult:
    """Format a day/week listing, with attendee context when collected."""
    ctx = None
    if attendees is not None:
        ctx = _safe_context(lambda enrich: enrich.events_context(events, attendees))
    output = format_events(
        events, fmt=fmt, ref_table=ref_table, collapse_recurring=False, tz=tz,
        context=ctx,
    )
    return CommandResult(output=output, messages_processed=len(events))


# Adapters enforce `count` themselves, but _cal_trim_all_day can drop a
# boundary all-day event afterwards — so `cal next -n 5` could return four.
# Ask each source for a small margin; only events straddling the window's
# edges are ever discarded, so a couple of spares is enough.
_CAL_ALL_DAY_MARGIN = 2


def _cal_display_date(value: str, zone: "tzinfo") -> str:
    """The date a stored start/end lands on for the reader.

    Bare dates are all-day events and are already display dates — they are
    deliberately never shifted.  Instants are converted into *zone*.
    """
    if "T" not in value:
        return value
    dt = parse_utc(value)
    return dt.astimezone(zone).date().isoformat() if dt else value[:10]


def _cal_sort_key(event: dict, zone: "tzinfo") -> tuple[str, int, str]:
    start = event.get("start", "")
    return (_cal_display_date(start, zone), 0 if "T" not in start else 1, start)


def _cal_trim_all_day(
    events: list[dict], time_min: str, time_max: str, zone: "tzinfo",
) -> list[dict]:
    """Drop all-day events that fall outside the requested display dates.

    Calendar APIs select by overlap in absolute time, so a query bounded by
    display-zone midnights can return an adjacent day's all-day event when
    the calendar's own zone differs (a Tokyo March 11 all-day event begins
    during March 10 in New York).  All-day dates are never shifted, so the
    only correct filter is against the requested dates themselves.
    """
    lo = parse_utc(time_min)
    hi = parse_utc(time_max)
    if lo is None or hi is None:
        return events

    lo_date = lo.astimezone(zone).date()
    # Callers bound differently — midnight of the next day (cal today/week)
    # or 23:59:59 of the last day (cal range).  Stepping back an instant
    # yields the last date actually requested under either convention.
    last_date = (hi - timedelta(microseconds=1)).astimezone(zone).date()

    kept = []
    for event in events:
        start = event.get("start", "")
        if "T" in start or not start:
            kept.append(event)
            continue
        try:
            ev_start = date.fromisoformat(start)
            ev_end = date.fromisoformat(event.get("end") or start)
        except ValueError:
            kept.append(event)  # unparseable: degrade to today's behaviour
            continue
        # All-day ends are exclusive; a same-day end means a one-day event.
        ev_end = max(ev_end, ev_start + timedelta(days=1))
        if ev_start <= last_date and ev_end > lo_date:
            kept.append(event)
    return kept


def _cal_time_bounds(
    day_offset: int = 0, days: int = 1, tz: "tzinfo | None" = None,
) -> tuple[str, str]:
    """Compute time_min and time_max (UTC ISO) for calendar queries.

    Day boundaries are the reader's midnights — computed in the display
    timezone, then expressed in UTC like every other timestamp ts4k moves.
    """
    zone = tz or display_tzinfo()
    now = datetime.now(zone)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day_offset)
    end = start + timedelta(days=days)
    return (
        start.astimezone(timezone.utc).isoformat(),
        end.astimezone(timezone.utc).isoformat(),
    )


async def cal_today(
    source: str | None, fmt: str, ref_table: RefTable | None = None, context: bool = False,
) -> CommandResult:
    """Today's calendar events."""
    tz = display_tzinfo()
    time_min, time_max = _cal_time_bounds(day_offset=0, days=1, tz=tz)
    attendees: dict[str, list[str]] | None = {} if context else None
    events = await _cal_fetch_events(source, time_min, time_max, tz=tz, attendees=attendees)
    return _cal_listing(events, attendees, fmt, ref_table, tz)


async def cal_tomorrow(
    source: str | None, fmt: str, ref_table: RefTable | None = None, context: bool = False,
) -> CommandResult:
    """Tomorrow's calendar events."""
    tz = display_tzinfo()
    time_min, time_max = _cal_time_bounds(day_offset=1, days=1, tz=tz)
    attendees: dict[str, list[str]] | None = {} if context else None
    events = await _cal_fetch_events(source, time_min, time_max, tz=tz, attendees=attendees)
    return _cal_listing(events, attendees, fmt, ref_table, tz)


async def cal_week(
    source: str | None, fmt: str, ref_table: RefTable | None = None, context: bool = False,
) -> CommandResult:
    """This week's calendar events (Mon-Sun)."""
    tz = display_tzinfo()
    # Compute actual Monday-Sunday range for current week
    now = datetime.now(tz)
    time_min, time_max = _cal_time_bounds(day_offset=-now.weekday(), days=7, tz=tz)
    attendees: dict[str, list[str]] | None = {} if context else None
    events = await _cal_fetch_events(source, time_min, time_max, tz=tz, attendees=attendees)
    return _cal_listing(events, attendees, fmt, ref_table, tz)


async def cal_next(source: str | None, count: int, fmt: str, ref_table: RefTable | None = None) -> CommandResult:
    """Next N events from now, any timeframe."""
    tz = display_tzinfo()
    # Look ahead 365 days max, collapse recurring
    time_min, _ = _cal_time_bounds(day_offset=0, days=1, tz=tz)
    _, time_max = _cal_time_bounds(day_offset=0, days=365, tz=tz)
    events = await _cal_fetch_events(source, time_min, time_max, count=count, tz=tz)
    output = format_events(events, fmt=fmt, ref_table=ref_table, collapse_recurring=True, tz=tz)
    return CommandResult(output=output, messages_processed=len(events))


async def cal_range(
    source: str | None, from_date: str, to_date: str, fmt: str,
    ref_table: RefTable | None = None,
) -> CommandResult:
    """Events in an arbitrary date range."""
    tz = display_tzinfo()
    start = datetime.strptime(from_date, "%Y-%m-%d").replace(tzinfo=tz)
    end = datetime.strptime(to_date, "%Y-%m-%d").replace(
        hour=23, minute=59, second=59, tzinfo=tz,
    )
    collapse = (end - start).days > 7
    events = await _cal_fetch_events(
        source,
        start.astimezone(timezone.utc).isoformat(),
        end.astimezone(timezone.utc).isoformat(),
        tz=tz,
    )
    output = format_events(events, fmt=fmt, ref_table=ref_table, collapse_recurring=collapse, tz=tz)
    return CommandResult(output=output, messages_processed=len(events))


async def cal_event(
    ref_or_id: str, source: str | None, fmt: str,
    ref_table: RefTable | None = None, context: bool = True,
) -> str:
    """Full detail for a single event.

    Enriched by default with per-attendee context from the local cache and
    contact map — no API call beyond reading the event itself.
    """
    from ts4k.state import sources as src_mod

    # Resolve ref to event ID
    event_id = ref_or_id
    if ref_table is not None and (ref_or_id.isdigit() or ref_or_id.startswith("#")):
        resolved = ref_table.resolve(ref_or_id)
        if resolved is not None:
            event_id = resolved

    # Find the right adapter from the prefix
    prefix = event_id.split(":")[0] if ":" in event_id else source
    all_sources = src_mod.list_all()
    cfg = all_sources.get(prefix)
    if not cfg or cfg.get("provider") not in _CAL_PROVIDERS:
        return f"Error: no calendar source with prefix '{prefix}'"

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return f"Error: could not create adapter for '{prefix}'"

    async with adapter:
        event = await adapter.read_event(event_id)

    ctx = None
    if context:
        ctx = _safe_context(
            lambda enrich: enrich.attendee_context(enrich.event_addresses(event))
        )
    event.pop("_attendees", None)
    ref_num = int(ref_or_id) if ref_or_id.isdigit() else 0
    return format_event_detail(event, ref=ref_num, fmt=fmt, tz=display_tzinfo(), context=ctx)


async def cal_list_calendars(email: str, config_dir: Path | None = None) -> list[dict]:
    """List available calendars for a Google account (non-interactive, for setup wizard)."""
    config = GcalAdapterConfig(
        email=email, calendar_id="primary", calendar_name="",
        timezone="UTC", config_dir=config_dir, level="readonly",
    )
    adapter = GcalAdapter(config, prefix="_setup")
    async with adapter:
        return await adapter.list_calendars()


async def cal_list_o365_calendars(
    email: str, client_id: str, tenant_id: str, config_dir: Path | None = None,
) -> list[dict]:
    """List available calendars for an O365 account (non-interactive, for setup wizard)."""
    config = O365CalAdapterConfig(
        email=email, client_id=client_id, tenant_id=tenant_id,
        calendar_id="default", calendar_name="",
        timezone="UTC", config_dir=config_dir, level="readonly",
    )
    adapter = O365CalAdapter(config, prefix="_setup")
    async with adapter:
        return await adapter.list_calendars()


async def cal_list_caldav_calendars(
    email: str, config_dir: Path | None = None,
) -> list[dict]:
    """List available calendars for a CalDAV account (non-interactive, for setup)."""
    from ts4k.auth.caldav import ICLOUD_CALDAV_URL

    config = CaldavAdapterConfig(
        email=email, server_url=ICLOUD_CALDAV_URL, calendar_id="",
        calendar_name="", timezone="UTC", config_dir=config_dir,
        level="readonly",
    )
    adapter = CaldavAdapter(config, prefix="_setup")
    async with adapter:
        return await adapter.list_calendars()


async def cal_create(
    source: str, title: str, start: str, end: str,
    description: str | None, location: str | None,
    attendees: list[str] | None,
    ref_table: RefTable | None = None,
) -> str:
    """Create a calendar event."""
    from ts4k.state import sources as src_mod

    cfg = src_mod.list_all().get(source)
    if not cfg or cfg.get("provider") not in _CAL_PROVIDERS:
        return f"Error: '{source}' is not a calendar source"

    adapter = _make_adapter(source, cfg)
    if adapter is None:
        return f"Error: could not create adapter for '{source}'"

    async with adapter:
        event = await adapter.create_event(
            title=title, start=start, end=end,
            description=description, location=location, attendees=attendees,
        )

    return f"Created: {event['title']} ({event['id']})"


async def cal_update(ref_or_id: str, source: str | None, ref_table: RefTable | None = None, **fields) -> str:
    """Update a calendar event."""
    from ts4k.state import sources as src_mod

    event_id = ref_or_id
    if ref_table is not None and (ref_or_id.isdigit() or ref_or_id.startswith("#")):
        resolved = ref_table.resolve(ref_or_id)
        if resolved is not None:
            event_id = resolved

    prefix = event_id.split(":")[0] if ":" in event_id else source
    cfg = src_mod.list_all().get(prefix)
    if not cfg or cfg.get("provider") not in _CAL_PROVIDERS:
        return f"Error: no calendar source with prefix '{prefix}'"

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return f"Error: could not create adapter for '{prefix}'"

    async with adapter:
        event = await adapter.update_event(event_id, **fields)

    return f"Updated: {event['title']} ({event['id']})"


async def cal_rsvp(ref_or_id: str, source: str | None, status: str, ref_table: RefTable | None = None) -> str:
    """RSVP to a calendar event."""
    from ts4k.state import sources as src_mod

    event_id = ref_or_id
    if ref_table is not None and (ref_or_id.isdigit() or ref_or_id.startswith("#")):
        resolved = ref_table.resolve(ref_or_id)
        if resolved is not None:
            event_id = resolved

    prefix = event_id.split(":")[0] if ":" in event_id else source
    cfg = src_mod.list_all().get(prefix)
    if not cfg or cfg.get("provider") not in _CAL_PROVIDERS:
        return f"Error: no calendar source with prefix '{prefix}'"

    adapter = _make_adapter(prefix, cfg)
    if adapter is None:
        return f"Error: could not create adapter for '{prefix}'"

    try:
        async with adapter:
            event = await adapter.rsvp(event_id, status=status)
    except (ValueError, RuntimeError) as e:
        return f"Error: {e}"

    return f"RSVP {status}: {event['title']} ({event['id']})"
