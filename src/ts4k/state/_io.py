"""Atomic JSON write helper shared by all state modules.

Uses ``tempfile.mkstemp`` + ``os.replace`` to ensure writes are atomic on
both POSIX and Windows NTFS.  A crash mid-write leaves the previous file
intact rather than a truncated (corrupt) one.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def _replace(tmp: str, path: Path) -> None:
    """``os.replace`` that rides out a concurrent reader on Windows.

    Windows refuses to replace a file another process has open (a plain
    ``open()`` doesn't share delete access), so an unlocked reader can make
    a locked writer's swap fail with ``PermissionError``.  Readers hold the
    file for microseconds; retry briefly before giving up.
    """
    for _ in range(200):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if os.name != "nt":
                raise
            time.sleep(0.005)
    os.replace(tmp, path)


def safe_write_text(path: Path, text: str) -> None:
    """Atomically write *text* to *path*.

    Same temp-file + ``os.replace`` dance as :func:`safe_write_json`, for
    callers that already hold serialized content (e.g. the MSAL token
    cache).  A concurrent or crashed writer can never leave a partially
    written file — in particular, a shorter write can't leave the tail of
    a longer previous version behind (ts4k#104).
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def safe_write_json(
    path: Path,
    data: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
) -> None:
    """Atomically write *data* as JSON to *path*.

    - Creates parent directories as needed.
    - Writes to a temp file in the same directory, then ``os.replace`` for
      atomic swap (same-filesystem guarantee).
    - Cleans up the temp file on any failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, sort_keys=sort_keys)
            f.write("\n")
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_secret_atomic(path: Path, text: str) -> None:
    """Atomically write a credential file readable only by its owner.

    POSIX: the temp file is created ``0600`` via ``os.open`` (so the secret
    is never on disk with looser bits, whatever the umask) and re-tightened
    with ``fchmod``, fsynced, then swapped in with ``os.replace`` — which
    also replaces a pre-existing file that had looser permissions.

    Windows has no mode bits beyond read-only; NTFS ACLs inherited from the
    user's profile directory already restrict access.  There it is a plain
    atomic temp-file + ``os.replace`` with no POSIX-only calls.

    A crashed or concurrent writer can never leave a torn token file: a
    reader sees either the old content or the new, never a mix.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per call, so concurrent writers never share a temp file.
    tmp = path.parent / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            if hasattr(os, "fchmod") and os.name != "nt":
                os.fchmod(f.fileno(), 0o600)
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _replace_with_retry(src: Path, dst: Path) -> None:
    """``os.replace`` that tolerates Windows' transient sharing violations.

    On Windows, replacing a file another process (or thread) is reading or
    replacing at that instant fails with ``PermissionError`` rather than
    waiting.  The swap is still atomic once it succeeds, so a short retry
    turns a spurious failure under concurrent refreshes into a clean write.
    """
    import time

    for attempt in range(50):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 49:
                raise
            time.sleep(0.01)
