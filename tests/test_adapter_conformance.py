"""Adapter conformance matrix: every ``ProviderSpec``, every capability it claims.

The matrix comes from the registry and its capability flags at collection
time.  Upstreams are faked at the transport (httpx, googleapiclient chain,
MCP session, caldav objects), so the real adapter code runs.

A new provider needs one ``Harness`` subclass in ``HARNESSES``; a new public
adapter method needs a line in ``MUTATING`` or ``READS``.

Also here: the signature checks from ts4k#106.
"""

from __future__ import annotations

import ast
import base64
import copy
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ts4k import commands
from ts4k.adapters.base import BaseAdapter
from ts4k.core.format import (
    format_event_detail,
    format_events,
    format_listing,
    format_message,
    format_thread,
)
from ts4k.state import cache, filters, sources

SPECS = commands.all_specs()


def _specs(**flags):
    """Specs whose capability flags match, as pytest params."""
    return [
        pytest.param(s, id=s.name) for s in SPECS
        if all(getattr(s, name) == value for name, value in flags.items())
    ]


ALL = _specs()
MESSAGING = _specs(messaging=True)
CALENDAR = _specs(calendar=True)

PREFIX = "p"
OK = "ok"  # the healthy neighbour in isolation tests
NOW = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
PEOPLE = (("alice@acme.com", "alpha report"), ("bob@other.com", "beta report"))

# Errors an adapter may raise on purpose.  AttributeError, TypeError,
# KeyError and IndexError are crashes.
CLEAN = (ValueError, RuntimeError, httpx.HTTPError)

RAW_JUNK = (b"", b'{"value": [', b"<html>oops</html>", b"null", b'"text"')


def _z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


# ---------------------------------------------------------------------------
# Harnesses
# ---------------------------------------------------------------------------


class Harness:
    """One provider's fake upstream.

    ``data`` maps a response kind to its payload; fuzz tests mutate it.
    ``junk`` (raw bytes), when set, replaces every response.
    """

    cfg: dict = {}
    msg_id = f"{PREFIX}:m1"
    thread_id = f"{PREFIX}:t1"
    event_id = f"{PREFIX}:e1"
    paginates = False
    opaque_token = False   # token is only ever a query parameter
    email_senders = True   # `from` can carry the address a filter names

    def __init__(self, ts: str | None = None, people=PEOPLE, level: str | None = None):
        self.ts = ts or _z(NOW)
        self.end_ts = (datetime.fromisoformat(self.ts) + timedelta(hours=1)).isoformat()
        self.people = people
        self.level = level
        self.requests: list[str] = []
        self.writes: list[str] = []
        self.junk: bytes | None = None
        self.fail = False
        self.next_token: str | None = None
        self.data = self.build()

    def source_cfg(self) -> dict:
        cfg = dict(self.cfg)
        if self.level is not None:
            cfg["level"] = self.level
        return cfg

    def adapter(self, spec, prefix: str = PREFIX):
        return spec.factory(prefix, {"provider": spec.name, **self.source_cfg()})

    def build(self) -> dict:
        raise NotImplementedError

    def attach(self, adapter) -> None:
        raise NotImplementedError

    def _enter(self, request: str, *, write: bool = False) -> None:
        self.requests.append(request)
        if write:
            self.writes.append(request)
        if self.fail:
            raise RuntimeError("upstream down")


class HttpHarness(Harness):
    """Base for adapters that hold an ``httpx.AsyncClient`` in ``_client``."""

    base_url = "https://graph.microsoft.com/v1.0"

    def route(self, request: httpx.Request) -> str:
        raise NotImplementedError

    def handle(self, request: httpx.Request) -> httpx.Response:
        write = request.method not in ("GET", "PROPFIND", "REPORT")
        self._enter(f"{request.method} {request.url}", write=write)
        if self.junk is not None:
            return httpx.Response(200, content=self.junk)
        if write:
            return httpx.Response(200, json={"id": "w1"})
        payload = self.data[self.route(request)]
        return httpx.Response(200, content=json.dumps(payload).encode())

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, transport=httpx.MockTransport(self.handle)
        )

    def attach(self, adapter) -> None:
        adapter._client = self.client()


class O365Harness(HttpHarness):
    cfg = {"client_id": "cid", "email": "me@acme.com"}
    paginates = True

    def build(self):
        items = [
            {
                "id": f"m{i}", "conversationId": "t1", "subject": subject,
                "parentFolderId": "F1",
                "from": {"emailAddress": {"name": sender.split("@")[0], "address": sender}},
                "receivedDateTime": self.ts, "bodyPreview": subject,
                "body": {"contentType": "text", "content": subject},
                "toRecipients": [{"emailAddress": {"name": "Me", "address": "me@acme.com"}}],
                "ccRecipients": [{"emailAddress": {"name": "Cc", "address": "cc@acme.com"}}],
                "hasAttachments": False, "isRead": False, "internetMessageId": f"<m{i}@x>",
            }
            for i, (sender, subject) in enumerate(self.people, 1)
        ]
        return {
            "list": {"value": items},
            "message": copy.deepcopy(items[0]),
            "folders": {"value": [{"id": "F1", "displayName": "Inbox"}]},
            "folder": {"id": "F1", "displayName": "Inbox"},
        }

    def handle(self, request):
        params = request.url.params
        # What Graph itself answers 400 to.
        if "$search" in params and any(k in params for k in ("$filter", "$orderby", "$skip")):
            self.requests.append(f"{request.method} {request.url}")
            return httpx.Response(400, json={"error": "$search cannot combine"})
        if self.next_token and "$skiptoken" not in params and self.junk is None:
            self.data["list"]["@odata.nextLink"] = self.next_token
        return super().handle(request)

    def route(self, request):
        path = request.url.path
        if "mailFolders" in path:
            # /mailFolders/<name> is one folder (modify_thread looks it up).
            return "folders" if path.endswith("/mailFolders") or "/childFolders" in path else "folder"
        return "list" if path.endswith("/messages") else "message"


