# tests/test_o365_draft.py
"""Tests for O365 draft creation with reply threading."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig


def _mock_response(json_data: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=json_data, request=httpx.Request("POST", "http://test"))


@pytest.fixture
def o365_draft():
    adapter = O365Adapter(
        O365AdapterConfig(client_id="test-id", level="draft"), prefix="o"
    )
    adapter._client = AsyncMock(spec=httpx.AsyncClient)
    return adapter


class TestNewDraft:
    @pytest.mark.asyncio
    async def test_creates_draft_message(self, o365_draft):
        o365_draft._client.post = AsyncMock(
            return_value=_mock_response({
                "id": "AAMkDraft123",
                "subject": "Hello",
            })
        )
        result = await o365_draft.create_draft(
            to="alice@example.com",
            subject="Hello",
            body="Hi Alice!",
        )
        assert result["id"] == "o:AAMkDraft123"
        assert result["status"] == "draft_created"
        call_args = o365_draft._client.post.call_args
        assert "/messages" in call_args[0][0]
        payload = call_args[1]["json"]
        assert payload["subject"] == "Hello"
        assert payload["body"]["content"] == "Hi Alice!"
        assert payload["toRecipients"][0]["emailAddress"]["address"] == "alice@example.com"

    @pytest.mark.asyncio
    async def test_draft_level_gating(self):
        adapter = O365Adapter(
            O365AdapterConfig(client_id="test-id", level="modify"), prefix="o"
        )
        adapter._client = AsyncMock(spec=httpx.AsyncClient)
        with pytest.raises(PermissionError, match="level='draft'"):
            await adapter.create_draft(to="a@b.com", subject="X", body="Y")


class TestReplyDraft:
    @pytest.mark.asyncio
    async def test_reply_uses_create_reply(self, o365_draft):
        o365_draft._client.post = AsyncMock(
            return_value=_mock_response({"id": "AAMkDraft456", "conversationId": "convABC"})
        )
        result = await o365_draft.create_draft(
            to="alice@example.com",
            subject="Re: Budget review",
            body="Looks good & done.\nThanks",
            reply_to_message_id="o:AAMkOrig",
        )
        assert result == {"id": "o:AAMkDraft456", "status": "draft_created"}
        o365_draft._client.post.assert_awaited_once()
        call_args = o365_draft._client.post.call_args
        assert call_args[0][0].endswith("/messages/AAMkOrig/createReply")
        payload = call_args[1]["json"]
        assert "conversationId" not in payload.get("message", {})
        assert payload["message"]["toRecipients"][0]["emailAddress"]["address"] == "alice@example.com"
        assert payload["comment"] == "Looks good &amp; done.<br>Thanks"

    @pytest.mark.asyncio
    async def test_reply_respects_mailbox_base_url(self):
        adapter = O365Adapter(
            O365AdapterConfig(client_id="test-id", level="draft", mailbox="help@example.com"),
            prefix="oh",
        )
        adapter._client = AsyncMock(spec=httpx.AsyncClient)
        adapter._client.post = AsyncMock(return_value=_mock_response({"id": "D1"}))
        await adapter.create_draft(
            to="a@b.com", subject="x", body="y", reply_to_message_id="oh:M1",
        )
        assert adapter._client.post.call_args[0][0] == "/users/help@example.com/messages/M1/createReply"
