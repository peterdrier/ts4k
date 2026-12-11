"""Email attachment pipeline: Gmail/O365 download_media, media writer, extraction."""

from __future__ import annotations

import base64
import json
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from ts4k import cli, commands
from ts4k.adapters.gmail import GmailAdapter, GmailAdapterConfig
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig
from ts4k.core import extract
from ts4k.state import media


@pytest.fixture(autouse=True)
def media_root(ts4k_config):
    return ts4k_config / "media"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode()


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------


def _gmail(payload: dict, attachment_data: bytes | None = None) -> tuple[GmailAdapter, MagicMock]:
    adapter = GmailAdapter(GmailAdapterConfig(user_email="me@gmail.com"))
    service = MagicMock()
    msgs = service.users.return_value.messages.return_value
    msgs.get.return_value.execute.return_value = {"id": "m1", "payload": payload}
    att = msgs.attachments.return_value.get
    att.return_value.execute.return_value = {"data": _b64(attachment_data or b"")}
    adapter._service = service
    return adapter, att


def _payload(*parts: dict) -> dict:
    return {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/plain", "body": {"data": _b64(b"hi")}}, *parts,
    ]}


def _part(name: str, *, size: int = 5, data: bytes | None = None, aid: str = "A1") -> dict:
    body = {"size": size}
    if data is not None:
        body["data"] = _b64(data)
    else:
        body["attachmentId"] = aid
    return {"mimeType": "application/octet-stream", "filename": name, "body": body}


class TestGmailDownload:
    @pytest.mark.asyncio
    async def test_fetches_attachment_by_id_into_store(self, media_root):
        adapter, att = _gmail(_payload(_part("a.txt"), _part("b.csv", aid="B2")), b"x,y\n1,2")
        result = await adapter.download_media("g:m1", attachment_index=1)
        assert result["success"], result
        path = Path(result["file_path"])
        assert path.read_bytes() == b"x,y\n1,2"
        assert path.parent == media_root.resolve()
        assert path.name.endswith("b.csv")
        assert att.call_args.kwargs == {"userId": "me", "messageId": "m1", "id": "B2"}

    @pytest.mark.asyncio
    async def test_inline_data_needs_no_attachment_call(self):
        adapter, att = _gmail(_payload(_part("n.md", data=b"# hi")))
        result = await adapter.download_media("g:m1")
        assert Path(result["file_path"]).read_bytes() == b"# hi"
        att.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", [
        "../../evil.txt", "..\\..\\evil.txt", "C:\\Windows\\x.txt", "CON", "a:b.txt",
        "photo\u202egpj.exe",
    ])
    async def test_traversal_filenames_stay_in_store(self, media_root, name):
        adapter, _ = _gmail(_payload(_part(name, data=b"z")))
        result = await adapter.download_media("g:m1")
        path = Path(result["file_path"])
        assert path.parent == media_root.resolve()
        assert "\u202e" not in path.name

    @pytest.mark.asyncio
    async def test_bad_index_lists_attachments(self):
        adapter, att = _gmail(_payload(_part("a.txt"), _part("b.pdf")))
        result = await adapter.download_media("g:m1", attachment_index=5)
        assert not result["success"]
        assert "out of range" in result["message"]
        assert "0:a.txt" in result["message"] and "1:b.pdf" in result["message"]
        att.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_attachments(self):
        adapter, _ = _gmail(_payload())
        result = await adapter.download_media("g:m1")
        assert result == {"success": False, "file_path": None,
                          "message": "message has no attachments"}

    @pytest.mark.asyncio
    async def test_oversize_refused_before_download(self, media_root):
        adapter, att = _gmail(_payload(_part("big.bin", size=media.MAX_ATTACHMENT_BYTES + 1)))
        result = await adapter.download_media("g:m1")
        assert not result["success"] and "limit" in result["message"]
        att.assert_not_called()
        assert not media_root.exists() or not any(media_root.iterdir())

    @pytest.mark.asyncio
    async def test_size_lie_caught_while_writing(self, media_root, monkeypatch):
        monkeypatch.setattr(media, "MAX_ATTACHMENT_BYTES", 10)
        adapter, _ = _gmail(_payload(_part("x.bin", size=1)), b"0123456789ABC")
        result = await adapter.download_media("g:m1")
        assert not result["success"] and "limit" in result["message"]
        assert list(media_root.glob("*")) == []  # no file, no .part

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["..", ".", "a\nb"])
    async def test_dot_segment_ids_rejected(self, raw):
        adapter, _ = _gmail(_payload(_part("a.txt")))
        with pytest.raises(ValueError):
            await adapter.download_media(f"g:{raw}")