class GitHubHarness(HttpHarness):
    cfg = {"token": "ghp_x"}
    base_url = "https://api.github.com"
    msg_id = f"{PREFIX}:101"
    thread_id = f"{PREFIX}:o/r#1"
    paginates = True

    def build(self):
        url = "https://api.github.com/repos/o/r/issues/1"
        user = {"login": "octo"}
        notes = [
            {
                "id": str(100 + i), "reason": "mention", "unread": True,
                "updated_at": self.ts,
                "subject": {"title": subject, "url": url, "type": "Issue"},
                "repository": {"full_name": "o/r"},
            }
            for i, (_, subject) in enumerate(self.people, 1)
        ]
        hits = [
            {
                "url": f"https://api.github.com/repos/o/r/issues/{i}", "number": i,
                "title": subject, "user": user, "updated_at": self.ts, "body": subject,
                "state": "open",
            }
            for i, (_, subject) in enumerate(self.people, 1)
        ]
        issue = {
            "title": "alpha report", "body": "b", "user": user, "created_at": self.ts,
            "state": "open", "html_url": "https://github.com/o/r/pull/1", "comments": 2,
            "pull_request": {},
        }
        comments = [
            {"id": i, "user": user, "body": "c", "created_at": self.ts, "html_url": "h"}
            for i in (1, 2)
        ]
        reviews = [
            {"id": i, "user": user, "body": "", "state": "APPROVED", "submitted_at": self.ts}
            for i in (1, 2)
        ]
        return {
            "notifications": notes,
            "search": {"total_count": 2, "items": hits},
            "notification": copy.deepcopy(notes[0]),
            "issue": issue,
            "comments": comments,
            "reviews": reviews,
            "review_comments": copy.deepcopy(comments),
        }

    def handle(self, request):
        if self.next_token and self.junk is None:
            self.data["search"]["total_count"] = 1000
        return super().handle(request)

    def route(self, request):
        path = request.url.path
        if path == "/notifications":
            return "notifications"
        if path.startswith("/notifications/threads/"):
            return "notification"
        if path == "/search/issues":
            return "search"
        if path.endswith("/reviews"):
            return "reviews"
        if path.endswith("/pulls/1/comments"):
            return "review_comments"
        if path.endswith("/comments"):
            return "comments"
        return "issue"


class HttpSourceHarness(HttpHarness):
    cfg = {"url": "https://example.com/feed"}
    base_url = "https://example.com"
    thread_id = f"{PREFIX}:m1"  # each notification is its own thread

    def build(self):
        return {"poll": {"notifications": [
            {"id": f"m{i}", "source": sender, "subject": subject, "date": self.ts,
             "link": "https://example.com/x", "unread": True}
            for i, (sender, subject) in enumerate(self.people, 1)
        ], "meters": []}}

    def route(self, request):
        return "poll"


class O365CalHarness(HttpHarness):
    cfg = {"email": "me@acme.com", "client_id": "cid"}
    all_day = False

    def build(self):
        start = {"dateTime": self.ts, "timeZone": "UTC"}
        end = {"dateTime": self.end_ts, "timeZone": "UTC"}
        if self.all_day:
            start = {"dateTime": "2026-03-01T00:00:00.0000000", "timeZone": "UTC"}
            end = {"dateTime": "2026-03-02T00:00:00.0000000", "timeZone": "UTC"}
        events = [
            {
                "id": f"e{i}", "subject": f"event {i}", "isAllDay": self.all_day,
                "start": dict(start), "end": dict(end),
                "location": {"displayName": "Room"},
                "organizer": {"emailAddress": {"name": "O", "address": "o@acme.com"}},
                "responseStatus": {"response": "accepted"},
                "attendees": [{"emailAddress": {"name": "A", "address": "a@acme.com"},
                               "status": {"response": "accepted"}}],
                "seriesMasterId": "s1", "isCancelled": False,
                "body": {"content": "d"}, "onlineMeeting": {"joinUrl": "https://x"},
                "recurrence": {"pattern": {"type": "weekly", "interval": 2,
                                           "daysOfWeek": ["monday"]}},
                "createdDateTime": self.ts, "lastModifiedDateTime": self.ts,
            }
            for i in (1, 2)
        ]
        return {
            "events": {"value": events},
            "event": copy.deepcopy(events[0]),
            "calendars": {"value": [{"id": "c1", "name": "Cal"}, {"id": "c2", "name": "Two"}]},
            "settings": {"timeZone": "UTC"},
        }

    def route(self, request):
        path = request.url.path
        if path.endswith("/calendarView"):
            return "events"
        if path.endswith("/calendars"):
            return "calendars"
        if path.endswith("/mailboxSettings"):
            return "settings"
        return "event"


class _Chain:
    """``service.users().messages().list(**kw).execute()``, any depth."""

    def __init__(self, harness, path=(), kwargs=None):
        self._harness, self._path, self._kwargs = harness, path, kwargs or {}

    def __getattr__(self, name):
        return lambda **kwargs: _Chain(self._harness, (*self._path, name), kwargs)

    def execute(self):
        return self._harness.respond(".".join(self._path), self._kwargs)

    def close(self):
        pass

    def new_batch_http_request(self, callback):
        queued = []

        def run():
            for request, request_id in queued:
                callback(request_id, request.execute(), None)

        return SimpleNamespace(
            add=lambda request, request_id: queued.append((request, request_id)),
            execute=run,
        )


class GoogleHarness(Harness):
    def respond(self, path: str, kwargs: dict):
        verb = path.rsplit(".", 1)[-1]
        write = verb in ("modify", "trash", "create", "insert", "patch", "update", "delete")
        self._enter(f"{path} {kwargs}", write=write)
        if self.junk is not None:
            # googleapiclient raises a ValueError on an unreadable body.
            return json.loads(self.junk)
        if write:
            return self.written(path)
        return copy.deepcopy(self.route(path, kwargs))

    def written(self, path):
        return {"id": "w1"}

    def route(self, path, kwargs):
        raise NotImplementedError

    def attach(self, adapter):
        adapter._service = _Chain(self)


