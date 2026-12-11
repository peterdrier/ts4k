"""Input-sanitization helpers for values interpolated into queries and paths.

Message IDs, search terms, and pagination tokens reach adapters from the
agent (and, through it, from message content an attacker may control) or
from upstream APIs.  Every place such a value is spliced into an OData
expression, a KQL search string, a URL path, or a filesystem path goes
through one of these helpers so it can only ever mean one literal value.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

# Device names Windows resolves in every directory, with or without an
# extension ("CON.json" is still the console).  Superscript digits count too.
_WINDOWS_RESERVED = re.compile(
    r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(COM|LPT)[0-9¹²³])(\..*)?$",
    re.IGNORECASE,
)
# Characters that change a filename's meaning on some supported OS: both
# separators, the drive / alternate-data-stream colon, and Windows wildcards.
_BAD_FILENAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def conform(value, shape):
    """Coerce an untrusted upstream JSON value to *shape*, or return ``None``.

    A shape is a type (or tuple of types) the value must be an instance of,
    a ``{key: shape}`` dict, a one-element ``[shape]`` list, or a converter
    function.  Keys and list items that don't fit are dropped, so a
    converter's ``.get(key, default)`` sees a missing field rather than a
    ``null`` or a wrong type.  Keys the shape doesn't name pass through.
    """
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return None
        out = {}
        for key, item in value.items():
            if key in shape:
                item = conform(item, shape[key])
                if item is None:
                    continue
            out[key] = item
        return out
    if isinstance(shape, list):
        if not isinstance(value, list):
            return None
        return [c for c in (conform(v, shape[0]) for v in value) if c is not None]
    if isinstance(shape, (type, tuple)):
        return value if isinstance(value, shape) else None
    return shape(value)


def require(value, shape, what: str):
    """:func:`conform`, raising ``ValueError`` when the value is the wrong kind."""
    out = conform(value, shape)
    if out is None:
        raise ValueError(f"malformed {what} response")
    return out


def escape_odata_string(value: str) -> str:
    """Escape *value* for use inside a single-quoted OData string literal.

    OData's only escape inside ``'...'`` is doubling the quote, so a value
    can never close the literal and append its own ``or``/``and`` clause.
    Control characters (NUL, CR, LF) have no business in a literal and are
    rejected rather than passed to Graph.
    """
    if _CONTROL_CHARS.search(value):
        raise ValueError(f"control character in OData value: {value!r}")
    return value.replace("'", "''")


def escape_kql(value: str) -> str:
    """Escape *value* for use inside the double-quoted Graph ``$search`` string.

    ``$search="..."`` takes a backslash-escaped string, so a ``"`` in the
    value would otherwise end the search expression early.
    """
    if _CONTROL_CHARS.search(value):
        raise ValueError(f"control character in search value: {value!r}")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def search_term(value: str, what: str = "value") -> str:
    """Validate an address-like term spliced into a ``from:`` search operator.

    A sender address or domain is one token.  Whitespace, quotes, or
    parentheses would let it append operators of its own (``a@b OR
    label:x``) and widen the search beyond the one sender asked for.
    """
    if not value or re.search(r'[\s"\'()\\]', value) or _CONTROL_CHARS.search(value):
        raise ValueError(f"invalid {what}: {value!r}")
    return value


def quote_path_segment(value: str) -> str:
    """Percent-encode *value* as exactly one URL path segment.

    ``/``, ``?``, ``#`` and ``%`` are encoded, so an ID can neither add a
    path segment, start a query string, nor smuggle a pre-encoded ``%2F``
    that the server would decode into one.  ``.`` and ``..`` are rejected
    outright: they are left alone by encoding and would be resolved as
    dot-segments, walking up the API path.

    Apply once, to the raw (decoded) value — never to an already-encoded one.
    """
    if not value or value in (".", ".."):
        raise ValueError(f"invalid path segment: {value!r}")
    if _CONTROL_CHARS.search(value):
        raise ValueError(f"control character in path segment: {value!r}")
    # "@" (mailbox UPNs), "=" and "+" (base64 Graph IDs) are legal pchars.
    return quote(value, safe="@=+")


def safe_child_path(parent: Path, name: str) -> Path:
    """Return ``parent / name``, guaranteed to be a direct child of *parent*.

    *name* must be a single, plain filename: no separators, no ``..``, no
    drive letter or ``:`` stream, no NUL/control characters, no Windows
    device name (``CON``, ``NUL.json``, ``COM1``…), and no trailing dot or
    space (which Windows silently strips, aliasing another file).  The
    resolved result is checked against the resolved parent as well, so a
    symlinked child can't point outside it either.
    """
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise ValueError(f"unsafe filename: {name!r}")
    if _BAD_FILENAME_CHARS.search(name) or _has_control_or_format(name):
        raise ValueError(f"unsafe filename: {name!r}")
    stem = name.split(".", 1)[0].rstrip(" ")
    if name[-1] in ". " or _WINDOWS_RESERVED.fullmatch(stem):
        raise ValueError(f"unsafe filename: {name!r}")
    if Path(name).is_absolute() or Path(name).drive or len(Path(name).parts) != 1:
        raise ValueError(f"unsafe filename: {name!r}")

    child = parent / name
    root = parent.resolve()
    if child.resolve().parent != root:
        raise ValueError(f"unsafe filename: {name!r}")
    return child


def _has_control_or_format(text: str) -> bool:
    """True for any Cc (C0/C1 control) or Cf (bidi override, BOM, ZW*) char.

    Format characters let a name display as something else —
    ``photo<RLO>gpj.exe`` renders as ``photoexe.jpg``.
    """
    return any(unicodedata.category(ch) in ("Cc", "Cf") for ch in text)


def clean_filename(name: str) -> str:
    """Neutralize an untrusted filename (e.g. a sender's attachment name).

    Characters that mean something to a filesystem, controls, and format
    characters become ``_``; trailing dots/spaces (stripped by Windows) go.
    The result still has to pass :func:`safe_child_path`.
    """
    cleaned = "".join(
        "_" if _BAD_FILENAME_CHARS.match(ch) or _has_control_or_format(ch) else ch
        for ch in name
    )
    return cleaned.rstrip(". ") or "file"


def ensure_same_origin(url: str, base: httpx.URL | str) -> str:
    """Return *url* if it is an https URL on *base*'s host, else raise.

    Pagination links (``@odata.nextLink``) are fetched with the client's
    default ``Authorization`` header.  Following one that points anywhere
    else would hand the bearer token to that host — and a page token can
    come from the agent, i.e. from prompt-injected message content.
    """
    base_url = httpx.URL(str(base))
    parts = urlsplit(url)
    if (
        parts.scheme.lower() != "https"
        or (parts.hostname or "").lower() != (base_url.host or "").lower()
        or parts.username is not None
        or parts.password is not None
        or (parts.port or 443) != (base_url.port or 443)
    ):
        raise ValueError(f"refusing to follow off-origin link: {url!r}")
    return url


_ODATA_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d{1,7})?)?(Z|[+-]\d{2}:\d{2})?)?",
    re.ASCII,
)


def odata_datetime(value: str) -> str:
    """Validate *value* as a bare OData date/DateTimeOffset literal.

    These are spliced into ``$filter`` unquoted (``receivedDateTime ge
    2025-01-01T00:00:00Z``), so anything beyond the timestamp itself —
    ``... or true`` — would become part of the expression.
    """
    if not _ODATA_DATETIME.fullmatch(value):
        raise ValueError(f"invalid timestamp: {value!r}")
    return value