# ---------------------------------------------------------------------------
# O365
# ---------------------------------------------------------------------------


def _o365(handler) -> O365Adapter:
    adapter = O365Adapter(O365AdapterConfig(client_id="c"))
    adapter._client = httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0",
        transport=httpx.MockTransport(handler),
    )
    return adapter


def _graph(attachments: list[dict], content: bytes = b"", seen: list | None = None,
           headers: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.raw_path.decode())
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=content, headers=headers or {})
        assert "contentBytes" not in request.url.query.decode()
        return httpx.Response(200, json={"value": attachments})
    return handler


class TestO365Download:
    @pytest.mark.asyncio
    async def test_streams_attachment_and_escapes_ids(self, media_root):
        seen: list[str] = []
        atts = [{"id": "a/1", "name": "r.ics", "size": 4, "contentType": "text/calendar"}]
        adapter = _o365(_graph(atts, b"BEGIN", seen))
        result = await adapter.download_media("o:AA/../BB?x", attachment_index=0)
        assert result["success"], result
        assert Path(result["file_path"]).read_bytes() == b"BEGIN"
        assert Path(result["file_path"]).parent == media_root.resolve()
        assert seen[0].startswith("/v1.0/me/messages/AA%2F..%2FBB%3Fx/attachments")
        assert seen[1] == "/v1.0/me/messages/AA%2F..%2FBB%3Fx/attachments/a%2F1/$value"

    @pytest.mark.asyncio
    async def test_bad_index(self):
        adapter = _o365(_graph([{"id": "1", "name": "a.txt", "size": 1}]))
        result = await adapter.download_media("o:m", attachment_index=3)
        assert not result["success"] and "0:a.txt" in result["message"]

    @pytest.mark.asyncio
    async def test_listed_oversize_never_streams(self):
        seen: list[str] = []
        atts = [{"id": "1", "name": "a.bin", "size": media.MAX_ATTACHMENT_BYTES + 1}]
        adapter = _o365(_graph(atts, seen=seen))
        result = await adapter.download_media("o:m")
        assert not result["success"] and "limit" in result["message"]
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_cap_enforced_while_streaming(self, media_root, monkeypatch):
        monkeypatch.setattr(media, "MAX_ATTACHMENT_BYTES", 8)
        adapter = _o365(_graph([{"id": "1", "name": "a.bin", "size": 1}], b"x" * 100))
        result = await adapter.download_media("o:m")
        assert not result["success"] and "limit" in result["message"]
        assert list(media_root.glob("*")) == []

    @pytest.mark.asyncio
    async def test_reference_attachment_refused(self):
        atts = [{"@odata.type": "#microsoft.graph.referenceAttachment", "id": "1",
                 "name": "doc", "size": 0}]
        adapter = _o365(_graph(atts))
        result = await adapter.download_media("o:m")
        assert not result["success"] and "link" in result["message"]


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _docx(path: Path, xml: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return path


_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


class TestExtract:
    @pytest.mark.parametrize("name,data,expect", [
        ("a.txt", b"hello\r\nworld  \n\n\n\nend", "hello\nworld\n\nend"),
        ("a.csv", b"\xef\xbb\xbfa,b\n1,2", "a,b\n1,2"),
        ("a.ics", b"BEGIN:VCALENDAR\nSUMMARY:Sync\nEND:VCALENDAR", "SUMMARY:Sync"),
        ("a.md", b"# Title\n\n---\n\nmore", "---\n\nmore"),
        ("a.json", b'{"k": [1, 2]}', '{"k": [1, 2]}'),
    ])
    def test_text_types(self, tmp_path, name, data, expect):
        f = tmp_path / name
        f.write_bytes(data)
        assert expect in extract.extract_text(f)

    def test_docx(self, tmp_path):
        xml = (f'<w:document {_W}><w:body><w:p><w:r><w:t>Hello</w:t></w:r>'
               '<w:r><w:tab/><w:t>there</w:t></w:r></w:p>'
               '<w:p><w:r><w:t>Line two</w:t></w:r></w:p></w:body></w:document>')
        assert extract.extract_text(_docx(tmp_path / "d.docx", xml)) == "Hello\tthere\nLine two"

    def test_docx_with_dtd_refused(self, tmp_path):
        xml = ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
               f'<w:document {_W}><w:body><w:p><w:r><w:t>&a;</w:t></w:r></w:p></w:body></w:document>')
        with pytest.raises(extract.ExtractError, match="DTD"):
            extract.extract_text(_docx(tmp_path / "d.docx", xml))

    def test_not_a_zip(self, tmp_path):
        f = tmp_path / "d.docx"
        f.write_bytes(b"not a zip")
        with pytest.raises(extract.ExtractError, match="docx"):
            extract.extract_text(f)

    def test_pdf_without_pypdf_says_what_to_install(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "pypdf", None)
        f = tmp_path / "a.pdf"
        f.write_bytes(b"%PDF-1.4")
        with pytest.raises(extract.ExtractError, match="pip install pypdf"):
            extract.extract_text(f)

    def test_unsupported_type(self, tmp_path):
        f = tmp_path / "a.exe"
        f.write_bytes(b"MZ")
        with pytest.raises(extract.ExtractError, match="can't extract .exe"):
            extract.extract_text(f)

    def test_output_truncated(self, tmp_path):
        f = tmp_path / "a.txt"
        f.write_text("x" * 50)
        out = extract.extract_text(f, max_chars=10)
        assert out == "x" * 10 + "\n[truncated: 40 more chars]"

    def test_oversize_input_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(extract, "MAX_INPUT_BYTES", 4)
        f = tmp_path / "a.txt"
        f.write_text("12345")
        with pytest.raises(extract.ExtractError, match="too large"):
            extract.extract_text(f)