class GmailHarness(GoogleHarness):
    cfg = {"email": "me@acme.com"}
    paginates = True
    opaque_token = True

    def build(self):
        ms = str(int(datetime.fromisoformat(self.ts).timestamp() * 1000))
        messages = [
            {
                "id": f"m{i}", "threadId": "t1", "snippet": subject,
                "labelIds": ["INBOX", "UNREAD"], "internalDate": ms, "sizeEstimate": 900,
                "payload": {
                    "mimeType": "multipart/alternative",
                    "headers": [
                        {"name": "From", "value": f"X <{sender}>"},
                        {"name": "Subject", "value": subject},
                        {"name": "To", "value": "me@acme.com"},
                        {"name": "Message-ID", "value": f"<m{i}@x>"},
                    ],
                    "parts": [
                        {"mimeType": "text/plain", "filename": "", "headers": [],
                         "body": {"data": _b64(subject), "size": len(subject)}},
                        {"mimeType": "application/pdf", "filename": "a.pdf",
                         "headers": [], "body": {"attachmentId": "a1", "size": 5}},
                    ],
                },
            }
            for i, (sender, subject) in enumerate(self.people, 1)
        ]
        return {
            "list": {"messages": [{"id": m["id"]} for m in messages]},
            "messages": messages,
            "thread": {"id": "t1", "messages": copy.deepcopy(messages)},
            "labels": {"labels": [{"id": "L1", "name": "x", "type": "user"}]},
        }

    def route(self, path, kwargs):
        if path == "users.messages.list":
            if self.next_token:
                return {**self.data["list"], "nextPageToken": self.next_token}
            return self.data["list"]
        if path == "users.messages.get":
            messages = self.data["messages"]
            if not isinstance(messages, list) or not messages:
                return messages
            ids = [f"m{i}" for i in range(1, len(messages) + 1)]
            wanted = kwargs.get("id")
            return messages[ids.index(wanted)] if wanted in ids else messages[0]
        if path == "users.threads.get":
            return self.data["thread"]
        return self.data["labels"]


class GcalHarness(GoogleHarness):
    cfg = {"email": "me@acme.com", "calendar_id": "primary"}
    all_day = False

    def build(self):
        start, end = {"dateTime": self.ts}, {"dateTime": self.end_ts}
        if self.all_day:
            start, end = {"date": "2026-03-01"}, {"date": "2026-03-02"}
        events = [
            {
                "id": f"e{i}", "summary": f"event {i}", "status": "confirmed",
                "start": dict(start), "end": dict(end), "location": "Room",
                "organizer": {"email": "o@acme.com"},
                "attendees": [{"email": "me@acme.com", "self": True,
                               "displayName": "Me", "responseStatus": "accepted"}],
                "recurringEventId": "s1", "recurrence": ["RRULE:FREQ=WEEKLY"],
                "description": "d", "created": self.ts, "updated": self.ts,
                "conferenceData": {"entryPoints": [
                    {"entryPointType": "video", "uri": "https://x"}]},
            }
            for i in (1, 2)
        ]
        calendars = [{"id": f"c{i}", "summary": "Cal", "accessRole": "owner",
                      "timeZone": "UTC"} for i in (1, 2)]
        return {
            "events": {"items": events},
            "event": copy.deepcopy(events[0]),
            "calendars": {"items": calendars},
        }

    def written(self, path):
        return copy.deepcopy(self.data["event"])

    def route(self, path, kwargs):
        return self.data[{"events.list": "events", "events.get": "event",
                          "calendarList.list": "calendars"}[path]]


class WhatsAppHarness(Harness):
    cfg: dict = {}
    thread_id = Harness.msg_id  # message context is anchored to a message

    def build(self):
        jid = "34600000000@s.whatsapp.net"
        messages = [
            {
                "id": f"m{i}", "timestamp": self.ts, "sender_jid": jid,
                "sender_name": sender, "chat_name": sender, "chat_jid": jid,
                "content": subject, "is_from_me": False, "media_type": "image",
            }
            for i, (sender, subject) in enumerate(self.people, 1)
        ]
        chats = [
            {"jid": f"3460000000{i}@s.whatsapp.net", "name": sender,
             "last_message_time": self.ts, "last_message": subject}
            for i, (sender, subject) in enumerate(self.people, 1)
        ]
        return {
            "list_messages": messages,
            "list_chats": chats,
            "get_message_context": [
                {"message": copy.deepcopy(messages[0]), "before": [],
                 "after": [copy.deepcopy(messages[1])]}
            ],
            "get_chat": {"name": "Alice"},
            "download_media": [{"success": False, "message": "gone", "file_path": None}],
        }

    def attach(self, adapter):
        harness = self

        async def call_tool(name, arguments):
            harness._enter(f"{name} {arguments}")
            if harness.junk is not None:
                text = harness.junk.decode()
            else:
                payload = harness.data[name]
                items = payload if isinstance(payload, list) else [payload]
                text = "\n".join(json.dumps(item) for item in items)
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])

        async def post_send(payload):
            harness._enter(f"send {payload}", write=True)
            return {"success": True, "id": "w1"}

        async def api_get(path, **params):
            harness._enter(path)
            if path == "/api/health":
                return httpx.Response(204)
            assert path == "/api/direct-history"
            return httpx.Response(200, json={"jid": params["jid"], "own_messages": 5})

        adapter._session = SimpleNamespace(call_tool=call_tool)
        adapter._api_get = api_get
        adapter._post_send = post_send


class _Address(str):
    def __new__(cls, value):
        self = super().__new__(cls, value)
        self.params = {"PARTSTAT": "ACCEPTED", "CN": "Me"}
        return self


class _Component(dict):
    """The slice of ``icalendar``'s component the adapter edits."""

    def add(self, key, value):
        self[key] = SimpleNamespace(dt=value) if key.startswith("DT") else value


def _component(spec):
    """Fake VEVENT from a plain dict; anything else is passed through."""
    if not isinstance(spec, dict):
        return spec
    out = _Component()
    for key, value in spec.items():
        if value is None:
            continue
        if key in ("DTSTART", "DTEND", "CREATED", "LAST-MODIFIED"):
            if isinstance(value, str):
                try:
                    value = (datetime.fromisoformat(value) if "T" in value
                             else datetime.fromisoformat(value).date())
                except ValueError:
                    pass
            value = SimpleNamespace(dt=value)
        elif key == "ATTENDEE" and isinstance(value, str):
            value = _Address(value)
        out[key] = value
    return out


