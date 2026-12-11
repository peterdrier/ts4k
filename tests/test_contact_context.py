"""Zero-API attendee / contact context (cache + contacts.json only)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ts4k import cli, commands, enrich, server
from ts4k.adapters.gcal import GcalAdapter, GcalAdapterConfig
from ts4k.adapters.gmail import GmailAdapter
from ts4k.adapters.o365 import O365Adapter
from ts4k.adapters.o365cal import O365CalAdapter, O365CalAdapterConfig
from ts4k.core.format import format_event_detail
from ts4k.state import cache

SOURCES = {
    "g": {"provider": "gmail", "email": "me@gmail.com"},
    "o": {"provider": "o365", "mailbox": "me@corp.com"},
    "gc": {"provider": "gcal", "email": "me@gmail.com"},
}
CONTACTS = {
    "sarah": ["g:sarah@acme.com", "o:Sarah.Lee@corp.com", "w:15551234567@s.whatsapp.net"],
    # As `contacts sync` imports a CardDAV display name.
    "sarah connor": ["g:sconnor@sky.net", "o:sconnor@sky.net"],
    "bob": ["g:bob@x.com"],
}


@pytest.fixture
def cfg(ts4k_config, monkeypatch):
    monkeypatch.setenv("TS4K_TIMEZONE", "UTC")
    (ts4k_config / "sources.json").write_text(json.dumps(SOURCES))
    (ts4k_config / "contacts.json").write_text(json.dumps(CONTACTS))
    yield ts4k_config
    cache.close()


def _store(mid, sender, date, subject="Hi", unread=False, src="g", thread=None, mailbox=None):
    provider = "gmail" if src == "g" else "o365"
    cache.store_message(mid, {
        "id": mid, "source": src, "from": sender, "subject": subject, "date": date,
        "unread": unread, "thread_id": thread or f"{src}:t-{mid}",
    }, provider=provider, mailbox=mailbox or commands._current_mailboxes()[src])


@pytest.fixture
def seeded(cfg):
    _store("g:1", "Sarah <sarah@acme.com>", "2026-03-01T10:00:00Z", "Lunch", unread=True)
    _store("g:2", "sarah@acme.com", "2026-03-05T10:00:00Z", "Q1 budget review",
           unread=True, thread="g:tq1")
    _store("o:3", "Sarah Lee <sarah.lee@CORP.com>", "2026-03-03T10:00:00Z", "Contract",
           unread=False, src="o")
    _store("g:4", "Jim <jimbob@x.com>", "2026-03-09T10:00:00Z", "Not bob")
    _store("g:5", "Sky <SConnor@Sky.net>", "2026-02-01T10:00:00Z", "Judgment day", unread=True)
    return cfg


def _no_network(monkeypatch, allow: dict | None = None):
    """Fail on any adapter other than *allow*, any connect, any HTTP send."""
    allow = allow or {}

    def make(prefix, cfg):
        if prefix in allow:
            return allow[prefix]
        raise AssertionError(f"adapter constructed for {prefix}")

    async def boom(*a, **k):
        raise AssertionError("network call")

    monkeypatch.setattr(commands, "_make_adapter", make)
    monkeypatch.setattr(GmailAdapter, "connect", boom)
    monkeypatch.setattr(O365Adapter, "connect", boom)
    monkeypatch.setattr(httpx.AsyncClient, "send", boom)


class TestAttendeeContext:
    def test_resolves_email_case_insensitively_across_sources(self, seeded):
        [row] = enrich.attendee_context(["SARAH@ACME.COM"])
        assert row["who"] == "sarah" and row["alias"] == "sarah"
        assert row["count"] == 3  # two Gmail + one O365 identity
        assert row["unread"] == 2
        assert (row["last"], row["subject"], row["source"]) == (
            "2026-03-05T10:00:00Z", "Q1 budget review", "g")

    def test_unknown_attendee_degrades_to_raw_address(self, seeded):
        [row] = enrich.attendee_context(["stranger@nowhere.org"])
        assert row["who"] == "stranger@nowhere.org" and row["alias"] is None
        assert (row["count"], row["unread"], row["last"]) == (0, 0, None)

    def test_address_is_matched_whole_not_as_substring(self, seeded):
        [row] = enrich.attendee_context(["bob@x.com"])
        assert row["who"] == "bob" and row["count"] == 0

    def test_own_addresses_and_duplicates_dropped(self, seeded):
        rows = enrich.attendee_context(
            ["me@gmail.com", "ME@corp.com", "sarah@acme.com", "Sarah.Lee@corp.com"]
        )
        assert [r["who"] for r in rows] == ["sarah"]

    def test_carddav_alias_resolves(self, seeded):
        [row] = enrich.attendee_context(["sconnor@sky.net"])
        assert row["who"] == "sarah connor" and row["unread"] == 1

    def test_phone_resolves_via_whatsapp_identity(self, cfg):
        assert enrich.IdentityMap().alias_for("+1 (555) 123-4567") == "sarah"

    def test_entries_from_another_mailbox_are_ignored(self, cfg):
        _store("g:9", "sarah@acme.com", "2026-03-01T00:00:00Z", mailbox="gmail:old@gmail.com")
        [row] = enrich.attendee_context(["sarah@acme.com"])
        assert row["count"] == 0

    def test_empty_cache_and_no_contacts(self, ts4k_config):
        [row] = enrich.attendee_context(["a@b.c"])
        assert row["count"] == 0
        cache.close()


class TestDossier:
    def test_dossier_counts_threads_and_ids(self, seeded):
        d = enrich.contact_dossier("Sarah")
        assert d["idents"] == CONTACTS["sarah"]
        assert d["count"] == 3 and d["unread"] == 2
        assert [(s["source"], s["count"], s["unread"]) for s in d["by_source"]] == [
            ("g", 2, 2), ("o", 1, 0)]
        assert [t["thread_id"] for t in d["threads"]] == ["g:tq1", "o:t-o:3", "g:t-g:1"]

    def test_threads_capped_per_source(self, cfg):
        for i in range(6):
            _store(f"g:{i}", "bob@x.com", f"2026-03-0{i + 1}T00:00:00Z", f"s{i}")
        d = enrich.contact_dossier("bob")
        assert [t["subject"] for t in d["threads"]] == ["s5", "s4", "s3"]

    def test_pipe_format(self, seeded):
        out = commands.contact_context("sarah connor")
        lines = out.splitlines()
        assert lines[0] == "sarah connor|1 msgs|1 unread|last 2026-02-01"
        assert lines[1] == "ids: g:sconnor@sky.net|o:sconnor@sky.net"
        assert "g|1|1|2026-02-01" in lines
        assert lines[-1] == "g|2026-02-01|1|Judgment day|g:t-g:5"

    def test_json_format(self, seeded):
        d = json.loads(commands.contact_context("sarah", fmt="json"))
        assert d["count"] == 3

    def test_unique_partial_match_and_ambiguity(self, seeded):
        assert commands.contact_context("bo").startswith("bob|no cached messages")
        assert "several contacts" in commands.contact_context("sar")
        assert commands.contact_context("nobody").startswith("Error: No contact 'nobody'")

    def test_raw_address_gets_a_dossier(self, seeded):
        out = commands.contact_context("jimbob@x.com")
        assert out.startswith("jimbob@x.com|1 msgs|0 unread|last 2026-03-09")

    def test_makes_no_api_calls(self, seeded, monkeypatch):
        _no_network(monkeypatch)
        assert "sarah|3 msgs" in commands.contact_context("sarah")

    def test_cli_joins_multiword_alias(self, seeded, capsys):
        args = cli._build_parser().parse_args(["contacts", "context", "Sarah", "Connor"])
        args.func(args)
        assert capsys.readouterr().out.startswith("sarah connor|1 msgs")


# ---------------------------------------------------------------------------
# Calendar wiring
# ---------------------------------------------------------------------------


class _CalStub:
    def __init__(self, events=None, detail=None):
        self.calls: list[str] = []
        self._events = events or []
        self._detail = detail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def list_events(self, time_min, time_max, count=250):
        self.calls.append("list_events")
        return [dict(e) for e in self._events]

    async def read_event(self, event_id):
        self.calls.append("read_event")
        return dict(self._detail)


def _event(eid, start, attendees, title="Mtg"):
    return {"id": eid, "source": "gc", "title": title, "start": start,
            "end": start, "all_day": False, "attendees_summary": f"{len(attendees)} people",
            "_attendees": attendees}


DETAIL = {
    "id": "gc:e1", "source": "gc", "title": "Budget", "start": "2026-03-10T10:00:00Z",
    "end": "2026-03-10T11:00:00Z", "organizer": "me@gmail.com",
    "attendees": [
        {"name": "Sarah", "email": "sarah@acme.com", "status": "accepted"},
        {"name": "Stranger", "email": "stranger@nowhere.org", "status": "needsAction"},
        {"name": "Me", "email": "me@gmail.com", "status": "accepted"},
    ],
    "_attendees": ["sarah@acme.com"],
}


class TestCalEvent:
    @pytest.mark.asyncio
    async def test_enriched_by_default_with_zero_extra_calls(self, seeded, monkeypatch):
        stub = _CalStub(detail=DETAIL)
        _no_network(monkeypatch, {"gc": stub})
        out = await commands.cal_event("gc:e1", None, "pipe")
        assert stub.calls == ["read_event"]
        block = out.split("<context>\n", 1)[1].split("\n</context>", 1)[0].splitlines()
        assert block == [
            "WHO|UNREAD|LAST|LAST_SUBJECT",
            "sarah|2|2026-03-05|Q1 budget review (g)",
            "stranger@nowhere.org|0||",
        ]

    @pytest.mark.asyncio
    async def test_no_context(self, seeded, monkeypatch):
        _no_network(monkeypatch, {"gc": _CalStub(detail=DETAIL)})
        out = await commands.cal_event("gc:e1", None, "pipe", context=False)
        assert "<context>" not in out

    @pytest.mark.asyncio
    async def test_json_has_context_but_no_private_key(self, seeded, monkeypatch):
        _no_network(monkeypatch, {"gc": _CalStub(detail=DETAIL)})
        obj = json.loads(await commands.cal_event("gc:e1", None, "json"))
        assert "_attendees" not in obj
        assert obj["context"][0]["who"] == "sarah"

    @pytest.mark.asyncio
    async def test_broken_cache_never_breaks_the_event(self, seeded, monkeypatch):
        _no_network(monkeypatch, {"gc": _CalStub(detail=DETAIL)})

        def broken(*a, **k):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(enrich, "attendee_context", broken)
        out = await commands.cal_event("gc:e1", None, "pipe")
        assert "<title>Budget</title>" in out and "<context>" not in out


class TestCalListingContext:
    EVENTS = [
        _event("gc:a", "2026-03-10T09:00:00Z", ["sarah@acme.com", "me@gmail.com"]),
        _event("gc:b", "2026-03-10T11:00:00Z", ["Sarah.Lee@corp.com", "new@guy.io"]),
    ]

    @pytest.mark.asyncio
    async def test_context_section_one_line_per_person(self, seeded, monkeypatch):
        stub = _CalStub(events=self.EVENTS)
        _no_network(monkeypatch, {"gc": stub})
        r = await commands.cal_today(None, "pipe", context=True)
        assert stub.calls == ["list_events"]
        section = r.output.split("\n\n", 1)[1].splitlines()
        assert section == [
            "CONTEXT REFS|WHO|UNREAD|LAST|LAST_SUBJECT",
            "0|sarah|2|2026-03-05|Q1 budget review (g)",
            "0|new@guy.io|0||",
        ]

    @pytest.mark.asyncio
    async def test_refs_listed_when_ref_table_given(self, seeded, monkeypatch):
        from ts4k.state.refs import RefTable

        _no_network(monkeypatch, {"gc": _CalStub(events=self.EVENTS)})
        r = await commands.cal_week(None, "pipe", ref_table=RefTable(), context=True)
        assert "\n1,2|sarah|2|" in r.output
        assert "\n2|new@guy.io|0||" in r.output

    @pytest.mark.asyncio
    async def test_off_by_default_and_private_key_never_leaks(self, seeded, monkeypatch):
        _no_network(monkeypatch, {"gc": _CalStub(events=self.EVENTS)})
        r = await commands.cal_tomorrow(None, "json")
        assert "_attendees" not in r.output and "context" not in r.output
        r = await commands.cal_tomorrow(None, "pipe")
        assert "CONTEXT" not in r.output

    @pytest.mark.asyncio
    async def test_json_context(self, seeded, monkeypatch):
        _no_network(monkeypatch, {"gc": _CalStub(events=self.EVENTS)})
        r = await commands.cal_today(None, "json", context=True)
        evs = json.loads(r.output)
        assert [c["who"] for c in evs[1]["context"]] == ["sarah", "new@guy.io"]


class TestSurface:
    @pytest.mark.parametrize("argv,expected", [
        (["cal", "event", "1"], True),
        (["cal", "event", "1", "--no-context"], False),
        (["cal", "today", "--context"], True),
        (["cal", "week"], False),
        (["cal", "--context"], True),
    ])
    def test_cli_flags(self, argv, expected):
        assert cli._build_parser().parse_args(argv).context is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("view,context,expected", [
        ("event", None, True), ("event", False, False),
        ("today", None, False), ("week", True, True),
    ])
    async def test_mcp_cal_context_defaults(self, monkeypatch, view, context, expected):
        seen = {}

        async def fake_event(**kw):
            seen.update(kw)
            return "ok"

        async def fake_list(**kw):
            seen.update(kw)
            return commands.CommandResult(output="ok")

        monkeypatch.setattr(commands, "cal_event", fake_event)
        monkeypatch.setattr(commands, "cal_today", fake_list)
        monkeypatch.setattr(commands, "cal_week", fake_list)
        await server.cal(view=view, ref="1", context=context)
        assert seen["context"] is expected

    @pytest.mark.asyncio
    async def test_mcp_admin_routes_contacts_context(self, seeded):
        assert (await server._run_cli_command("contacts context sarah")).startswith("sarah|3 msgs")

    def test_detail_dates_are_local(self):
        out = format_event_detail(
            {"id": "x", "title": "t", "start": "2026-03-10", "end": "2026-03-11",
             "all_day": True},
            tz="America/New_York",
            context=[{"who": "a", "unread": 1, "last": "2026-03-01T02:00:00Z",
                      "subject": "line\nbreak " + "x" * 80, "source": "g"}],
        )
        line = out.split("<context>\n", 1)[1].splitlines()[1]
        assert line.startswith("a|1|2026-02-28|line break x")
        assert len(line) < 90 and line.endswith("… (g)")


class TestAdapterAttendees:
    def test_gcal_listing_carries_addresses_not_rooms(self, tmp_path):
        a = GcalAdapter(GcalAdapterConfig(
            email="me@gmail.com", calendar_id="primary", calendar_name="", timezone="UTC",
            config_dir=tmp_path, level="readonly"), prefix="gc")
        ev = a._normalize_event({
            "id": "1", "summary": "x", "start": {"dateTime": "2026-03-10T10:00:00Z"},
            "end": {"dateTime": "2026-03-10T11:00:00Z"},
            "attendees": [{"email": "a@b.c"}, {"email": "room@resource.calendar.google.com",
                                                "resource": True}],
        })
        assert ev["_attendees"] == ["a@b.c"]

    def test_o365cal_listing_carries_addresses_not_rooms(self, tmp_path):
        a = O365CalAdapter(O365CalAdapterConfig(
            email="me@corp.com", client_id="c", tenant_id="t", calendar_id="default",
            calendar_name="", timezone="UTC", config_dir=tmp_path, level="readonly"),
            prefix="oc")
        ev = a._normalize_event({
            "id": "1", "subject": "x",
            "start": {"dateTime": "2026-03-10T10:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-03-10T11:00:00", "timeZone": "UTC"},
            "attendees": [
                {"type": "required", "emailAddress": {"address": "a@b.c"}},
                {"type": "resource", "emailAddress": {"address": "room@corp.com"}},
            ],
        })
        assert ev["_attendees"] == ["a@b.c"]


def test_enrich_module_never_imports_adapters_lazily():
    """Static guard: enrichment code reaches no adapter or network client."""
    src = Path(enrich.__file__).read_text(encoding="utf-8")
    for banned in ("_make_adapter", "httpx", "adapters", "connect("):
        assert banned not in src
