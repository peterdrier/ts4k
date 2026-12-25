"""WhatsApp send guardrails (CLI-only, text-only, allowlisted, robot-prefixed).

All mocked: bridge history and health via ``_api_get`` and ``/api/send`` via
``_post_send`` or an httpx MockTransport.  Nothing here touches a network.
"""

from __future__ import annotations

import json

import httpx
import pytest

from ts4k import commands, server
from ts4k.adapters import wa_bridge_auth
from ts4k.adapters.whatsapp import (
    BOT_PREFIX,
    MIN_OWN_MESSAGES,
    WhatsAppAdapter,
    WhatsAppAdapterConfig,
)
from ts4k.core.levels import AccessLevel, check_level
from ts4k.state import sources

JID = "34600123456@s.whatsapp.net"


def _rows(chat_jid: str, own: int, theirs: int = 0) -> str:
    rows = [{"id": f"m{i}", "chat_jid": chat_jid, "is_from_me": True} for i in range(own)]
    rows += [{"id": f"t{i}", "chat_jid": chat_jid, "is_from_me": False} for i in range(theirs)]
    return "\n".join(json.dumps(r) for r in rows)


def _adapter(monkeypatch, history: dict[str, str] | None = None, level: str | None = "send"):
    """Adapter with mocked read tools; returns (adapter, tool_calls, posts)."""
    adapter = WhatsAppAdapter(WhatsAppAdapterConfig(level=level))
    calls: list[tuple[str, dict]] = []
    posts: list[dict] = []

    async def fake_get(path, **params):
        calls.append((path, params))
        if path == "/api/health":
            return httpx.Response(204)
        assert path == "/api/direct-history"
        jid = params["jid"]
        rows = (history or {}).get(jid, "")
        own = {m["id"] for m in map(json.loads, rows.splitlines())
               if m["chat_jid"] == jid and m["is_from_me"] is True}
        return httpx.Response(200, json={"jid": jid, "own_messages": len(own)})

    async def fake_post(payload):
        posts.append(payload)
        return {"success": True, "message": "Message sent"}

    monkeypatch.setattr(adapter, "_api_get", fake_get)
    monkeypatch.setattr(adapter, "_post_send", fake_post)
    return adapter, calls, posts


# -- prefix -------------------------------------------------------------------


async def test_prefix_is_always_applied(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES)})
    await adapter.send_text(JID, "hello")
    assert posts == [{"recipient": JID, "message": "\U0001F916 hello"}]
    assert posts[0]["message"].startswith(BOT_PREFIX)


async def test_prefix_is_not_doubled(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES)})
    await adapter.send_text(JID, "\U0001F916 already")
    assert posts[0]["message"] == "\U0001F916 already"


async def test_leading_whitespace_cannot_dodge_the_prefix(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES)})
    await adapter.send_text(JID, " \U0001F916 sneaky")
    assert posts[0]["message"] == "\U0001F916  \U0001F916 sneaky"


# -- text only ------------------------------------------------------------------


async def test_media_is_rejected_before_anything_else(monkeypatch):
    adapter, calls, posts = _adapter(monkeypatch, {JID: _rows(JID, 50)})
    with pytest.raises(ValueError, match="text only"):
        await adapter.send_text(JID, "hi", media_path="/root/store/messages.db")
    assert calls == [] and posts == []