class CaldavHarness(Harness):
    cfg = {"email": "me@icloud.com", "calendar_id": "https://dav.example/cal/"}
    all_day = False

    def build(self):
        start, end = self.ts, self.end_ts
        if self.all_day:
            start, end = "2026-03-01", "2026-03-02"
        events = [
            {
                "UID": f"e{i}", "SUMMARY": f"event {i}", "DTSTART": start, "DTEND": end,
                "LOCATION": "Room", "ORGANIZER": "mailto:o@acme.com",
                "ATTENDEE": "mailto:me@icloud.com", "DESCRIPTION": "d",
                "CREATED": self.ts, "LAST-MODIFIED": self.ts, "STATUS": "CONFIRMED",
            }
            for i in (1, 2)
        ]
        return {"events": events, "event": copy.deepcopy(events[0])}

    def _resource(self, key=None, spec=None):
        harness = self

        class Resource:
            @property
            def icalendar_component(self):
                if harness.junk is not None:
                    raise ValueError("unreadable ICS")
                return _component(harness.data[key] if key else spec)

            def save(self):
                harness._enter("save", write=True)

            def __getattr__(self, name):
                if name.endswith("_invite"):
                    return lambda: harness._enter(name, write=True)
                raise AttributeError(name)

        return Resource()

    def attach(self, adapter):
        harness = self

        def search(**kwargs):
            harness._enter("search")
            events = harness.data["events"]
            if not isinstance(events, list):
                events = [events]
            return [harness._resource(spec=spec) for spec in events]

        def by_url(url):
            harness._enter(f"get {url}")
            return harness._resource("event")

        def save_event(ics):
            harness._enter("save_event", write=True)
            return harness._resource("event")

        calendar = SimpleNamespace(
            url="https://dav.example/cal/", name="Cal", search=search,
            event_by_url=by_url, event_by_uid=by_url, save_event=save_event,
            get_supported_components=lambda: ["VEVENT"],
        )

        def calendars():
            harness._enter("calendars")
            if harness.junk is not None:
                raise ValueError("unreadable multistatus")
            return [calendar]

        adapter._principal = SimpleNamespace(calendars=calendars)


_VCARD = "BEGIN:VCARD\nFN:Alice A\nTEL:+34 600 000 000\nEMAIL:alice@acme.com\nEND:VCARD\n"


class CarddavHarness(HttpHarness):
    cfg = {"email": "me@icloud.com", "server_url": "https://dav.example"}
    base_url = "https://dav.example"

    def build(self):
        ns = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"'
        cards = "".join(
            f"<d:response><c:address-data>{_VCARD}</c:address-data></d:response>"
            for _ in (1, 2)
        )
        return {
            "principal": f"<d:multistatus {ns}><d:current-user-principal><d:href>/p/"
                         "</d:href></d:current-user-principal></d:multistatus>",
            "home": f"<d:multistatus {ns}><c:addressbook-home-set><d:href>/h/"
                    "</d:href></c:addressbook-home-set></d:multistatus>",
            "books": f"<d:multistatus {ns}><d:response><d:href>/h/b/</d:href>"
                     "<c:addressbook/></d:response></d:multistatus>",
            "cards": f"<d:multistatus {ns}>{cards}</d:multistatus>",
        }

    def handle(self, request):
        self._enter(f"{request.method} {request.url}",
                    write=request.method not in ("PROPFIND", "REPORT"))
        if self.junk is not None:
            return httpx.Response(207, content=self.junk)
        path = request.url.path
        if request.method == "REPORT":
            key = "cards"
        else:
            key = {"/p/": "home", "/h/": "books"}.get(path, "principal")
        value = self.data[key]
        text = value if isinstance(value, str) else json.dumps(value)
        return httpx.Response(207, content=text.encode())


HARNESSES: dict[str, type[Harness]] = {
    "gmail": GmailHarness,
    "whatsapp": WhatsAppHarness,
    "o365": O365Harness,
    "github": GitHubHarness,
    "http": HttpSourceHarness,
    "gcal": GcalHarness,
    "o365cal": O365CalHarness,
    "caldav": CaldavHarness,
    "carddav": CarddavHarness,
}


def _harness(spec, **kwargs) -> Harness:
    assert spec.name in HARNESSES, f"add a Harness for provider {spec.name!r}"
    return HARNESSES[spec.name](**kwargs)


def _live(spec, harness: Harness):
    adapter = harness.adapter(spec)
    harness.attach(adapter)
    return adapter


@pytest.fixture
def env(ts4k_config, monkeypatch):
    """Isolated config, a non-UTC display zone, and a way to register sources."""
    monkeypatch.setenv("TS4K_TIMEZONE", "Asia/Kolkata")
    wired: dict[str, Harness] = {}

    async def connect(self):
        harness = wired[self.source_prefix]
        if harness.fail:
            raise RuntimeError("cannot connect")
        harness.attach(self)

    async def disconnect(self):
        return None

    for spec in SPECS:
        if hasattr(spec.adapter_class, "source_prefix"):
            monkeypatch.setattr(spec.adapter_class, "connect", connect)
            monkeypatch.setattr(spec.adapter_class, "disconnect", disconnect)

    def add(spec, harness: Harness, prefix: str = PREFIX) -> Harness:
        wired[prefix] = harness
        sources.add(prefix, provider=spec.name, **harness.source_cfg())
        return harness

    return add


def test_every_spec_has_a_harness():
    assert set(HARNESSES) == {s.name for s in SPECS}


# ---------------------------------------------------------------------------
# Signatures (ts4k#106)
# ---------------------------------------------------------------------------

# The kwargs the dispatcher actually passes to each method.
DISPATCHED_KWARGS = {
    "whatsnew": {"since": None, "sender": None, "domain": None, "count": 200},
    "list_messages": {
        "query": None, "count": 20, "page_token": None, "sender": None, "domain": None,
    },
}