# ---------------------------------------------------------------------------
# Command + CLI
# ---------------------------------------------------------------------------


class _EmailStub:
    def __init__(self, filename="notes.txt", data=b"Agenda\nItem one"):
        self.calls: list[tuple] = []
        self._filename, self._data = filename, data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def download_media(self, msg_id, attachment_index=0):
        self.calls.append((msg_id, attachment_index))
        with media.MediaWriter(msg_id, self._filename) as out:
            out.write(self._data)
        return {"success": True, "file_path": str(out.path), "message": "",
                "filename": self._filename}


class _SingleMediaStub(_EmailStub):
    async def download_media(self, msg_id):  # WhatsApp-shaped
        raise AssertionError("must not be called with an index")


@pytest.fixture
def gsrc(ts4k_config):
    (ts4k_config / "sources.json").write_text(json.dumps({
        "g": {"provider": "gmail", "email": "me@gmail.com"},
        "w": {"provider": "whatsapp"},
    }))


class TestGetMediaCommand:
    @pytest.mark.asyncio
    async def test_index_passed_and_file_not_copied_twice(self, gsrc, media_root, monkeypatch):
        stub = _EmailStub()
        monkeypatch.setattr(commands, "_make_adapter", lambda p, c: stub)
        result = await commands.get_media("g:m1", attachment=2)
        assert result.error is None
        assert stub.calls == [("g:m1", 2)]
        assert len(list(media_root.iterdir())) == 1
        assert Path(result.output).read_bytes() == b"Agenda\nItem one"

    @pytest.mark.asyncio
    async def test_extract_prints_path_then_formatted_text(self, gsrc, monkeypatch):
        monkeypatch.setattr(commands, "_make_adapter", lambda p, c: _EmailStub())
        result = await commands.get_media("g:m1", extract=True)
        path, header, blank, *body = result.output.splitlines()
        assert Path(path).exists()
        assert "notes.txt" in header and "g:m1" in header
        assert body == ["Agenda", "Item one"]

    @pytest.mark.asyncio
    async def test_extract_unsupported_still_returns_path(self, gsrc, monkeypatch):
        monkeypatch.setattr(commands, "_make_adapter", lambda p, c: _EmailStub("x.png", b"\x89PNG"))
        result = await commands.get_media("g:m1", extract=True)
        assert result.error is None
        assert "extract: can't extract .png" in result.output

    @pytest.mark.asyncio
    async def test_index_on_single_media_source_is_an_error(self, gsrc, monkeypatch):
        monkeypatch.setattr(commands, "_make_adapter", lambda p, c: _SingleMediaStub())
        result = await commands.get_media("w:m1", attachment=1)
        assert "one media file per message" in result.error

    @pytest.mark.asyncio
    async def test_extract_json_format(self, gsrc, monkeypatch):
        monkeypatch.setattr(commands, "_make_adapter", lambda p, c: _EmailStub())
        result = await commands.get_media("g:m1", extract=True, fmt="json")
        obj = json.loads(result.output.split("\n", 1)[1])
        assert obj["body"] == "Agenda\nItem one" and obj["subject"] == "notes.txt"


class TestGetCli:
    @pytest.mark.parametrize("argv,media_val", [
        (["get", "g:x"], None),
        (["get", "g:x", "--media"], 0),
        (["get", "g:x", "--media", "2"], 2),
    ])
    def test_media_optional_index(self, argv, media_val):
        args = cli._build_parser().parse_args(argv)
        assert args.media == media_val

    def test_extract_flag(self):
        args = cli._build_parser().parse_args(["get", "g:x", "--media", "--extract"])
        assert args.extract is True
