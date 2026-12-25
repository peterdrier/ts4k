"""Exercise actual bridge pagination and keyed command state, without network I/O."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from ts4k import commands
from ts4k.adapters.whatsapp import WhatsAppAdapter, WhatsAppAdapterConfig
from ts4k.state import keyed_watermarks as kwm, sources
from ts4k.state.refs import RefTable, message_ref_id

START = datetime(2026, 11, 30, tzinfo=timezone.utc)
LOW = START.strftime("%Y-%m-%dT%H:%M:%SZ")
CHAT = "123456789@lid"


def message(i, seconds=None, jid=CHAT):
    return {"id": f"m{i}", "chat_jid": jid, "sender_jid": jid,
            "timestamp": (START + timedelta(seconds=i if seconds is None else seconds)).isoformat(),
            "content": "preview"}


@pytest.fixture
def bridge(ts4k_config, monkeypatch):
    sources.add("w", provider="whatsapp", bridge_token="test")
    kwm.update("daily", {"w": LOW})
    adapter = WhatsAppAdapter(WhatsAppAdapterConfig())
    rows, calls = [], []

    async def noop():
        pass

    async def api_get(path):
        assert path == "/api/health"
        return httpx.Response(204)

    async def tool(name, args):
        assert name == "list_messages"
        calls.append(args)
        bound = datetime.fromisoformat(args["after"])
        matches = [r for r in rows if datetime.fromisoformat(r["timestamp"]) > bound]
        matches.sort(key=lambda r: (r["timestamp"], r["id"], r["chat_jid"]), reverse=True)
        size = min(args["limit"], 1000)
        start = args["page"] * size
        return "\n".join(json.dumps(r) for r in matches[start:start + size])

    monkeypatch.setattr(adapter, "connect", noop)
    monkeypatch.setattr(adapter, "_api_get", api_get)
    monkeypatch.setattr(adapter, "_call_tool", tool)
    monkeypatch.setattr(commands, "_make_adapter", lambda prefix, cfg: adapter)
    return adapter, rows, calls


async def test_whatsnew_uses_requested_count_and_pages_above_bridge_cap(bridge):
    adapter, rows, calls = bridge
    rows.extend(message(i) for i in range(1, 184))
    assert len(await adapter.whatsnew(since=LOW, count=200)) == 183
    rows.extend(message(i) for i in range(184, 1111))
    result = await adapter.whatsnew(since=LOW, count=1050)
    assert len({m["id"] for m in result}) == 1050
    assert [(a["limit"], a["page"]) for a in calls] == [(200, 0), (1000, 0), (1000, 1)]


@pytest.mark.parametrize("size,count", [(183, 20), (183, 200), (1137, 300)])
async def test_drain_newest_first_without_skips_or_repeats(bridge, size, count):
    _, rows, _ = bridge
    rows.extend(message(i) for i in range(1, size + 1))
    received = []
    for _ in range((size + count - 1) // count):
        result = await commands.whatsnew("daily", count=count)
        assert not result.error
        received.extend(m["id"] for m in result._messages)
        assert result.has_more == (len(received) < size)
        if result.has_more:
            assert kwm.get("daily", "w") == LOW
    assert received == [f"w:m{i}" for i in range(size, 0, -1)]
    assert len(kwm.snapshot("daily")[1]["w"]) == 1
    assert (await commands.whatsnew("daily")).error == "No new messages."


async def test_boundary_ties_new_arrivals_and_cross_chat_collisions(bridge):
    _, rows, _ = bridge
    rows.extend([message(1, 1), message(1, 1, "123456@broadcast"), message(2, 1)])
    refs = RefTable()
    read = []
    for i in range(4):
        if i == 3:
            rows.append(message(3, 1))
        result = await commands.whatsnew("daily", count=1, ref_table=refs)
        assert len(result._messages) == 1
        read.append(message_ref_id(result._messages[0]))
    assert len(set(read)) == len(rows) == 4
    assert [refs.resolve(str(i)) for i in range(1, 5)] == read
    assert (await commands.whatsnew("daily")).error == "No new messages."


async def test_arrival_during_backlog_and_overlapping_pages(bridge):
    adapter, rows, _ = bridge
    rows.extend(message(i) for i in range(1, 1003))
    original = adapter._call_tool

    async def insert_before_second(name, args):
        if args["page"] == 1 and len(rows) == 1002:
            rows.append(message(1003))
        return await original(name, args)

    adapter._call_tool = insert_before_second
    first = await commands.whatsnew("daily", count=1001)
    assert len({m["id"] for m in first._messages}) == 1001 and first.has_more
    second = await commands.whatsnew("daily", count=10)
    assert [m["id"] for m in second._messages] == ["w:m1003", "w:m1"]
    assert kwm.get("daily", "w") == "2026-11-30T00:16:43Z"


async def test_filtered_page_does_not_hide_older_match(bridge, monkeypatch):
    _, rows, calls = bridge
    rows.extend(message(i, jid="567890@g.us") for i in range(2, 221))
    rows.append(message(1))
    monkeypatch.setattr(commands.filters, "get_config", lambda: {"skip_groups": True})
    result = await commands.whatsnew("daily", filter=True)
    assert [m["id"] for m in result._messages] == ["w:m1"]
    assert len(calls) == 2


async def test_disconnected_or_bad_page_cannot_report_empty_or_advance(bridge):
    adapter, rows, calls = bridge
    rows.extend(message(i) for i in range(1, 1003))

    async def failed(path):
        return httpx.Response(503)

    get = adapter._api_get
    adapter._api_get = failed
    result = await commands.whatsnew("daily")
    assert "disconnected" in result.error and "No new" not in result.error
    assert not calls and kwm.get("daily", "w") == LOW
    status = commands.get_status(sessions=await commands.whatsapp_sessions())
    assert "[error]" in status and "stale" in status

    adapter._api_get = get
    assert "connected" in commands.get_status(sessions=await commands.whatsapp_sessions())
    original = adapter._call_tool

    async def fail_second(name, args):
        if args["page"] == 1:
            return '{"id":"broken"}'
        return await original(name, args)

    adapter._call_tool = fail_second
    result = await commands.whatsnew("daily", count=1001)
    assert result.error and "unchanged" in result.error
    assert kwm.snapshot("daily") == ({"w": LOW}, {})


async def test_mixed_sources_partial_failure_and_global_truncation(bridge, monkeypatch):
    adapter, rows, _ = bridge
    rows.extend(message(i) for i in range(1, 4))
    sources.add("g", provider="gmail")

    async def gmail(*args, **kwargs):
        return [{"id": "g:a", "source": "g", "date": "2026-12-01T10:00:00Z"}]

    monkeypatch.setattr(commands, "_fetch_for_source", gmail)
    result = await commands.whatsnew("daily", count=2)
    assert [m["id"] for m in result._messages] == ["g:a", "w:m3"]
    old = kwm.snapshot("daily")
    assert old[0]["g"] == "2026-12-01T10:00:00Z" and old[0]["w"] == LOW

    async def offline(path):
        raise ConnectionError("down")

    get = adapter._api_get
    adapter._api_get = offline
    result = await commands.whatsnew("daily", count=2)
    assert "Warning [w]" in result.output and result._messages[0]["id"] == "g:a"
    assert kwm.snapshot("daily") == old
    adapter._api_get = get
    result = await commands.whatsnew("daily", source="w")
    assert [m["id"] for m in result._messages] == ["w:m2", "w:m1"]


def test_stale_poll_cannot_undo_a_newer_cursor(ts4k_config):
    first = kwm.snapshot("daily")
    kwm.update("daily", {"w": LOW}, delivered={"w": {"w:chat/m1": LOW}}, expected=first)
    kwm.update("daily", {"w": LOW, "g": LOW}, expected=first)
    assert kwm.snapshot("daily") == ({"w": LOW, "g": LOW}, {"w": {"w:chat/m1": LOW}})