_BASE_ADAPTERS = [
    pytest.param(s.adapter_class, id=s.name)
    for s in SPECS if issubclass(s.adapter_class, BaseAdapter)
]


@pytest.mark.parametrize("adapter_cls", _BASE_ADAPTERS)
@pytest.mark.parametrize("method_name", sorted(DISPATCHED_KWARGS))
def test_signature_accepts_dispatched_kwargs(adapter_cls, method_name):
    sig = inspect.signature(getattr(adapter_cls, method_name))
    sig.bind(object(), **DISPATCHED_KWARGS[method_name])
    base = inspect.signature(getattr(BaseAdapter, method_name)).parameters
    assert not [name for name in base if name not in sig.parameters]


# ---------------------------------------------------------------------------
# Operations and result shapes
# ---------------------------------------------------------------------------

_WINDOW = ("2020-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00")


def _operations(spec, h: Harness) -> dict:
    """Every read operation the spec's flags claim: name -> (call, kind)."""
    ops: dict = {}
    if spec.messaging:
        ops["whatsnew"] = (lambda a: a.whatsnew(), "headers")
        ops["list_messages"] = (lambda a: a.list_messages(), "headers")
        ops["search"] = (lambda a: a.list_messages(query="report"), "headers")
        ops["read_message"] = (lambda a: a.read_message(h.msg_id), "message")
        ops["read_thread"] = (lambda a: a.read_thread(h.thread_id), "thread")
        if spec.name == "github":
            ops["read_issue"] = (lambda a: a.read_message(h.thread_id), "message")
            ops["read_comment"] = (
                lambda a: a.read_message(f"{PREFIX}:o/r/comments/1"), "message")
            ops["read_review"] = (
                lambda a: a.read_message(f"{PREFIX}:o/r/pulls/1/reviews/1"), "message")
    if spec.calendar:
        ops["list_events"] = (lambda a: a.list_events(*_WINDOW), "events")
        ops["read_event"] = (lambda a: a.read_event(h.event_id), "event")
        ops["list_calendars"] = (lambda a: a.list_calendars(), "calendars")
    if spec.contacts:
        ops["list_contacts"] = (lambda a: a.list_contacts(), "contacts")
    if spec.media:
        ops["download_media"] = (lambda a: a.download_media(h.msg_id), "media")
    return ops


def _check_message(msg: dict) -> None:
    assert isinstance(msg, dict), msg
    prefix, _, raw = msg["id"].partition(":")
    assert prefix == PREFIX and raw, msg["id"]
    for key in ("thread_id", "from", "to", "cc", "subject", "date", "snippet", "body"):
        assert isinstance(msg.get(key, ""), str), (key, msg.get(key))


def _check_event(event: dict) -> None:
    assert event["id"].startswith(f"{PREFIX}:")
    for key in ("title", "start", "end", "location", "organizer", "description"):
        assert isinstance(event.get(key, ""), str), (key, event.get(key))
    for attendee in event.get("attendees", []):
        assert all(isinstance(v, str) for v in attendee.values()), attendee


def _check(kind: str, result) -> None:
    """The result is well formed and survives the output pipeline."""
    if kind == "headers":
        for msg in result:
            _check_message(msg)
        rows = [commands._normalize_message(m) for m in result]
        for fmt in ("pipe", "json", "xml"):
            format_listing(rows, fmt=fmt)
    elif kind == "message":
        _check_message(result)
        format_message(commands._normalize_message(result))
    elif kind == "thread":
        for msg in result["messages"]:
            _check_message(msg)
        format_thread(commands._normalize_thread(result))
    elif kind == "events":
        for event in result:
            _check_event(event)
        format_events(result)
    elif kind == "event":
        _check_event(result)
        format_event_detail(result)
    elif kind == "calendars":
        assert all(isinstance(c["id"], str) and c["id"] for c in result)
    elif kind == "contacts":
        for record in result:
            assert isinstance(record["display_name"], str)
    elif kind == "media":
        assert isinstance(result.get("success"), bool)


# ---------------------------------------------------------------------------
# Resilience to malformed upstream payloads
# ---------------------------------------------------------------------------

_DELETE = object()
_JUNK_VALUES = (None, 5, "x", [], {}, True)


def _mutations(node, path=()):
    """Every node replaced by junk, and every dict key / list item removed."""
    for junk in _JUNK_VALUES:
        yield path, junk
    items = (node.items() if isinstance(node, dict)
             else enumerate(node) if isinstance(node, list) else ())
    for key, child in items:
        yield (*path, key), _DELETE
        yield from _mutations(child, (*path, key))


def _mutated(data: dict, path, value) -> dict:
    out = copy.deepcopy(data)
    node = out
    for key in path[:-1]:
        node = node[key]
    if value is _DELETE:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return out


async def _outcome(call, adapter, kind) -> str | None:
    """None when handled cleanly, else a description of the crash."""
    try:
        _check(kind, await call(adapter))
    except CLEAN:
        return None
    except Exception as exc:  # AssertionError included: a malformed result
        return f"{type(exc).__name__}: {str(exc)[:120]}"
    return None


@pytest.mark.parametrize("spec", ALL)
async def test_good_payloads_round_trip(spec, env):
    """The fixtures the fuzzer mutates must themselves work."""
    harness = _harness(spec)
    adapter = _live(spec, harness)
    for name, (call, kind) in _operations(spec, harness).items():
        result = await call(adapter)
        _check(kind, result)
        if kind in ("headers", "events"):
            # GitHub's and calendar stubs aside, there is something to check.
            assert result, name
        if kind == "thread":
            assert result["messages"], name
        if kind in ("calendars", "contacts"):
            assert result, name


