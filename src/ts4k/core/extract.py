"""Local text extraction from downloaded attachments (``get --media --extract``).

Attachment bytes are untrusted.  Everything here is pure parsing: nothing
is executed, nothing shells out, no network.  Input and output sizes are
capped so a hostile file (zip bomb, giant CSV) can't blow up memory or the
agent's context.

Supported: plain text (.txt .csv .ics .md .json), .docx (stdlib zipfile +
XML), and .pdf when the optional ``pypdf`` package is installed.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 20_000
_MAX_PDF_PAGES = 50

TEXT_TYPES = (".txt", ".csv", ".ics", ".md", ".json")
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class ExtractError(ValueError):
    """The file can't be turned into text here (type, size, or content)."""


def extract_text(path: str | Path, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Return the text of the file at *path*, truncated to *max_chars*."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in (*TEXT_TYPES, ".docx", ".pdf"):
        raise ExtractError(
            f"can't extract {ext or 'this file type'}; supported: "
            f"{' '.join(TEXT_TYPES)} .docx .pdf"
        )
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ExtractError(
            f"file too large to extract (> {MAX_INPUT_BYTES // (1024 * 1024)} MB)"
        )
    if ext == ".docx":
        text = _docx_text(path)
    elif ext == ".pdf":
        text = _pdf_text(path)
    else:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    return _truncate(_tidy(text), max_chars)


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+$", "", text, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n[truncated: {len(text) - max_chars} more chars]"


def _docx_text(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as zf:
            info = zf.getinfo("word/document.xml")
            # Declared size first, then a bounded read: a lying header
            # can't make us inflate more than the cap.
            if info.file_size > MAX_INPUT_BYTES:
                raise ExtractError("docx body too large to extract")
            with zf.open(info) as fh:
                xml = fh.read(MAX_INPUT_BYTES + 1)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise ExtractError(f"not a readable .docx: {exc}") from None
    if len(xml) > MAX_INPUT_BYTES:
        raise ExtractError("docx body too large to extract")
    # Word never emits a DTD; refusing one rules out entity-expansion tricks.
    if b"<!DOCTYPE" in xml[:4096].upper() or b"<!ENTITY" in xml.upper():
        raise ExtractError("docx contains a DTD; refusing to parse")
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise ExtractError(f"not a readable .docx: {exc}") from None
    paras = []
    for p in root.iter(f"{_W_NS}p"):
        parts = []
        for node in p.iter():
            if node.tag == f"{_W_NS}t" and node.text:
                parts.append(node.text)
            elif node.tag == f"{_W_NS}tab":
                parts.append("\t")
            elif node.tag in (f"{_W_NS}br", f"{_W_NS}cr"):
                parts.append("\n")
        paras.append("".join(parts))
    return "\n".join(paras)


def _pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ExtractError(
            "PDF extraction needs the optional pypdf package: pip install pypdf"
        ) from None
    try:
        reader = PdfReader(str(path))
        out: list[str] = []
        size = 0
        for page in reader.pages[:_MAX_PDF_PAGES]:
            text = page.extract_text() or ""
            out.append(text)
            size += len(text)
            if size > MAX_TEXT_CHARS:
                break
    except Exception as exc:  # pypdf raises many types on malformed input
        raise ExtractError(f"not a readable .pdf: {exc}") from None
    return "\n\n".join(out)
