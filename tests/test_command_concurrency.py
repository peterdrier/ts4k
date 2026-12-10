"""Batch manage reuses one connection per source; calendars fetch in parallel."""

from __future__ import annotations

import asyncio

import pytest

from ts4k import commands
from ts4k.state import sources


class FakeAdapter:
    """Counts connections; fails on demand."""

    def __init__(self, prefix: str, log: list[str], *, fail_connect=False,
                 fail_ids=(), events=None, delay=0.0, fail_events=False):
        self.prefix = prefix
        self.log = log
        self.fail_connect = fail_connect
        self.fail_ids = set(fail_ids)
        self.events = events or []
        self.delay = delay
        self.fail_events = fail_events

    async def __aenter__(self):
        self.log.append(f"connect {self.prefix}")
        if self.fail_connect:
            raise RuntimeError("connect refused")
        return self

    async def __aexit__(self, *exc):
        return None

    async def archive_message(self, mid):
        if mid in self.fail_ids:
            raise RuntimeError("boom")
        return {"id": mid, "status": "archived"}

    async def list_events(self, time_min, time_max, count):
        self.log.append(f"start {self.prefix}")
        await asyncio.sleep(self.delay)
        self.log.append(f"end {self.prefix}")
        if self.fail_events:
            raise RuntimeError(f"{self.prefix} down")
        return list(self.events)


def _patch_adapters(monkeypatch, adapters: dict[str, FakeAdapter]):
    monkeypatch.setattr(
        commands, "_make_adapter", lambda prefix, cfg: adapters.get(prefix)
    )


# ---------------------------------------------------------------------------
# manage_message batching
# ---------------------------------------------------------------------------


@pytest.fixture
def mail_sources(ts4k_config):
    sources.add("g", provider="gmail", email="a@b.com", level="modify")
    sources.add("o", provider="o365", client_id="cid", level="modify")


class TestManageBatching:
    async def test_one_connection_per_distinct_source(self, mail_sources, monkeypatch):
        log: list[str] = []
        _patch_adapters(monkeypatch, {
            "g": FakeAdapter("g", log), "o": FakeAdapter("o", log),
        })
        out = await commands.manage_message("archive", "g:1,o:1,g:2,o:2,g:3")
        assert sorted(log) == ["connect g", "connect o"]
        assert out.splitlines() == [
            "g:1: archived", "o:1: archived", "g:2: archived",
            "o:2: archived", "g:3: archived",
        ]

    async def test_per_message_errors_keep_their_place(self, mail_sources, monkeypatch):
        log: list[str] = []
        _patch_adapters(monkeypatch, {
            "g": FakeAdapter("g", log, fail_ids={"g:2"}),
            "o": FakeAdapter("o", log),
        })
        out = await commands.manage_message("archive", "g:1,g:2,o:1,x:9,nocolon,g:3")
        assert out.splitlines() == [
            "g:1: archived",
            "g:2: error — boom",
            "o:1: archived",
            "x:9: error — unknown source 'x'",
            "nocolon: error — missing source prefix",
            "g:3: archived",
        ]
        assert sorted(log) == ["connect g", "connect o"]

    async def test_connect_failure_reported_for_each_message_of_that_source(
        self, mail_sources, monkeypatch
    ):
        log: list[str] = []
        _patch_adapters(monkeypatch, {
            "g": FakeAdapter("g", log, fail_connect=True),
            "o": FakeAdapter("o", log),
        })
        out = await commands.manage_message("archive", "g:1,o:1,g:2")
        assert out.splitlines() == [
            "g:1: error — connect refused",
            "o:1: archived",
            "g:2: error — connect refused",
        ]
        assert log.count("connect g") == 1


# ---------------------------------------------------------------------------
# _cal_fetch_events parallelism
# ---------------------------------------------------------------------------


@pytest.fixture
def cal_sources(ts4k_config):
    sources.add("ca", provider="gcal", email="a@b.com", calendar_id="primary")
    sources.add("cb", provider="gcal", email="a@b.com", calendar_id="work")


def _event(eid: str, start: str) -> dict:
    return {"id": eid, "title": eid, "start": start, "end": start}


T_MIN, T_MAX = "2026-12-10T00:00:00+00:00", "2026-12-12T00:00:00+00:00"


class TestCalendarParallelFetch:
    async def test_sources_are_fetched_concurrently(self, cal_sources, monkeypatch):
        log: list[str] = []
        _patch_adapters(monkeypatch, {
            "ca": FakeAdapter("ca", log, delay=0.05,
                              events=[_event("ca:1", "2026-12-11T10:00:00Z")]),
            "cb": FakeAdapter("cb", log, delay=0.01,
                              events=[_event("cb:1", "2026-12-11T09:00:00Z")]),
        })
        events = await commands._cal_fetch_events(None, T_MIN, T_MAX)
        # Both started before either finished.
        starts = [e for e in log if e.startswith("start")]
        first_end = next(i for i, e in enumerate(log) if e.startswith("end"))
        assert all(log.index(s) < first_end for s in starts) and len(starts) == 2
        assert [e["id"] for e in events] == ["cb:1", "ca:1"]

    async def test_failing_source_does_not_lose_the_others(self, cal_sources, monkeypatch):
        log: list[str] = []
        _patch_adapters(monkeypatch, {
            "ca": FakeAdapter("ca", log, fail_events=True),
            "cb": FakeAdapter("cb", log,
                              events=[_event("cb:1", "2026-12-11T09:00:00Z")]),
        })
        events = await commands._cal_fetch_events(None, T_MIN, T_MAX)
        assert [e["id"] for e in events] == ["cb:1"]

    async def test_all_failing_errors_listed_in_source_order(self, cal_sources, monkeypatch):
        log: list[str] = []
        # cb fails first, but the report follows source order.
        _patch_adapters(monkeypatch, {
            "ca": FakeAdapter("ca", log, delay=0.03, fail_events=True),
            "cb": FakeAdapter("cb", log, fail_events=True),
        })
        with pytest.raises(RuntimeError) as exc:
            await commands._cal_fetch_events("gcal", T_MIN, T_MAX)
        assert str(exc.value) == "[ca] ca down; [cb] cb down"
