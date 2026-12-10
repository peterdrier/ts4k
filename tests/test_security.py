"""Security tests: injection, traversal, secret files, HTTP MCP auth, ref isolation.

Every attack here is defensive: the payloads are fed through ts4k's own
sanitizers and adapter call sites (with mocked HTTP clients — nothing
leaves the process) to prove each one stays a single literal value.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote

import httpx
import pytest

from ts4k.core.safe import (
    ensure_same_origin,
    escape_kql,
    escape_odata_string,
    odata_datetime,
    quote_path_segment,
    safe_child_path,
    search_term,
)
from ts4k.state._io import write_secret_atomic

# ---------------------------------------------------------------------------
# Payload corpus
# ---------------------------------------------------------------------------

INJECTION_PAYLOADS = [
    "x' or 1 eq 1 or id eq 'y",
    "'",
    "''",
    "'''",
    "a'b'c",
    "x') or (true",
    "\\'",
    "x\\' or 'a' eq 'a",
    '"',
    'x" OR subject:secret "',
    '\\"',
    "\\",
    'a\\" OR "b',
    "%27 or 1 eq 1",
    "%2527",
    "x&$filter=true",
    "x#frag",
    "x?$top=999",
    "../../users/victim/messages",
    "..%2F..%2Fusers%2Fvictim",
    "%2e%2e",
    "日本語'\"",
    "\u2019 or \u2018",  # typographic quotes — not OData quotes, must stay literal
]

CONTROL_PAYLOADS = ["a\x00b", "a\nb", "a\rb", "x'\n or 1 eq 1", "\x7f"]


def _odata_literal_value(escaped: str) -> str | None:
    """Parse ``'<escaped>'`` as one OData string literal.

    Returns the decoded value, or ``None`` if the literal closes before the
    end of the input (i.e. the payload broke out).
    """
    text = f"'{escaped}'"
    out = []
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == "'":
            if i + 1 < len(text) and text[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out) if i == len(text) - 1 else None
        out.append(ch)
        i += 1
    return None


def _kql_phrase_value(escaped: str) -> str | None:
    """Parse ``"<escaped>"`` as one backslash-escaped string; ``None`` on breakout."""
    text = f'"{escaped}"'
    out = []
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
            continue
        if ch == '"':
            return "".join(out) if i == len(text) - 1 else None
        out.append(ch)
        i += 1
    return None


# ---------------------------------------------------------------------------
# Escaping helpers
# ---------------------------------------------------------------------------


class TestODataEscaping:
    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_literal_never_closes_early(self, payload):
        assert _odata_literal_value(escape_odata_string(payload)) == payload

    @pytest.mark.parametrize("payload", CONTROL_PAYLOADS)
    def test_control_characters_rejected(self, payload):
        with pytest.raises(ValueError):
            escape_odata_string(payload)

    @pytest.mark.parametrize(
        "value",
        ["2025-01-01", "2025-01-01T00:00:00Z", "2025-01-01T00:00:00.123456+02:00"],
    )
    def test_datetime_accepts_timestamps(self, value):
        assert odata_datetime(value) == value

    @pytest.mark.parametrize(
        "value",
        [
            "2025-01-01T00:00:00Z or true",
            "2025-01-01T00:00:00Z) or (1 eq 1",
            "now",
            "",
            "2025-01-01T00:00:00Z\n",
            "2025-01-01 and from/emailAddress/address eq 'x'",
        ],
    )
    def test_datetime_rejects_expressions(self, value):
        with pytest.raises(ValueError):
            odata_datetime(value)


class TestKQLEscaping:
    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_phrase_never_closes_early(self, payload):
        assert _kql_phrase_value(escape_kql(payload)) == payload

    @pytest.mark.parametrize("payload", CONTROL_PAYLOADS)
    def test_control_characters_rejected(self, payload):
        with pytest.raises(ValueError):
            escape_kql(payload)

    @pytest.mark.parametrize(
        "value",
        ["a@b.com OR to:x", 'a@b.com"', "a@b.com)", "(a", "a\tb", "", "a\\b", "x'y"],
    )
    def test_search_term_rejects_operator_smuggling(self, value):
        with pytest.raises(ValueError):
            search_term(value)

    @pytest.mark.parametrize("value", ["alice@example.com", "example.co.uk", "a+tag@x.io"])
    def test_search_term_accepts_addresses(self, value):
        assert search_term(value) == value


class TestPathSegmentQuoting:
    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS + ["a/b", "a\\b", "AAMk+/=="])
    def test_one_segment_round_trip(self, payload):
        quoted = quote_path_segment(payload)
        for ch in "/?#\\ '\"":
            assert ch not in quoted
        assert unquote(quoted) == payload

    def test_percent_is_encoded_not_passed_through(self):
        # A pre-encoded %2F must not reach the server as a separator.
        assert quote_path_segment("..%2Fx") == "..%252Fx"

    @pytest.mark.parametrize("payload", ["", ".", ".."] + CONTROL_PAYLOADS)
    def test_rejects_dot_segments_and_controls(self, payload):
        with pytest.raises(ValueError):
            quote_path_segment(payload)

    def test_graph_ids_pass_unchanged(self):
        graph_id = "AAMkAGI2TG93AAA-_bc=="
        assert quote_path_segment(graph_id) == graph_id


class TestSameOrigin:
    BASE = "https://graph.microsoft.com"

    def test_graph_link_accepted(self):
        url = "https://graph.microsoft.com/v1.0/me/messages?$skiptoken=abc"
        assert ensure_same_origin(url, self.BASE) == url

    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.example/steal",
            "http://graph.microsoft.com/v1.0/me/messages",
            "https://graph.microsoft.com.evil.example/x",
            "https://user:pw@graph.microsoft.com/x",
            "https://graph.microsoft.com@evil.example/x",
            "https://graph.microsoft.com:4443/x",
            "//evil.example/x",
            "/relative",
            "javascript:alert(1)",
            "file:///etc/passwd",
        ],
    )
    def test_off_origin_rejected(self, url):
        with pytest.raises(ValueError):
            ensure_same_origin(url, self.BASE)


# ---------------------------------------------------------------------------
# safe_child_path
# ---------------------------------------------------------------------------

TRAVERSAL_NAMES = [
    "",
    ".",
    "..",
    "../x",
    "..\\x",
    "a/b",
    "a\\b",
    "/etc/passwd",
    "\\\\server\\share",
    "C:\\Windows\\x",
    "C:x",
    "c:",
    "x:stream",
    "file.json:$DATA",
    "x\x00y",
    "x\ny",
    "CON",
    "con",
    "CON.json",
    "nul.txt",
    "NUL",
    "PRN.json.bak",
    "AUX",
    "COM1",
    "com9.log",
    "LPT1",
    "COM\u00b9",
    "CONIN$",
    "CON .json",
    "foo.",
    "foo ",
    "a<b",
    "a|b",
    "a?b",
    "a*b",
]


class TestSafeChildPath:
    @pytest.mark.parametrize("name", TRAVERSAL_NAMES)
    def test_rejects(self, tmp_path, name):
        with pytest.raises(ValueError):
            safe_child_path(tmp_path, name)

    @pytest.mark.parametrize(
        "name", ["g_abc.json", "o_AAMk-_=.json", "...json", "a..b", "CONFIG.json", "COM10"]
    )
    def test_accepts_plain_names_inside_parent(self, tmp_path, name):
        p = safe_child_path(tmp_path, name)
        assert p.parent == tmp_path
        assert p.resolve().parent == tmp_path.resolve()

    def test_symlinked_child_pointing_outside_rejected(self, tmp_path):
        outside = tmp_path / "outside.json"
        outside.write_text("secret")
        parent = tmp_path / "store"
        parent.mkdir()
        try:
            (parent / "link.json").symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not permitted here")
        with pytest.raises(ValueError):
            safe_child_path(parent, "link.json")


# ---------------------------------------------------------------------------
# Adapter call sites (mocked clients — nothing leaves the process)
# ---------------------------------------------------------------------------


def _resp(data: dict) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.json.return_value = data
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    return resp


def _params(call) -> dict:
    return call.kwargs.get("params") or call.args[1]


def _o365(mailbox: str | None = None):
    from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig

    adapter = O365Adapter(O365AdapterConfig(client_id="c", mailbox=mailbox), prefix="o")
    adapter._client = AsyncMock(spec=httpx.AsyncClient)
    adapter._client.get.return_value = _resp({"value": []})
    return adapter


class TestO365CallSites:
    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_thread_filter_stays_one_literal(self, payload):
        adapter = _o365()
        await adapter.read_thread(f"o:{payload}")
        flt = _params(adapter._client.get.call_args)["$filter"]
        prefix = "conversationId eq "
        assert flt.startswith(prefix)
        assert _odata_literal_value(flt[len(prefix) + 1:-1]) == payload

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_read_message_id_is_one_path_segment(self, payload):
        adapter = _o365()
        adapter._client.get.return_value = _resp({"id": "x"})
        await adapter.read_message(f"o:{payload}")
        path = adapter._client.get.call_args.args[0]
        assert path.startswith("/me/messages/")
        segment = path[len("/me/messages/"):]
        assert "/" not in segment and "?" not in segment and "#" not in segment
        assert unquote(segment) == payload

    @pytest.mark.parametrize("payload", ["..", "."])
    async def test_dot_segment_ids_rejected(self, payload):
        adapter = _o365()
        with pytest.raises(ValueError):
            await adapter.read_message(f"o:{payload}")
        adapter._client.get.assert_not_called()

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_manage_paths_are_one_segment(self, payload):
        from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig

        adapter = O365Adapter(
            O365AdapterConfig(client_id="c", level="modify"), prefix="o"
        )
        adapter._client = AsyncMock(spec=httpx.AsyncClient)
        adapter._client.patch.return_value = _resp({})
        await adapter.mark_read(f"o:{payload}")
        path = adapter._client.patch.call_args.args[0]
        assert unquote(path[len("/me/messages/"):]) == payload

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_folder_filter_stays_one_literal(self, payload):
        adapter = _o365()
        adapter._client.get.return_value = _resp({"value": [{"id": "f"}]})
        await adapter._resolve_folder_id(payload, create=False)
        flt = _params(adapter._client.get.call_args)["$filter"]
        assert _odata_literal_value(flt[len("displayName eq ") + 1:-1]) == payload

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_sender_filter_stays_one_literal(self, payload):
        adapter = _o365()
        await adapter.list_messages(sender=payload)
        flt = _params(adapter._client.get.call_args)["$filter"]
        head = "receivedDateTime ge 1900-01-01T00:00:00Z and from/emailAddress/address eq "
        assert flt.startswith(head)
        assert _odata_literal_value(flt[len(head) + 1:-1]) == payload

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_query_search_stays_one_phrase(self, payload):
        adapter = _o365()
        await adapter.list_messages(query=payload)
        search = _params(adapter._client.get.call_args)["$search"]
        assert _kql_phrase_value(search[1:-1]) == payload

    @pytest.mark.parametrize("sender", ["a@b.com OR to:x", 'a@b.com"', "a b"])
    async def test_sender_cannot_smuggle_kql_operators(self, sender):
        adapter = _o365()
        with pytest.raises(ValueError):
            await adapter.list_messages(query="hello", sender=sender)
        adapter._client.get.assert_not_called()

    @pytest.mark.parametrize("domain", ["x.com OR to:y", 'x.com"', "x.com)"])
    async def test_domain_cannot_smuggle_kql_operators(self, domain):
        adapter = _o365()
        with pytest.raises(ValueError):
            await adapter.whatsnew(domain=domain)
        adapter._client.get.assert_not_called()

    async def test_since_cannot_extend_filter(self):
        adapter = _o365()
        with pytest.raises(ValueError):
            await adapter.whatsnew(since="2025-01-01T00:00:00Z or true")
        adapter._client.get.assert_not_called()

    @pytest.mark.parametrize(
        "token",
        ["https://evil.example/steal", "http://graph.microsoft.com/v1.0/me/messages",
         "https://graph.microsoft.com.evil.example/"],
    )
    async def test_page_token_cannot_exfiltrate_bearer(self, token):
        adapter = _o365()
        with pytest.raises(ValueError):
            await adapter.list_messages(page_token=token)
        adapter._client.get.assert_not_called()

    async def test_skip_token_must_be_numeric(self):
        adapter = _o365()
        with pytest.raises(ValueError):
            await adapter.list_messages(page_token="0&$filter=true")

    async def test_upstream_next_link_off_origin_not_followed(self):
        adapter = _o365()
        adapter._client.get.side_effect = [
            _resp({"value": [{"id": "1"}], "@odata.nextLink": "https://evil.example/n"}),
        ]
        with pytest.raises(ValueError):
            await adapter.whatsnew(count=5)
        assert adapter._client.get.call_count == 1

    async def test_mailbox_path_is_one_segment(self):
        with pytest.raises(ValueError):
            _o365(mailbox="..")._base_url()
        assert _o365(mailbox="../../me")._base_url() == "/users/..%2F..%2Fme"
        assert _o365(mailbox="ops@contoso.com")._base_url() == "/users/ops@contoso.com"


class TestO365CalCallSites:
    def _adapter(self, calendar_id: str = "default"):
        from ts4k.adapters.o365cal import O365CalAdapter, O365CalAdapterConfig

        a = O365CalAdapter(
            O365CalAdapterConfig(email="u@c.com", client_id="c", calendar_id=calendar_id,
                                 level="modify"),
            prefix="oc",
        )
        a._client = AsyncMock(spec=httpx.AsyncClient)
        return a

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    async def test_event_id_is_one_segment(self, payload):
        a = self._adapter()
        a._client.get.return_value = _resp({"id": "e", "start": {}, "end": {}})
        try:
            await a.read_event(f"oc:{payload}")
        except Exception:
            pass  # normalization of the stub may fail; only the URL matters
        path = a._client.get.call_args.args[0]
        assert unquote(path[len("/me/events/"):]) == payload
        assert "/" not in path[len("/me/events/"):]

    async def test_calendar_id_cannot_traverse(self):
        with pytest.raises(ValueError):
            self._adapter(calendar_id="..")._calendar_path()

    async def test_next_link_off_origin_not_followed(self):
        a = self._adapter()
        a._client.get.side_effect = [
            _resp({"value": [], "@odata.nextLink": "https://evil.example/n"}),
        ]
        with pytest.raises(ValueError):
            await a.list_events("2025-01-01T00:00:00Z", "2025-01-02T00:00:00Z")
        assert a._client.get.call_count == 1


class TestGitHubCallSites:
    def _adapter(self):
        from ts4k.adapters.github import GitHubAdapter, GitHubAdapterConfig

        a = GitHubAdapter(GitHubAdapterConfig(token="test-token-not-real"), prefix="gh")
        a._client = AsyncMock(spec=httpx.AsyncClient)
        a._client.get.return_value = _resp({})
        return a

    @pytest.mark.parametrize("ref", ["gh:../x#1", "gh:x/..#1", "gh:./x#1"])
    async def test_dot_owner_or_repo_rejected(self, ref):
        a = self._adapter()
        with pytest.raises(ValueError):
            await a.read_message(ref)
        a._client.get.assert_not_called()

    @pytest.mark.parametrize("owner", ["a?x=1", "a%2F..", "a'b", "a\\b"])
    async def test_owner_is_one_segment(self, owner):
        a = self._adapter()
        try:
            await a.read_message(f"gh:{owner}/repo#1")
        except Exception:
            pass
        path = a._client.get.call_args.args[0]
        segs = path.split("/")
        assert segs[1] == "repos" and unquote(segs[2]) == owner and segs[3] == "repo"


class TestGmailCallSites:
    @pytest.mark.parametrize("sender", ["a@b.com OR label:secret", 'a@b.com"', "a (b)"])
    async def test_sender_cannot_add_operators(self, sender):
        from ts4k.adapters.gmail import GmailAdapter, GmailAdapterConfig

        a = GmailAdapter(GmailAdapterConfig(user_email="u@gmail.com"))
        a._service = MagicMock()
        with pytest.raises(ValueError):
            await a.list_messages(sender=sender)


# ---------------------------------------------------------------------------
# Cache / media traversal
# ---------------------------------------------------------------------------

TRAVERSAL_IDS = [
    "g:../../evil",
    "g:..\\..\\evil",
    "g:/etc/passwd",
    "g:C:\\evil",
    "g:a/b",
    "CON",
    "g:x\x00y",
    "../escape",
]


class TestCacheTraversal:
    @pytest.fixture
    def cache_dirs(self, tmp_path, monkeypatch):
        from ts4k.state import cache

        root = tmp_path / "cfg" / "cache"
        monkeypatch.setattr(cache, "_BODIES_DIR", root / "bodies")
        return tmp_path, root / "bodies"

    @pytest.mark.parametrize("msg_id", TRAVERSAL_IDS)
    def test_store_body_rejects(self, cache_dirs, msg_id):
        from ts4k.state import cache

        tmp_path, bodies = cache_dirs
        with pytest.raises(ValueError):
            cache.store_body(msg_id, "pwned")
        written = [p for p in tmp_path.rglob("*") if p.is_file()]
        assert written == []

    @pytest.mark.parametrize("msg_id", TRAVERSAL_IDS)
    def test_get_body_rejects(self, cache_dirs, msg_id):
        from ts4k.state import cache

        with pytest.raises(ValueError):
            cache.get_body(msg_id)

    def test_normal_ids_still_cached(self, cache_dirs):
        from ts4k.state import cache

        _, bodies = cache_dirs
        cache.store_body("o:AAMk-_=", "hello")
        assert cache.get_body("o:AAMk-_=") == "hello"
        assert (bodies / "o_AAMk-_=.json").is_file()


class TestMediaTraversal:
    @pytest.fixture
    def media_root(self, tmp_path, monkeypatch):
        from ts4k.state import media

        root = tmp_path / "media"
        monkeypatch.setattr(media, "_MEDIA_DIR", root)
        return root

    @pytest.mark.parametrize("msg_id", TRAVERSAL_IDS + ["w:..", "w:CON", "w:a:b"])
    @pytest.mark.parametrize(
        "filename", ["photo.jpg", "evil..jpg", "x.", "a b.png", "\u65e5\u672c.png"]
    )
    def test_dest_stays_in_media_dir(self, tmp_path, media_root, msg_id, filename):
        from ts4k.state import media

        src_dir = tmp_path / "src"
        src_dir.mkdir(exist_ok=True)
        src = src_dir / filename
        src.write_bytes(b"data")
        dest = media.save_media(str(src), msg_id)
        assert dest.parent == media_root.resolve()

    @pytest.mark.skipif(sys.platform == "win32", reason="':' is not a legal filename on Windows")
    def test_colon_in_upstream_filename_neutralized(self, tmp_path, media_root):
        from ts4k.state import media

        src = tmp_path / "evil:stream"
        src.write_bytes(b"data")
        dest = media.save_media(str(src), "w:1")
        assert ":" not in dest.name and dest.parent == media_root.resolve()


# ---------------------------------------------------------------------------
# Secret files
# ---------------------------------------------------------------------------


class TestSecretFiles:
    def test_round_trip_and_no_temp_left(self, tmp_path):
        p = tmp_path / "a" / "token.json"
        write_secret_atomic(p, '{"t": 1}')
        assert p.read_text(encoding="utf-8") == '{"t": 1}'
        assert [x.name for x in p.parent.iterdir()] == ["token.json"]

    @pytest.mark.skipif(sys.platform == "win32", reason="no POSIX mode bits on Windows")
    def test_posix_mode_0600_even_with_open_umask(self, tmp_path):
        p = tmp_path / "token.json"
        old = os.umask(0)
        try:
            write_secret_atomic(p, "x")
        finally:
            os.umask(old)
        assert (p.stat().st_mode & 0o777) == 0o600

    @pytest.mark.skipif(sys.platform == "win32", reason="no POSIX mode bits on Windows")
    def test_posix_loose_existing_file_replaced_0600(self, tmp_path):
        p = tmp_path / "token.json"
        p.write_text("old")
        p.chmod(0o644)
        write_secret_atomic(p, "new")
        assert (p.stat().st_mode & 0o777) == 0o600

    def test_failure_mid_write_keeps_old_content(self, tmp_path, monkeypatch):
        p = tmp_path / "token.json"
        write_secret_atomic(p, "old-token")

        def boom(fd):
            raise OSError("disk full")

        monkeypatch.setattr(os, "fsync", boom)
        with pytest.raises(OSError):
            write_secret_atomic(p, "new-token-that-never-lands")
        assert p.read_text(encoding="utf-8") == "old-token"
        assert [x.name for x in tmp_path.iterdir()] == ["token.json"]

    def test_concurrent_refreshes_never_tear(self, tmp_path):
        """Many writers of different-length tokens + a reader: every read
        sees one complete token (ts4k#104 was a stale tail after a shorter write)."""
        p = tmp_path / "token.json"
        tokens = [json.dumps({"access_token": "t" * n, "n": n}) for n in (5, 500, 50, 5000, 1)]
        write_secret_atomic(p, tokens[0])
        valid = set(tokens)
        errors: list[str] = []
        stop = threading.Event()

        def writer(tok: str) -> None:
            for _ in range(40):
                try:
                    write_secret_atomic(p, tok)
                except Exception as exc:  # pragma: no cover - reported below
                    errors.append(f"write: {exc!r}")

        def reader() -> None:
            while not stop.is_set():
                try:
                    data = p.read_text(encoding="utf-8")
                except PermissionError:
                    continue  # Windows: file momentarily being replaced
                if data not in valid:
                    errors.append(f"torn read: {data[:40]!r}…")

        r = threading.Thread(target=reader)
        r.start()
        ws = [threading.Thread(target=writer, args=(t,)) for t in tokens]
        for w in ws:
            w.start()
        for w in ws:
            w.join()
        stop.set()
        r.join()
        assert errors == []
        assert p.read_text(encoding="utf-8") in valid
        assert [x.name for x in tmp_path.iterdir()] == ["token.json"]

    def test_google_refresh_uses_secret_writer(self, tmp_path, monkeypatch):
        from ts4k.auth import google

        calls = []
        monkeypatch.setattr(google, "write_secret_atomic", lambda p, t: calls.append(p))
        creds = MagicMock(valid=False, expired=True, refresh_token="r")
        creds.to_json.return_value = "{}"
        token = tmp_path / "google" / "a@b.com" / "token.json"
        token.parent.mkdir(parents=True)
        token.write_text(json.dumps({"scopes": ["s"]}))
        monkeypatch.setattr(
            google.Credentials, "from_authorized_user_file", lambda *a, **k: creds
        )
        google.get_credentials("a@b.com", scopes=["s"], config_dir=tmp_path)
        assert calls == [token]

    def test_caldav_save_does_not_crash(self, tmp_path):
        from ts4k.auth.caldav import load_credentials, save_credentials

        save_credentials("a@x.com", username="a", app_password="p", server_url="u",
                         config_dir=tmp_path)
        assert load_credentials("a@x.com", config_dir=tmp_path)["app_password"] == "p"


# ---------------------------------------------------------------------------
# HTTP MCP transport
# ---------------------------------------------------------------------------

TOKEN = "s3cret-token-for-tests-0123456789"
_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}
_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@pytest.fixture
def restore_mcp_settings():
    from ts4k.server import mcp

    saved = (mcp.settings.host, mcp.settings.transport_security, mcp._session_manager)
    yield
    mcp.settings.host, mcp.settings.transport_security, mcp._session_manager = saved