@pytest.mark.parametrize("spec", ALL)
async def test_malformed_payloads_never_crash(spec, env):
    base = _harness(spec)
    failures: list[str] = []
    for name, (call, kind) in _operations(spec, base).items():
        # Which payloads does this operation read?
        probe = _harness(spec)
        used: list[str] = []

        class Spy(dict):
            def __getitem__(self, key):
                used.append(key)
                return super().__getitem__(key)

        probe.data = Spy(probe.data)
        await _outcome(call, _live(spec, probe), kind)

        for key in dict.fromkeys(used):
            for path, value in _mutations(base.data[key], (key,)):
                harness = _harness(spec)
                harness.data = _mutated(harness.data, path, value)
                crash = await _outcome(call, _live(spec, harness), kind)
                if crash:
                    shown = "<deleted>" if value is _DELETE else repr(value)
                    failures.append(f"{name} {'.'.join(map(str, path))}={shown} -> {crash}")

        for junk in RAW_JUNK:
            harness = _harness(spec)
            harness.junk = junk
            crash = await _outcome(call, _live(spec, harness), kind)
            if crash:
                failures.append(f"{name} body={junk!r} -> {crash}")

    assert not failures, f"{len(failures)} crashes:\n" + "\n".join(failures[:40])


@pytest.mark.parametrize("spec", MESSAGING)
async def test_one_bad_item_does_not_hide_the_good_one(spec, env):
    """A listing with a broken second item keeps the first, or errors cleanly."""
    base = _harness(spec)
    list_keys = {"gmail": "messages", "whatsapp": "list_messages", "o365": "list",
                 "github": "notifications", "http": "poll"}
    key = list_keys[spec.name]
    root = (key,)
    if spec.name == "o365":
        root = (key, "value")
    elif spec.name == "http":
        root = (key, "notifications")
    node = base.data
    for part in root:
        node = node[part]
    good_id = f"{PREFIX}:{node[0]['id']}"

    lost = []
    for junk in _JUNK_VALUES:
        harness = _harness(spec)
        harness.data = _mutated(harness.data, (*root, 1), junk)
        try:
            rows = await _live(spec, harness).whatsnew()
        except CLEAN:
            continue
        if good_id not in [r["id"] for r in rows]:
            lost.append(repr(junk))
    assert not lost, f"good item lost when its neighbour is {lost}"


# ---------------------------------------------------------------------------
# UTC invariant
# ---------------------------------------------------------------------------

_TIME_KEYS = ("date", "start", "end", "created", "updated")


def _timestamps(result):
    if isinstance(result, list):
        for item in result:
            yield from _timestamps(item)
    elif isinstance(result, dict):
        for key, value in result.items():
            if key in _TIME_KEYS and value:
                yield key, value
            else:
                yield from _timestamps(value)


@pytest.mark.parametrize("spec", ALL)
async def test_timestamps_are_utc(spec, env):
    """Offset upstream times come out as the same instant in UTC."""
    local = NOW.astimezone(timezone(timedelta(hours=-7))).isoformat()
    harness = _harness(spec, ts=local)
    adapter = _live(spec, harness)
    seen = 0
    for name, (call, kind) in _operations(spec, harness).items():
        for key, value in _timestamps(await call(adapter)):
            parsed = datetime.fromisoformat(value)
            assert parsed.utcoffset() == timedelta(0), (name, key, value)
            assert parsed in (NOW, NOW + timedelta(hours=1)), (name, key, value)
            seen += 1
    assert seen or spec.contacts, "no timestamp checked"


@pytest.mark.parametrize("spec", CALENDAR)
async def test_all_day_events_stay_bare_dates(spec, env):
    harness = _harness(spec)
    harness.all_day = True
    harness.data = harness.build()
    adapter = _live(spec, harness)
    events = await adapter.list_events(*_WINDOW)
    events.append(await adapter.read_event(harness.event_id))
    for event in events:
        assert (event["start"], event["end"]) == ("2026-03-01", "2026-03-02")


@pytest.mark.parametrize("spec", ALL)
def test_adapter_never_converts_to_local_time(spec):
    """Local time belongs to ``core/format.py``; adapters stay in UTC."""
    source = Path(inspect.getfile(spec.adapter_class)).read_text(encoding="utf-8")
    offences = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name) and node.id in ("display_tzinfo", "system_tzinfo"):
            offences.append(f"line {node.lineno}: {node.id}")
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name, args = node.func.attr, len(node.args) + len(node.keywords)
        if (
            (name in ("astimezone", "now") and args == 0)
            or (name == "fromtimestamp" and args < 2)
            or name in ("today", "utcnow", "utcfromtimestamp", "localtime")
        ):
            offences.append(f"line {node.lineno}: {name}()")
    assert not offences


# ---------------------------------------------------------------------------
# AccessLevel gating
# ---------------------------------------------------------------------------

LEVELS = ("readonly", "modify", "draft", "send")
_TIMES = ("2026-03-01T10:00:00", "2026-03-01T11:00:00")

# operation -> (required level, method, call)
MUTATING = {
    **{
        name: ("modify", name, lambda a, h, name=name: getattr(a, name)(h.msg_id))
        for name in ("archive_message", "unarchive_message", "mark_read",
                     "mark_unread", "trash_message")
    },
    "label_message": ("modify", "label_message", lambda a, h: a.label_message(h.msg_id, "x")),
    "unlabel_message": ("modify", "unlabel_message", lambda a, h: a.unlabel_message(h.msg_id, "x")),
    "move_to_folder": ("modify", "move_to_folder", lambda a, h: a.move_to_folder(h.msg_id, "Inbox")),
    "modify_thread": ("modify", "modify_thread", lambda a, h: a.modify_thread(h.thread_id, "archive")),
    "list_labels": ("modify", "list_labels", lambda a, h: a.list_labels()),
    "create_label": ("modify", "create_label", lambda a, h: a.create_label("new")),
    "create_draft": ("draft", "create_draft", lambda a, h: a.create_draft("a@b.com", "s", "b")),
    "create_event": ("draft", "create_event", lambda a, h: a.create_event("t", *_TIMES)),
    "create_event+attendees": (
        "send", "create_event",
        lambda a, h: a.create_event("t", *_TIMES, attendees=["a@b.com"])),
    "update_event": ("modify", "update_event", lambda a, h: a.update_event(h.event_id, title="x")),
    "rsvp": ("modify", "rsvp", lambda a, h: a.rsvp(h.event_id, "accepted")),
    "send_text": ("send", "send_text", lambda a, h: a.send_text("34600000000", "hi")),
}

