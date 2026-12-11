"""O365 thread operations: Graph JSON batching over a conversation."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ts4k.adapters import o365
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig

FOLDERS = {"inbox": "F-INBOX", "archive": "F-ARCHIVE", "deleteditems": "F-TRASH"}


class FakeGraph:
    """Just enough of Graph: folder lookup, conversation paging, ``$batch``."""

    def __init__(self, messages: list[dict], page_size: int = 100):
        self.messages = messages
        self.page_size = page_size
        self.batches: list[list[dict]] = []
        self.filters: list[str] = []
        # sub-request URL -> responses to serve before succeeding
        self.sub_failures: dict[str, list[dict]] = {}
        self.batch_failures: list[httpx.Response] = []
        self.list_failures: list[httpx.Response] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/$batch"):
            return self._batch(request)
        if "/mailFolders/" in path:
            name = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": FOLDERS[name]})
        assert path.endswith("/messages"), path
        if self.list_failures:
            return self.list_failures.pop(0)
        query = parse_qs(urlsplit(str(request.url)).query)
        if "$filter" in query:
            self.filters.append(query["$filter"][0])
        skip = int(query.get("skip", ["0"])[0])
        body: dict = {"value": self.messages[skip:skip + self.page_size]}
        if skip + self.page_size < len(self.messages):
            body["@odata.nextLink"] = (
                f"https://graph.microsoft.com{request.url.raw_path.decode().split('?')[0]}"
                f"?skip={skip + self.page_size}"
            )
        return httpx.Response(200, json=body)

    def _batch(self, request: httpx.Request) -> httpx.Response:
        requests = json.loads(request.content)["requests"]
        self.batches.append(requests)
        assert len(requests) <= 20
        if self.batch_failures:
            return self.batch_failures.pop(0)
        responses = []
        for sub in requests:
            queued = self.sub_failures.get(sub["url"])
            reply = queued.pop(0) if queued else {"status": 200, "body": {}}
            responses.append({"id": sub["id"], **reply})
        # Graph does not promise response order.
        return httpx.Response(200, json={"responses": responses[::-1]})

    @property
    def sent(self) -> list[dict]:
        return [sub for batch in self.batches for sub in batch]


def messages(n: int, folder: str = "F-INBOX", **extra) -> list[dict]:
    return [{"id": f"AAMk{i}=", "parentFolderId": folder, "categories": [], **extra}
            for i in range(n)]


def adapter_for(graph: FakeGraph, level: str = "modify", mailbox: str | None = None):
    adapter = O365Adapter(
        O365AdapterConfig(client_id="test", level=level, mailbox=mailbox), prefix="o"
    )
    adapter._client = httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0",
        transport=httpx.MockTransport(graph),
    )
    return adapter


@pytest.fixture
def sleeps(monkeypatch):
    waited: list[float] = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(o365.asyncio, "sleep", fake_sleep)
    return waited


@pytest.mark.parametrize("count,batches", [(1, [1]), (20, [20]), (21, [20, 1]), (45, [20, 20, 5])])
async def test_batches_in_chunks_of_20(count, batches):
    graph = FakeGraph(messages(count), page_size=10)  # forces nextLink paging
    result = await adapter_for(graph).modify_thread("o:CONV1", "read")

    assert result == {"id": "o:CONV1", "status": "marked_read"}
    assert [len(b) for b in graph.batches] == batches
    assert [r["url"] for r in graph.sent] == [f"/me/messages/AAMk{i}=" for i in range(count)]
    assert all(r["method"] == "PATCH" and r["body"] == {"isRead": True}
               and r["headers"]["Content-Type"] == "application/json" for r in graph.sent)


async def test_empty_conversation_is_not_reported_as_success():
    graph = FakeGraph([])
    with pytest.raises(ValueError, match="no messages"):
        await adapter_for(graph).modify_thread("o:GONE", "archive")
    assert graph.batches == []


@pytest.mark.parametrize("action,status,destination,moved", [
    # Only inbox messages leave on archive: sent mail stays where it is.
    ("archive", "archived", "archive", ["AAMk-in="]),
    ("unarchive", "unarchived", "inbox", ["AAMk-arch="]),
    ("trash", "trashed", "deleteditems", ["AAMk-in=", "AAMk-sent=", "AAMk-arch="]),
])
async def test_moves_select_messages_by_folder(action, status, destination, moved):
    graph = FakeGraph([
        {"id": "AAMk-in=", "parentFolderId": "F-INBOX"},
        {"id": "AAMk-sent=", "parentFolderId": "F-SENT"},
        {"id": "AAMk-arch=", "parentFolderId": "F-ARCHIVE"},
        {"id": "AAMk-bin=", "parentFolderId": "F-TRASH"},
    ])
    result = await adapter_for(graph).modify_thread("o:C", action)

    assert result["status"] == status
    assert [r["url"] for r in graph.sent] == [f"/me/messages/{m}/move" for m in moved]
    assert all(r["body"] == {"destinationId": destination} for r in graph.sent)


async def test_nothing_to_move_is_success_without_a_batch():
    graph = FakeGraph(messages(3, folder="F-ARCHIVE"))
    result = await adapter_for(graph).modify_thread("o:C", "archive")
    assert result["status"] == "archived"
    assert graph.batches == []


async def test_unread():
    graph = FakeGraph(messages(2))
    result = await adapter_for(graph).modify_thread("o:C", "unread")
    assert result["status"] == "marked_unread"
    assert all(r["body"] == {"isRead": False} for r in graph.sent)


async def test_label_and_unlabel_merge_each_messages_categories():
    graph = FakeGraph([{"id": "A", "categories": ["Red"]},
                       {"id": "B", "categories": ["ops"]}])
    result = await adapter_for(graph).modify_thread("o:C", "label", "ops")
    assert result == {"id": "o:C", "status": "labeled", "label": "ops"}
    assert [(r["url"], r["body"]) for r in graph.sent] == [
        ("/me/messages/A", {"categories": ["Red", "ops"]})]

    graph = FakeGraph([{"id": "A", "categories": ["Red", "ops"]}])
    result = await adapter_for(graph).modify_thread("o:C", "unlabel", "ops")
    assert result["status"] == "unlabeled"
    assert graph.sent[0]["body"] == {"categories": ["Red"]}


async def test_label_required_and_unknown_action_rejected():
    graph = FakeGraph(messages(1))
    with pytest.raises(ValueError, match="requires a label"):
        await adapter_for(graph).modify_thread("o:C", "label")
    with pytest.raises(ValueError, match="not supported at thread level"):
        await adapter_for(graph).modify_thread("o:C", "move")
    assert graph.batches == []


async def test_readonly_is_refused_before_any_request():
    graph = FakeGraph(messages(1))
    with pytest.raises(PermissionError, match="level='modify'"):
        await adapter_for(graph, level="readonly").modify_thread("o:C", "trash")
    assert graph.filters == [] and graph.batches == []


async def test_shared_mailbox_urls():
    graph = FakeGraph(messages(1))
    await adapter_for(graph, mailbox="team@example.org").modify_thread("o:C", "read")
    assert graph.sent[0]["url"] == "/users/team@example.org/messages/AAMk0="


async def test_hostile_conversation_id_stays_one_literal():
    graph = FakeGraph(messages(1))
    await adapter_for(graph).modify_thread("o:x' or conversationId ne '", "read")
    assert graph.filters == ["conversationId eq 'x'' or conversationId ne '''"]

    graph = FakeGraph(messages(1))
    with pytest.raises(ValueError, match="control character"):
        await adapter_for(graph).modify_thread("o:x\r\ny", "read")
    assert graph.filters == []


async def test_hostile_message_id_stays_one_path_segment():
    graph = FakeGraph([{"id": "a/../../users/x?y", "parentFolderId": "F-INBOX"}])
    await adapter_for(graph).modify_thread("o:C", "read")
    assert graph.sent[0]["url"] == "/me/messages/a%2F..%2F..%2Fusers%2Fx%3Fy"


async def test_partial_failure_raises_with_counts():
    graph = FakeGraph(messages(25))
    graph.sub_failures["/me/messages/AAMk3="] = [
        {"status": 404, "body": {"error": {"code": "ErrorItemNotFound"}}}]
    graph.sub_failures["/me/messages/AAMk22="] = [{"status": 403, "body": {}}]

    with pytest.raises(RuntimeError, match=r"2 of 25 messages failed.*ErrorItemNotFound.*23 succeeded"):
        await adapter_for(graph).modify_thread("o:C", "read")
    assert len(graph.sent) == 25  # one bad message does not stop the rest


async def test_missing_sub_response_counts_as_failure():
    graph = FakeGraph(messages(2))
    original = graph._batch

    def drop_one(request):
        response = original(request)
        return httpx.Response(200, json={"responses": response.json()["responses"][:1]})

    graph._batch = drop_one
    with pytest.raises(RuntimeError, match="1 of 2 messages failed"):
        await adapter_for(graph).modify_thread("o:C", "read")


async def test_whole_batch_error_counts_every_message_in_it():
    graph = FakeGraph(messages(21))
    graph.batch_failures = [httpx.Response(500, json={})]
    with pytest.raises(RuntimeError, match=r"20 of 21 messages failed.*HTTP 500.*1 succeeded"):
        await adapter_for(graph).modify_thread("o:C", "read")


async def test_batch_429_honours_retry_after(sleeps):
    graph = FakeGraph(messages(2))
    graph.batch_failures = [httpx.Response(429, headers={"Retry-After": "7"}, json={})]
    result = await adapter_for(graph).modify_thread("o:C", "read")
    assert result["status"] == "marked_read"
    assert sleeps == [7]
    assert [len(b) for b in graph.batches] == [2, 2]


async def test_throttled_sub_requests_alone_are_retried(sleeps):
    graph = FakeGraph(messages(4))
    graph.sub_failures["/me/messages/AAMk1="] = [{"status": 429, "headers": {"Retry-After": "3"}}]
    graph.sub_failures["/me/messages/AAMk2="] = [{"status": 429, "headers": {"retry-after": "9"}}]
    result = await adapter_for(graph).modify_thread("o:C", "read")
    assert result["status"] == "marked_read"
    assert sleeps == [9]
    assert [r["url"][-6:] for r in graph.batches[1]] == ["AAMk1=", "AAMk2="]


async def test_persistent_throttling_gives_up(sleeps):
    graph = FakeGraph(messages(1))
    graph.sub_failures["/me/messages/AAMk0="] = [{"status": 429}] * 20
    with pytest.raises(RuntimeError, match=r"1 of 1 messages failed.*HTTP 429"):
        await adapter_for(graph).modify_thread("o:C", "read")
    assert len(graph.batches) == o365._MAX_ATTEMPTS
    assert sleeps == [1, 2, 4]  # backoff when Graph names no delay


async def test_oversized_retry_after_is_not_slept(sleeps):
    graph = FakeGraph(messages(1))
    graph.batch_failures = [httpx.Response(429, headers={"Retry-After": "3600"}, json={})]
    with pytest.raises(RuntimeError, match="HTTP 429"):
        await adapter_for(graph).modify_thread("o:C", "read")
    assert sleeps == []


async def test_listing_the_conversation_retries_429(sleeps):
    graph = FakeGraph(messages(1))
    graph.list_failures = [httpx.Response(429, headers={"Retry-After": "2"}, json={})]
    await adapter_for(graph).modify_thread("o:C", "read")
    assert sleeps == [2]


async def test_off_origin_next_link_is_refused():
    def handler(request):
        return httpx.Response(200, json={
            "value": messages(1), "@odata.nextLink": "https://evil.example.com/steal"})

    adapter = O365Adapter(O365AdapterConfig(client_id="t", level="modify"), prefix="o")
    adapter._client = httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0", transport=httpx.MockTransport(handler))
    with pytest.raises(ValueError, match="off-origin"):
        await adapter.modify_thread("o:C", "read")


async def test_manage_command_routes_o365_threads(monkeypatch):
    from ts4k import commands

    graph = FakeGraph(messages(3))
    adapter = adapter_for(graph)
    adapter.connect = adapter.disconnect = lambda: _noop()
    monkeypatch.setattr(commands.sources, "get", lambda prefix: {"provider": "o365"})
    monkeypatch.setattr(commands, "_make_adapter", lambda prefix, cfg: adapter)
    monkeypatch.setattr(commands.cache, "get_message",
                        lambda mid, mailbox=None: {"thread_id": "o:CONV9"})

    out = await commands.manage_message("read", "o:AAMk0=", thread=True)

    assert out == "o:AAMk0=: marked_read"
    assert graph.filters == ["conversationId eq 'CONV9'"]


async def _noop():
    return None