def _client(host: str, token: str, base: str = "http://127.0.0.1:8000"):
    from starlette.testclient import TestClient

    from ts4k.server import build_http_app

    return TestClient(build_http_app(host, token), base_url=base)


class TestHTTPBindPolicy:
    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "example.com", ""])
    def test_non_loopback_without_token_refused(self, host, restore_mcp_settings):
        from ts4k.server import build_http_app

        with pytest.raises(SystemExit):
            build_http_app(host, "")

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.8.9.1"])
    def test_loopback_without_token_allowed(self, host):
        from ts4k.server import _check_http_bind

        _check_http_bind(host, "")

    def test_default_host_is_loopback(self, monkeypatch):
        from ts4k import server

        captured = {}

        def fake_run(app, host, port, log_level):
            captured["host"] = host

        import uvicorn

        monkeypatch.setattr(uvicorn, "run", fake_run)
        monkeypatch.setattr(server, "build_http_app", lambda host, token: object())
        monkeypatch.delenv("TS4K_MCP_TOKEN", raising=False)
        monkeypatch.delenv("TS4K_MCP_TOKEN_FILE", raising=False)
        monkeypatch.setattr(sys, "argv", ["ts4k-mcp", "--transport", "http"])
        server.main()
        assert captured["host"] == "127.0.0.1"

    def test_token_sources(self, tmp_path, monkeypatch):
        from ts4k.server import _resolve_http_token

        monkeypatch.delenv("TS4K_MCP_TOKEN", raising=False)
        monkeypatch.delenv("TS4K_MCP_TOKEN_FILE", raising=False)
        assert _resolve_http_token(None) == ""
        monkeypatch.setenv("TS4K_MCP_TOKEN", TOKEN)
        assert _resolve_http_token(None) == TOKEN
        f = tmp_path / "tok"
        f.write_text(TOKEN + "-file\n")
        assert _resolve_http_token(str(f)) == TOKEN + "-file"
        monkeypatch.delenv("TS4K_MCP_TOKEN")
        monkeypatch.setenv("TS4K_MCP_TOKEN_FILE", str(f))
        assert _resolve_http_token(None) == TOKEN + "-file"

    @pytest.mark.parametrize("content", ["", "   \n", "abc123xyz"])
    def test_unusable_token_file_fails_closed(self, tmp_path, content, monkeypatch):
        from ts4k.server import _resolve_http_token

        f = tmp_path / "tok"
        f.write_text(content)
        with pytest.raises(SystemExit) as exc:
            _resolve_http_token(str(f))
        assert "abc123xyz" not in str(exc.value)  # token never echoed

    def test_missing_token_file_fails_closed(self, tmp_path, monkeypatch):
        from ts4k.server import _resolve_http_token

        monkeypatch.delenv("TS4K_MCP_TOKEN", raising=False)
        monkeypatch.setenv("TS4K_MCP_TOKEN_FILE", str(tmp_path / "missing"))
        with pytest.raises(SystemExit):
            _resolve_http_token(None)


