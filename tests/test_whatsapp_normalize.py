"""WhatsApp from/subject mapping (todos P1.5).

Payloads follow the bridge's message dict (whatsapp-mcp
``mcpread.go: toDict``): ``sender_jid`` is usually the bare user part,
``sender_name`` is "Me" / "System" / a contact-table name / the bare sender.
"""

from __future__ import annotations

import json

import pytest

from ts4k.adapters.whatsapp import (
    parse_list_chats_response,
    parse_list_messages_response,
    parse_message_context_response,
)


def _msg(**fields) -> dict:
    return {"id": "3EB0AA", "timestamp": "2026-03-02T09:14:00+00:00",
            "content": "hello", "is_from_me": False, "media_type": None, **fields}


def _parse(**fields) -> dict:
    return parse_list_messages_response(json.dumps(_msg(**fields)), "w")[0]


# -- 1-on-1 chats: the contact, not an unrelated label --------------------

@pytest.mark.parametrize("chat_jid", ["34600111222@s.whatsapp.net", "998877665544@lid"])
def test_direct_chat_is_from_the_contact(chat_jid):
    row = _parse(chat_jid=chat_jid, chat_name="Rosa Quint",
                 sender_jid=chat_jid.split("@")[0], sender_name="Acme Widgets Ltd")
    assert (row["from"], row["subject"]) == ("Rosa Quint", "Rosa Quint")


def test_direct_chat_own_message_is_from_me():
    row = _parse(chat_jid="34600111222@s.whatsapp.net", chat_name="Rosa Quint",
                 sender_jid="15550100", sender_name="Acme Widgets Ltd", is_from_me=True)
    assert (row["from"], row["subject"]) == ("Me", "Rosa Quint")


@pytest.mark.parametrize("chat_name", ["34600111222", "+34 600 111 222", "", None])
def test_direct_chat_without_a_real_chat_name_keeps_the_sender_name(chat_name):
    row = _parse(chat_jid="34600111222@s.whatsapp.net", chat_name=chat_name,
                 sender_jid="34600111222", sender_name="Rosa Q")
    assert row["from"] == "Rosa Q"


def test_group_member_name_is_untouched():
    row = _parse(chat_jid="123456-789@g.us", chat_name="Build Crew",
                 sender_jid="34600111222", sender_name="Rosa Quint")
    assert (row["from"], row["subject"]) == ("Rosa Quint", "Build Crew")


# -- group system notifications: group in subject, never in from ----------

@pytest.mark.parametrize("sender_jid", ["123456-789", "123456-789@g.us"])
def test_swapped_group_notification_is_swapped_back(sender_jid):
    # The group authored it, so the sender's name is the group's name.
    row = _parse(chat_jid="123456-789@g.us", chat_name="Lee Marsh",
                 sender_jid=sender_jid, sender_name="Build Crew",
                 content="Group members have changed")
    assert (row["from"], row["subject"]) == ("Lee Marsh", "Build Crew")


@pytest.mark.parametrize("sender_name", ["System", "123456-789", "Build Crew", ""])
def test_group_notification_is_from_system(sender_name):
    row = _parse(chat_jid="123456-789@g.us", chat_name="Build Crew",
                 sender_jid="123456-789@g.us", sender_name=sender_name,
                 content="Group members have changed")
    assert (row["from"], row["subject"]) == ("System", "Build Crew")


# -- broadcast pseudo-chats: never named after a participant ---------------

@pytest.mark.parametrize("chat_jid,label", [
    ("status@broadcast", "Status Updates"),
    ("1775375205@broadcast", "Broadcast List"),
])
def test_broadcast_chat_is_not_named_after_a_poster(chat_jid, label):
    row = _parse(chat_jid=chat_jid, chat_name="Lee Marsh",
                 sender_jid="34600111222", sender_name="Rosa Quint")
    assert (row["from"], row["subject"], row["chat_name"]) == ("Rosa Quint", label, label)

    chats = json.dumps({"jid": chat_jid, "name": "Lee Marsh", "last_message": "x"})
    chat = parse_list_chats_response(chats, "w")[0]
    assert (chat["from"], chat["subject"]) == (label, label)


def test_context_subject_uses_the_mapped_name():
    payload = json.dumps({"message": _msg(
        chat_jid="status@broadcast", chat_name="Lee Marsh",
        sender_jid="34600111222", sender_name="Rosa Quint")})
    assert parse_message_context_response(payload, "w")["subject"] == "Status Updates"
