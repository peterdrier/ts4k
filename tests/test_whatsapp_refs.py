"""WhatsApp references preserve the exact archive message key."""

from __future__ import annotations

import json

import pytest

from ts4k.adapters.whatsapp import (
    WhatsAppAdapter,
    WhatsAppAdapterConfig,
    parse_list_messages_response,
)
from ts4k.core.format import format_listing
from ts4k.state.refs import RefTable

PHONE = "34600111222@s.whatsapp.net"
LID = "34600111222@lid"


def _message(chat_jid: str, message_id: str = "same", **fields) -> dict:
    return {
        "id": message_id,
        "chat_jid": chat_jid,
        "timestamp": "2026-03-02T09:14:00+00:00",
        **fields,
    }


def test_refs_distinguish_same_id_in_one_listing_and_across_listings(tmp_path):
    source = "work:wa"
    phone, lid = parse_list_messages_response(json.dumps([_message(PHONE), _message(LID)]), source)
    assert phone["id"] == lid["id"] == f"{source}:same"

    table = RefTable()
    table.assign([phone])
    path = tmp_path / "refs.json"
    table.save(path)
    restored = RefTable()
    restored.load(path)

    for refs in (table, restored):
        ref_map = refs.assign([lid, phone])
        assert refs.resolve("#1") == f"{source}:{PHONE}/same"
        assert refs.resolve("#2") == f"{source}:{LID}/same"
        lines = format_listing([lid, phone], ref_map=ref_map).splitlines()
        assert [line.split("|")[1] for line in lines if line.startswith(" |")][-2:] == ["2", "1"]

    # Listings without short refs expose an explicit lookup ID.
    ids = [row["id"] for row in json.loads(format_listing([phone, lid], fmt="json"))]
    assert ids == [f"{source}:{PHONE}/same", f"{source}:{LID}/same"]


@pytest.mark.asyncio
async def test_scoped_refs_read_target_and_pass_exact_media_key(monkeypatch, tmp_path):
    adapter = WhatsAppAdapter(WhatsAppAdapterConfig(bridge_store=str(tmp_path)), prefix="x")
    (tmp_path / LID).mkdir()
    (tmp_path / LID / "sample.jpg").write_bytes(b"test")
    calls = []

    async def call_tool(name, arguments):
        calls.append((name, arguments))
        if name == "get_message_context":
            return json.dumps({
                "message": _message(arguments["chat_jid"], content="target"),
                "before": [_message(PHONE, "previous", content="neighbor")],
            })
        return json.dumps({"success": True, "file_path": f"/app/store/{LID}/sample.jpg"})

    monkeypatch.setattr(adapter, "_call_tool", call_tool)

    assert (await adapter.read_message(f"x:{LID}/same"))["body"] == "target"
    context = await adapter.read_thread(f"x:{LID}/same")
    assert [m["chat_jid"] for m in context["messages"]] == [PHONE, LID]
    assert (await adapter.download_media(f"x:{LID}/same"))["success"]
    assert calls == [
        ("get_message_context", {"message_id": "same", "chat_jid": LID, "before": 0, "after": 0}),
        ("get_message_context", {"message_id": "same", "chat_jid": LID, "before": 10, "after": 10}),
        ("get_message_context", {"message_id": "same", "chat_jid": LID, "before": 0, "after": 0}),
        ("download_media", {"message_id": "same", "chat_jid": LID}),
    ]


@pytest.mark.parametrize("method", ["read_message", "read_thread", "download_media"])
@pytest.mark.parametrize("target", [_message(PHONE), _message(LID, "different")])
@pytest.mark.asyncio
async def test_scoped_reads_refuse_wrong_anchor_even_with_matching_neighbor(monkeypatch, method, target):
    adapter = WhatsAppAdapter(WhatsAppAdapterConfig())
    calls = []

    async def call_tool(name, arguments):
        calls.append(name)
        return json.dumps({"message": target, "before": [_message(LID)]})

    monkeypatch.setattr(adapter, "_call_tool", call_tool)
    with pytest.raises(RuntimeError, match="Message not found"):
        await getattr(adapter, method)(f"w:{LID}/same")
    assert calls == ["get_message_context"]


@pytest.mark.parametrize("reference", [f"w:{LID}/", f"w:{LID}/extra/id", "w:invalid/id"])
@pytest.mark.asyncio
async def test_malformed_scoped_id_never_requests_a_chat(monkeypatch, reference):
    adapter = WhatsAppAdapter(WhatsAppAdapterConfig())

    async def call_tool(name, arguments):
        pytest.fail(f"Unexpected bridge call: {name}")

    monkeypatch.setattr(adapter, "_call_tool", call_tool)
    with pytest.raises(ValueError, match="Invalid WhatsApp message reference"):
        await adapter.read_thread(reference)


@pytest.mark.parametrize("chat_jid", ["123456@g.us", "status@broadcast"])
def test_non_direct_member_fallback_uses_sender_identity(monkeypatch, chat_jid):
    monkeypatch.setattr("ts4k.state.contacts.resolve", lambda identifier: None)
    sender_jid = "123456@lid"
    payload = _message(chat_jid, chat_name="Crew", sender_jid=sender_jid)
    [message] = parse_list_messages_response(json.dumps(payload), "w")
    assert message["from"] == sender_jid

    payload["sender_jid"] = ""
    [message] = parse_list_messages_response(json.dumps(payload), "w")
    assert message["from"] == ""