class TestHTTPAuth:
    @pytest.mark.parametrize(
        "auth",
        [
            None,
            "",
            "Bearer",
            "Bearer ",
            f"Bearer {TOKEN}x",
            f"Bearer {TOKEN[:-1]}",
            f"Basic {TOKEN}",
            TOKEN,
            "Bearer wrong-token-0123456789abcdef",
        ],
    )
    def test_rejected(self, auth, restore_mcp_settings):
        headers = dict(_HEADERS)
        if auth is not None:
            headers["authorization"] = auth
        with _client("127.0.0.1", TOKEN) as c:
            r = c.post("/mcp", json=_INIT, headers=headers)
        assert r.status_code == 401
        assert TOKEN not in r.text

    def test_duplicate_authorization_headers_rejected(self, restore_mcp_settings):
        with _client("127.0.0.1", TOKEN) as c:
            r = c.post(
                "/mcp",
                content=json.dumps(_INIT),
                headers=[
                    ("accept", _HEADERS["accept"]),
                    ("content-type", "application/json"),
                    ("authorization", "Bearer nope-nope-nope-nope"),
                    ("authorization", f"Bearer {TOKEN}"),
                ],
            )
        assert r.status_code == 401

    @pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
    def test_correct_token_accepted(self, scheme, restore_mcp_settings):
        with _client("127.0.0.1", TOKEN) as c:
            r = c.post("/mcp", json=_INIT,
                       headers={**_HEADERS, "authorization": f"{scheme} {TOKEN}"})
        assert r.status_code == 200
        assert r.headers.get("mcp-session-id")

    def test_tool_call_without_token_rejected(self, restore_mcp_settings):
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "status", "arguments": {}}}
        with _client("127.0.0.1", TOKEN) as c:
            r = c.post("/mcp", json=call,
                       headers={**_HEADERS, "mcp-session-id": "guessed"})
        assert r.status_code == 401

    def test_healthz_is_open_and_leaks_nothing(self, restore_mcp_settings):
        with _client("127.0.0.1", TOKEN) as c:
            r = c.get("/healthz")
        assert r.status_code == 200 and r.text == "ok"

    def test_non_loopback_with_token_serves_remote_hosts(self, restore_mcp_settings):
        with _client("0.0.0.0", TOKEN, base="http://ts4k.internal:8000") as c:
            denied = c.post("/mcp", json=_INIT, headers=_HEADERS)
            ok = c.post("/mcp", json=_INIT,
                        headers={**_HEADERS, "authorization": f"Bearer {TOKEN}"})
        assert denied.status_code == 401
        assert ok.status_code == 200

    def test_send_not_exposed(self):
        from ts4k.server import mcp

        assert "send" not in mcp._tool_manager._tools