async def test_wire_payload_carries_only_recipient_and_message(monkeypatch):
    """The real _post_send: path /api/send, body exactly two keys."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"success": True, "message": "ok"})

    monkeypatch.setattr(
        wa_bridge_auth, "bridge_client_factory",
        lambda token: lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    adapter = WhatsAppAdapter(WhatsAppAdapterConfig(level="send"))
    await adapter._post_send({"recipient": JID, "message": "\U0001F916 x"})
    assert seen[0].url.path == "/api/send"
    assert set(json.loads(seen[0].content)) == {"recipient", "message"}


async def test_bridge_failure_raises(monkeypatch):
    adapter, _, _ = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES)})

    async def failing_post(payload):
        return {"success": False, "message": "Not connected to WhatsApp"}

    monkeypatch.setattr(adapter, "_post_send", failing_post)
    with pytest.raises(RuntimeError, match="Not connected"):
        await adapter.send_text(JID, "hi")


# -- level gate -------------------------------------------------------------------


@pytest.mark.parametrize("level", [None, "readonly", "modify", "draft"])
async def test_level_below_send_is_refused(monkeypatch, level):
    adapter, calls, posts = _adapter(monkeypatch, {JID: _rows(JID, 50)}, level=level)
    with pytest.raises(PermissionError, match="level='send'"):
        await adapter.send_text(JID, "hi")
    assert calls == [] and posts == []


def test_send_level_allowed_for_whatsapp_only():
    check_level(AccessLevel.SEND, AccessLevel.SEND, "send_text", provider="whatsapp")
    for provider in ("gmail", "o365", None):
        with pytest.raises(NotImplementedError, match="never sends email"):
            check_level(AccessLevel.SEND, AccessLevel.SEND, "send", provider=provider)


async def test_stdio_transport_cannot_send(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, 50)})
    adapter._config.transport = "stdio"
    with pytest.raises(RuntimeError, match="transport=http"):
        await adapter.send_text(JID, "hi")
    assert posts == []


# -- recipient + allowlist ----------------------------------------------------------


@pytest.mark.parametrize("to", [
    "120363012345678901@g.us",
    "status@broadcast",
    "1234567890@broadcast",
    "120363999999999999@newsletter",
    "34600123456:12@s.whatsapp.net",
    "34600123456@s.whatsapp.net.evil",
])
async def test_non_direct_jids_are_refused(monkeypatch, to):
    adapter, calls, posts = _adapter(monkeypatch, {to: _rows(to, 50)})
    with pytest.raises(ValueError, match="only 1-1 chats"):
        await adapter.send_text(to, "hi")
    assert calls == [] and posts == []


@pytest.mark.parametrize("to", ["Alice", "mom", "#3", "", "٣٤٦٠٠١"])
async def test_names_and_aliases_fail_closed(monkeypatch, to):
    adapter, calls, posts = _adapter(monkeypatch, {JID: _rows(JID, 50)})
    with pytest.raises(ValueError, match="not resolved"):
        await adapter.send_text(to, "hi")
    assert calls == [] and posts == []


async def test_under_threshold_is_refused(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES - 1, theirs=10)})
    with pytest.raises(PermissionError, match="allowlist"):
        await adapter.send_text(JID, "hi")
    assert posts == []


async def test_a_stranger_messaging_often_does_not_qualify(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, 0, theirs=100)})
    with pytest.raises(PermissionError, match="found 0"):
        await adapter.send_text(JID, "hi")
    assert posts == []


async def test_threshold_met_is_allowed(monkeypatch):
    adapter, calls, posts = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES, theirs=3)})
    result = await adapter.send_text(JID, "hi")
    assert result["chat_jid"] == JID
    assert len(posts) == 1
    assert calls == [("/api/direct-history", {"jid": JID}), ("/api/health", {})]


async def test_lid_chat_is_checked_and_sent_as_is(monkeypatch):
    lid = "123456789012345@lid"
    adapter, _, posts = _adapter(monkeypatch, {lid: _rows(lid, MIN_OWN_MESSAGES)})
    await adapter.send_text(lid, "hi")
    assert posts[0]["recipient"] == lid


async def test_phone_resolves_to_the_exact_chat_checked(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, MIN_OWN_MESSAGES)})
    await adapter.send_text("+34 600-123-456", "hi")
    assert posts[0]["recipient"] == JID


async def test_history_under_an_unverified_alias_does_not_count(monkeypatch):
    """Without a verified link, only exact direct history can qualify."""
    lid = "123456789012345@lid"
    adapter, _, posts = _adapter(monkeypatch, {lid: _rows(lid, 50)})
    with pytest.raises(PermissionError, match="found 0"):
        await adapter.send_text(JID, "hi")
    assert posts == []


async def test_rows_from_another_chat_are_not_counted(monkeypatch):
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows("999@s.whatsapp.net", 50)})
    with pytest.raises(PermissionError):
        await adapter.send_text(JID, "hi")
    assert posts == []


@pytest.mark.parametrize("reply", [
    {"jid": "111111@lid", "own_messages": 10},
    {"jid": JID, "own_messages": "5"},
    {"jid": JID, "own_messages": True}, None, {}, [],
])
async def test_bad_history_never_authorizes_a_send(monkeypatch, reply):
    adapter, _, posts = _adapter(monkeypatch)

    async def fake_get(path, **params):
        return httpx.Response(200, content=json.dumps(reply))

    monkeypatch.setattr(adapter, "_api_get", fake_get)
    with pytest.raises(PermissionError):
        await adapter.send_text(JID, "hi")
    assert posts == []


@pytest.mark.parametrize("failed", ["/api/direct-history", "/api/health"])
async def test_no_send_without_live_verification(monkeypatch, failed):
    adapter, _, posts = _adapter(monkeypatch)

    async def fake_get(path, **params):
        if path == failed:
            return httpx.Response(503)
        return httpx.Response(200, json={"jid": JID, "own_messages": 100})

    monkeypatch.setattr(adapter, "_api_get", fake_get)
    with pytest.raises((PermissionError, RuntimeError)):
        await adapter.send_text(JID, "hi")
    assert posts == []


async def test_reply_only_uses_exact_scoped_message_on_same_account(ts4k_config, monkeypatch):
    from ts4k.state.refs import RefTable

    for source in ("w", "w:other"):
        sources.add(source, provider="whatsapp", level="send")
    refs = RefTable()
    refs.assign([{"id": "w:m1", "source": "w", "chat_jid": JID}])
    adapter, calls, posts = _adapter(monkeypatch, {JID: _rows(JID, 5)})

    async def noop():
        pass

    async def read(name, args):
        assert name == "get_message_context"
        assert args == {"chat_jid": JID, "message_id": "m1", "before": 0, "after": 0}
        return json.dumps({"message": {"chat_jid": JID, "id": "m1"}})

    monkeypatch.setattr(adapter, "connect", noop)
    monkeypatch.setattr(adapter, "_call_tool", read)
    monkeypatch.setattr(commands, "_make_adapter", lambda *args: adapter)
    for bad in ("2", "g:abc", "w:other:abc"):
        assert (await commands.send_message("w", "hi", reply_to=bad, ref_table=refs)).startswith("Error")
    assert not calls and not posts
    assert (await commands.send_message("w", "hi", reply_to="1", ref_table=refs)).startswith("sent|")
    assert posts == [{"recipient": JID, "message": BOT_PREFIX + "hi"}]


@pytest.mark.parametrize("jid", ["34600123456", "34600123456@g.us", "status@broadcast"])
async def test_reply_cannot_reinterpret_bare_or_group_id_as_phone(ts4k_config, monkeypatch, jid):
    sources.add("w", provider="whatsapp", level="send")
    adapter, calls, posts = _adapter(monkeypatch, {JID: _rows(JID, 5)})

    async def noop():
        pass

    async def read(name, args):
        return json.dumps({"message": {"chat_jid": jid, "id": "m1"}})

    monkeypatch.setattr(adapter, "connect", noop)
    monkeypatch.setattr(adapter, "_call_tool", read)
    monkeypatch.setattr(commands, "_make_adapter", lambda *args: adapter)
    assert (await commands.send_message("w", "hi", reply_to="w:m1")).startswith("Error")
    assert not calls and not posts


# -- surface: CLI only ------------------------------------------------------------------


async def test_send_is_whatsapp_only(ts4k_config):
    sources.add("g", provider="gmail", level="send")
    out = await commands.send_message("g", "hi", to="a@b.com")
    assert out.startswith("Error: send is WhatsApp-only")


async def test_send_command_output(ts4k_config, monkeypatch):
    sources.add("w", provider="whatsapp", level="send")

    async def noop(self):
        return None

    async def fake_send(self, to, body):
        return {"id": "", "chat_jid": to}

    monkeypatch.setattr(WhatsAppAdapter, "connect", noop)
    monkeypatch.setattr(WhatsAppAdapter, "send_text", fake_send)
    assert await commands.send_message("w", "hi", to=JID) == f"sent|w:{JID}|-"


def test_mcp_server_exposes_no_send_tool():
    names = set(server.mcp._tool_manager._tools)
    assert not any("send" in n for n in names)


async def test_mcp_admin_passthrough_refuses_send():
    out = await server._run_cli_command(f"send -s w --to {JID} --body hi")
    assert "not an admin command" in out


@pytest.mark.parametrize("level,own,outcome", [
    ("readonly", 10, "blocked"), ("send", 4, "blocked"), ("send", 5, "eligible"),
])
async def test_cli_preflight_cannot_post(ts4k_config, monkeypatch, capsys, level, own, outcome):
    from ts4k.cli import _build_parser

    sources.add("w", provider="whatsapp", level=level)
    adapter, _, posts = _adapter(monkeypatch, {JID: _rows(JID, own)}, level)

    async def noop():
        pass

    monkeypatch.setattr(adapter, "connect", noop)
    monkeypatch.setattr(commands, "_make_adapter", lambda *args: adapter)
    parser = _build_parser()
    argv = ["send", "-s", "w", "--check", "--to", JID]
    args = parser.parse_args(argv)
    await args.func(args)
    assert f"|level={level}|{outcome}|nothing sent" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        parser.parse_args(argv + ["--body", "hello"])
    assert not posts