# Public coroutines that change nothing upstream.
READS = {
    "connect", "disconnect", "whatsnew", "list_messages", "read_message", "read_thread",
    "download_media", "mailbox_stats", "list_events", "read_event", "list_calendars",
    "list_contacts", "discover_mailboxes", "require_connected", "message_pages", "check_recipient",
}


def _implements(cls: type, method: str) -> bool:
    impl = getattr(cls, method, None)
    return impl is not None and getattr(BaseAdapter, method, None) is not impl


@pytest.mark.parametrize("spec", ALL)
def test_every_public_method_is_classified(spec):
    """An unclassified method is one the gating matrix cannot see."""
    public = {
        name for name, _ in inspect.getmembers(spec.adapter_class, inspect.iscoroutinefunction)
        if not name.startswith("_")
    }
    unknown = public - READS - {method for _, method, _ in MUTATING.values()}
    assert not unknown, f"classify {sorted(unknown)} in MUTATING or READS"


_GATED = [
    pytest.param(spec, op, id=f"{spec.name}-{op}")
    for spec in SPECS
    for op, (_, method, _) in MUTATING.items()
    if _implements(spec.adapter_class, method)
]


def _writer_harness(spec, level: str | None) -> Harness:
    return _harness(spec, level=level)


@pytest.mark.parametrize("spec,op", _GATED)
async def test_refused_below_required_level(spec, op, env):
    required, _, call = MUTATING[op]
    for level in (None, *LEVELS[: LEVELS.index(required)]):
        harness = _writer_harness(spec, level)
        with pytest.raises(PermissionError):
            await call(_live(spec, harness), harness)
        assert harness.writes == [], f"level={level} wrote upstream"


@pytest.mark.parametrize("spec,op", _GATED)
async def test_unknown_level_is_refused(spec, op, env):
    _, _, call = MUTATING[op]
    harness = _writer_harness(spec, "admin")
    with pytest.raises((PermissionError, KeyError, ValueError)):
        await call(_live(spec, harness), harness)
    assert harness.writes == []


@pytest.mark.parametrize("spec,op", _GATED)
async def test_allowed_at_required_level(spec, op, env):
    """Control for the two tests above: the same call gets through."""
    required, method, call = MUTATING[op]
    harness = _writer_harness(spec, required)
    try:
        await call(_live(spec, harness), harness)
    except CLEAN:
        return
    if method != "list_labels":
        assert harness.writes, "write not seen by the recorder"


# ---------------------------------------------------------------------------
# Pagination tokens
# ---------------------------------------------------------------------------

_O365_PAGE_2 = "https://graph.microsoft.com/v1.0/me/messages?$skiptoken=abc"
_NEXT = {"gmail": "07654321", "o365": _O365_PAGE_2, "github": "2"}
_FOREIGN_TOKENS = (
    "garbage",
    "-1",
    "../../x",
    "https://evil.example/v1.0/me/messages?$skiptoken=abc",
    "http://graph.microsoft.com/v1.0/me/messages?$skiptoken=abc",
    "https://graph.microsoft.com/v1.0/users/other@acme.com/messages",
    "²",
)


@pytest.mark.parametrize("spec", MESSAGING)
async def test_page_token_round_trip(spec, env):
    harness = _harness(spec)
    harness.next_token = _NEXT.get(spec.name)
    adapter = _live(spec, harness)
    query = "report" if spec.name == "github" else None
    page = await adapter.list_messages(query=query)

    if not harness.paginates:
        assert "_next_page_token" not in page[-1]
        return

    token = page[-1]["_next_page_token"]
    harness.requests.clear()
    await adapter.list_messages(query=query, page_token=token)
    sent = httpx.URL(harness.requests[0].split(" ", 1)[1]) if spec.name != "gmail" else None
    if spec.name == "gmail":
        assert f"'pageToken': '{token}'" in harness.requests[0]
    elif spec.name == "o365":
        assert sent == httpx.URL(token)
    else:
        assert sent.params["page"] == token


@pytest.mark.parametrize("spec", MESSAGING)
async def test_foreign_page_token_is_not_followed(spec, env):
    for token in _FOREIGN_TOKENS:
        harness = _harness(spec)
        adapter = _live(spec, harness)
        query = "report" if spec.name == "github" else None
        if harness.opaque_token:
            await adapter.list_messages(query=query, page_token=token)
            assert f"'pageToken': {token!r}" in harness.requests[0]
            continue
        with pytest.raises(ValueError):
            await adapter.list_messages(query=query, page_token=token)
        assert harness.requests == [], token


async def test_page_with_next_link_but_no_items(env):
    """Graph can answer an empty page that still points further on."""
    spec = commands.get_spec("o365")
    harness = _harness(spec)
    harness.data["list"] = {"value": [], "@odata.nextLink": _O365_PAGE_2}
    assert await _live(spec, harness).list_messages() == []


# ---------------------------------------------------------------------------
# Filter stacking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("since", [None, "30d"], ids=["listing", "since"])
@pytest.mark.parametrize("spec", MESSAGING)
async def test_filters_stack(spec, since, env):
    harness = env(spec, _harness(spec))
    for kwargs in (
        {"sender": "alice@acme.com"},
        {"domain": "acme.com"},
        {"sender": "alice@acme.com", "domain": "acme.com"},
    ):
        result = await commands.list_messages(source=PREFIX, since=since, **kwargs)
        assert "bob@other.com" not in result.output, kwargs
        if harness.email_senders and spec.name != "github":
            assert "alice@acme.com" in result.output, (kwargs, result.error)

    filters.add_sender("bob@other.com")
    result = await commands.list_messages(source=PREFIX, since=since, filter=True)
    assert "bob@other.com" not in result.output


async def test_listing_sender_matches_display_name(env):
    """Gmail matches a sender by display name server-side; the client-side
    backstop must not then drop the row for not matching the bare address."""
    spec = commands.get_spec("gmail")
    env(spec, _harness(spec))  # every From is "X <address>"
    result = await commands.list_messages(source=PREFIX, sender="x")
    assert "alice@acme.com" in result.output, result.error