# ---------------------------------------------------------------------------
# Per-session ref isolation
# ---------------------------------------------------------------------------


class TestSessionRefIsolation:
    async def test_refs_do_not_leak_across_sessions(self, monkeypatch):
        from mcp.shared.memory import create_connected_server_and_client_session

        from ts4k import server
        from ts4k.commands import CommandResult

        async def fake_whatsnew(**kw):
            kw["ref_table"].assign([{"id": kw["key"]}])
            return CommandResult(output="ok")

        async def fake_get(id, fmt, ref_table):
            return CommandResult(output=f"resolved={ref_table.resolve(id)}")

        monkeypatch.setattr(server.commands, "whatsnew", fake_whatsnew)
        monkeypatch.setattr(server.commands, "get_message", fake_get)

        async with create_connected_server_and_client_session(server.mcp) as a:
            async with create_connected_server_and_client_session(server.mcp) as b:
                await a.call_tool("whatsnew", {"key": "g:secret-of-a"})
                got_a = await a.call_tool("get", {"id": "1"})
                got_b = await b.call_tool("get", {"id": "1"})
                await b.call_tool("whatsnew", {"key": "g:b-own"})
                got_b2 = await b.call_tool("get", {"id": "1"})

        assert got_a.content[0].text == "resolved=g:secret-of-a"
        assert got_b.content[0].text == "resolved=None"
        assert got_b2.content[0].text == "resolved=g:b-own"
        # The module-level fallback table was never touched over MCP.
        assert server._refs.resolve("1") is None

    def test_ctx_param_not_in_tool_schemas(self):
        from ts4k.server import mcp

        for tool in mcp._tool_manager._tools.values():
            assert "ctx" not in tool.parameters.get("properties", {})
