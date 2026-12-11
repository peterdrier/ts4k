"""Media download store — local files fetched via ``ts4k get --media``.

Stores files under ``~/.config/ts4k/media/``. This is a new class of side
effect for ts4k (writing user-visible files outside its own config dir has
never happened before this), so downloads are confined to this one
directory rather than landing in the current working directory.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from pathlib import Path
from typing import BinaryIO

from ts4k.core.safe import clean_filename, safe_child_path

_CONFIG_DIR = Path(os.environ.get("TS4K_CONFIG_DIR", "~/.config/ts4k")).expanduser()
_MEDIA_DIR = _CONFIG_DIR / "media"

# Anything outside this set (including both path separators, "..", and
# drive-letter colons) is mapped to "_" so a crafted message ID can't
# steer the destination path outside the media directory.
_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9._-]")

# Email attachments are fetched by ts4k itself, so their size is ours to
# bound: checked against the listed size before downloading and again on
# every chunk written.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MAX_NAME = 120


def media_dir() -> Path:
    """Return the media directory, creating it on demand.

    Downloaded media is private, so the directory (and each file copied
    into it, see ``save_media``) is restricted to the owner. ``mkdir``'s
    ``mode`` is subject to umask and has no effect if the directory
    already exists, so permissions are fixed up explicitly afterward.
    """
    _MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(_MEDIA_DIR, 0o700)
    return _MEDIA_DIR


def save_media(src_path: str, msg_id: str) -> Path:
    """Copy a downloaded file from *src_path* into the ts4k media store.

    Named ``<safe-id>-<id-hash>-<original filename>`` so files from
    different messages never collide: sanitizing is lossy (``w:a@x`` and
    ``w:a_x``), and ``-`` can sit in either part, so the hash of the raw ID
    is what keeps names unique. Returns the absolute destination path.
    """
    dest = _dest_path(msg_id, Path(src_path).name)
    shutil.copy2(src_path, dest)
    if os.name != "nt":
        os.chmod(dest, 0o600)
    return dest


def _dest_path(msg_id: str, filename: str) -> Path:
    """The media-store path for *filename* from message *msg_id*."""
    # Graph IDs run to ~150 chars; the hash below is what keeps names unique,
    # so a prefix is enough to stay under the 255-char component limit.
    safe_id = _UNSAFE_ID_CHARS.sub("_", msg_id)[:40]
    id_hash = hashlib.sha256(msg_id.encode("utf-8")).hexdigest()[:8]
    # The filename comes from the sender: ":" would open an NTFS alternate
    # data stream, bidi overrides disguise the extension.
    safe_name = clean_filename(filename)
    if len(safe_name) > _MAX_NAME:  # keep the extension, stay under MAX_PATH
        stem, dot, ext = safe_name.rpartition(".")
        ext = ext[:16] if dot and stem else ""
        safe_name = safe_name[: _MAX_NAME - len(ext) - 1].rstrip(". ") or "file"
        safe_name += f".{ext}" if ext else ""
    return safe_child_path(media_dir(), f"{safe_id}-{id_hash}-{safe_name}").resolve()


def in_store(path: str | Path) -> bool:
    """True if *path* is already a file directly inside the media store."""
    return Path(path).resolve().parent == media_dir().resolve()


class AttachmentTooLarge(ValueError):
    """A download exceeded its size cap."""


class MediaWriter:
    """Stream an untrusted download into the media store, size-capped.

    Bytes go to a unique ``.part`` sibling that is renamed into place only once
    the whole file arrived within *max_bytes*; an oversize or failed
    download leaves nothing behind.  ``path`` is the final destination.
    """

    def __init__(
        self, msg_id: str, filename: str, max_bytes: int = MAX_ATTACHMENT_BYTES
    ) -> None:
        self.path = _dest_path(msg_id, filename)
        # Unique per writer: concurrent downloads of one attachment must not
        # share a temp file.
        self._part = safe_child_path(
            self.path.parent, f"{self.path.name}.{os.urandom(6).hex()}.part"
        )
        self._max = max_bytes
        self.size = 0
        self._fh: BinaryIO | None = None

    def __enter__(self) -> MediaWriter:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        self._fh = os.fdopen(os.open(self._part, flags, 0o600), "wb")
        return self

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self._max:
            raise AttachmentTooLarge(too_large_message(self._max))
        self._fh.write(chunk)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._fh.close()
        if exc_type is not None:
            self._part.unlink(missing_ok=True)
            return
        os.replace(self._part, self.path)
        if os.name != "nt":
            os.chmod(self.path, 0o600)


def check_attachment_index(index: int, items: list[tuple[str, int]]) -> str | None:
    """Error text for an out-of-range *index* over ``(name, size)`` items."""
    if 0 <= index < len(items):
        return None
    if not items:
        return "message has no attachments"
    listing = ", ".join(
        f"{i}:{clean_filename(str(name))} ({size}b)" for i, (name, size) in enumerate(items)
    )
    return f"attachment {index} out of range; message has {len(items)}: {listing}"


def too_large_message(limit: int) -> str:
    return f"attachment exceeds the {limit // (1024 * 1024)} MB download limit"