@pytest.mark.parametrize("spec", MESSAGING)
async def test_query_and_sender_both_reach_upstream_or_are_applied(spec, env):
    harness = env(spec, _harness(spec))
    result = await commands.list_messages(
        source=PREFIX, query="alpha", sender="alice@acme.com", since="30d"
    )
    assert "bob@other.com" not in result.output
    if spec.name in ("gmail", "o365"):
        sent = " ".join(str(r) for r in harness.requests)
        assert "alice" in sent
    if spec.name == "gmail":
        assert "alpha" in sent


# ---------------------------------------------------------------------------
# Error isolation
# ---------------------------------------------------------------------------


def _healthy_messages(env) -> None:
    env(commands.get_spec("http"),
        HttpSourceHarness(people=(("healthy@ok.example", "HEALTHY"),)), OK)


def _broken(spec, mode: str) -> Harness:
    harness = _harness(spec, level="bogus" if mode == "config" else None)
    if mode == "down":
        harness.fail = True
    elif mode == "junk":
        harness.junk = b'{"value": ['
    return harness


@pytest.mark.parametrize("mode", ["down", "junk", "config"])
@pytest.mark.parametrize("spec", MESSAGING)
async def test_failing_message_source_keeps_the_others(spec, mode, env):
    _healthy_messages(env)
    env(spec, _broken(spec, mode))
    for call in (
        commands.list_messages(),
        commands.list_messages(since="30d"),
        commands.whatsnew("key"),
    ):
        result = await call
        assert "HEALTHY" in result.output, result.error


@pytest.mark.parametrize("mode", ["down", "junk", "config"])
@pytest.mark.parametrize("spec", CALENDAR)
async def test_failing_calendar_source_keeps_the_others(spec, mode, env):
    healthy = GcalHarness()
    for event in healthy.data["events"]["items"]:
        event["summary"] = "HEALTHY"
    env(commands.get_spec("gcal"), healthy, OK)
    env(spec, _broken(spec, mode))
    events = await commands._cal_fetch_events(None, *_WINDOW)
    assert "HEALTHY" in [e["title"] for e in events]


@pytest.mark.parametrize("mode", ["down", "config"])
@pytest.mark.parametrize("spec", _specs(manage=True))
async def test_failing_source_in_a_batch_keeps_the_others(spec, mode, env):
    env(commands.get_spec("gmail"), GmailHarness(level="modify"), OK)
    env(spec, _broken(spec, mode))
    out = await commands.manage_message("read", f"{PREFIX}:1,{OK}:m1")
    assert f"{OK}:m1: marked_read" in out


# ---------------------------------------------------------------------------
# Capability honesty: a False flag is a clean refusal
# ---------------------------------------------------------------------------

_ACTIONS = {
    "archive": "archive_message", "unarchive": "unarchive_message",
    "label": "label_message", "unlabel": "unlabel_message", "read": "mark_read",
    "unread": "mark_unread", "trash": "trash_message", "move": "move_to_folder",
    "list-labels": "list_labels",
}
_CRASH_TEXT = ("has no attribute", "object is not", "unexpected keyword")


@pytest.mark.parametrize("spec", ALL)
async def test_unsupported_manage_actions_are_refused(spec, env):
    harness = env(spec, _harness(spec, level="draft"))
    for action, method in _ACTIONS.items():
        out = await commands.manage_message(
            action, harness.msg_id, label="x", folder="Inbox"
        )
        assert not any(text in out for text in _CRASH_TEXT), out
        if not _implements(spec.adapter_class, method):
            assert "rror" in out, (action, out)
    if not spec.thread_ops:
        harness.writes.clear()
        out = await commands.manage_message("archive", harness.msg_id, thread=True)
        assert "error" in out and not harness.writes, out


@pytest.mark.parametrize("spec", _specs(draft=False))
async def test_draft_is_refused(spec, env):
    env(spec, _harness(spec, level="draft"))
    out = await commands.create_draft(PREFIX, "a@b.com", "s", "b")
    assert out.startswith("Error") and not any(t in out for t in _CRASH_TEXT)


@pytest.mark.parametrize("spec", _specs(media=False))
async def test_media_is_refused(spec, env):
    harness = env(spec, _harness(spec))
    result = await commands.get_media(harness.msg_id)
    assert result.error and not any(t in result.error for t in _CRASH_TEXT)


@pytest.mark.parametrize("spec", _specs(messaging=False))
async def test_message_commands_are_refused(spec, env):
    harness = env(spec, _harness(spec))
    for result in (
        await commands.get_message(harness.msg_id),
        await commands.get_thread(harness.msg_id),
        await commands.list_messages(source=PREFIX),
        await commands.list_messages(source=PREFIX, since="1d"),
        await commands.whatsnew("key", source=PREFIX),
    ):
        assert result.error
    assert not harness.requests


@pytest.mark.parametrize("spec", _specs(calendar=False))
async def test_calendar_commands_are_refused(spec, env):
    harness = env(spec, _harness(spec, level="send"))
    for out in (
        await commands.cal_event(f"{PREFIX}:e1", None, "pipe"),
        await commands.cal_create(PREFIX, "t", *_TIMES, None, None, None),
        await commands.cal_update(f"{PREFIX}:e1", None, title="x"),
        await commands.cal_rsvp(f"{PREFIX}:e1", None, "accepted"),
    ):
        assert out.startswith("Error"), out
    assert not harness.requests


@pytest.mark.parametrize("spec", _specs(contacts=False))
async def test_contact_sync_is_refused(spec, env):
    env(spec, _harness(spec))
    assert (await commands.sync_contacts(source=PREFIX)).startswith("Error")


@pytest.mark.parametrize("spec", [p for p in ALL if p.id != "whatsapp"])
async def test_send_is_refused(spec, env):
    harness = env(spec, _harness(spec, level="send"))
    out = await commands.send_message(PREFIX, "hi", to="34600000000")
    assert out.startswith("Error") and not harness.writes


@pytest.mark.parametrize("spec", _specs(cacheable=False))
async def test_uncacheable_provider_writes_no_cache(spec, env):
    env(spec, _harness(spec))
    await commands.list_messages(source=PREFIX)
    assert cache.count() == 0
    assert (await commands.preload(PREFIX)).startswith("Error")
