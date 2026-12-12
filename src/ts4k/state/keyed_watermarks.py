"""Keyed watermark tracking — per-key, per-source last-seen timestamps.

Each key (e.g. "life", "peter") gets its own JSON file under
``~/.config/ts4k/watermarks/<key>.json``.  File-per-key avoids contention
between concurrent whatsnew calls with different keys.

File format::

    {
        "g": "2026-03-08T12:00:14Z",
        "o": "2026-03-08T01:19:33Z",
        "w": {"since": "2026-03-08T01:00:00Z", "delivered": {"w:123@lid/abc": "2026-03-08T01:00:00Z"}}
    }

An MCP ``--context`` points ``_SEED_DIR`` at the global config dir: a key the
context hasn't used yet starts from the global positions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_CONFIG_DIR = Path(os.environ.get("TS4K_CONFIG_DIR", "~/.config/ts4k")).expanduser()
_SEED_DIR = _CONFIG_DIR  # same as _CONFIG_DIR: nothing to seed from


def _wm_dir() -> Path:
    return _CONFIG_DIR / "watermarks"


def _key_file(key: str) -> Path:
    # *key* comes from the agent (MCP ``whatsnew``): "../sources" must not
    # reach sources.json.
    from ts4k.core.safe import safe_child_path
    return safe_child_path(_wm_dir(), f"{key}.json")


def _load(key: str) -> dict[str, Any]:
    return _read(_key_file(key))


def _read(f: Path) -> dict[str, Any]:
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _seed(key: str) -> None:
    """Create a context's file for *key* from the global one, exactly once."""
    from ts4k.core.safe import safe_child_path
    from ts4k.state._io import safe_write_json
    from ts4k.state._lock import file_lock

    target = _key_file(key)
    if _SEED_DIR == _CONFIG_DIR or target.is_file():
        return
    with file_lock(target):
        if target.is_file():
            return
        seed = safe_child_path(_SEED_DIR / "watermarks", f"{key}.json")
        # Written even when empty, so a global file that appears later can't
        # jump this context past messages it never saw.
        safe_write_json(target, _read(seed))


def get_all(key: str) -> dict[str, str]:
    """Return all per-source timestamps for *key*."""
    return snapshot(key)[0]


# A source can carry boundary IDs alongside its timestamp. Keep the legacy
# string representation for sources that need no extra state.
Delivered = dict[str, dict[str, str]]


def _unpack(data: dict[str, Any]) -> tuple[dict[str, str], Delivered]:
    stamps, seen = {}, {}
    for src, entry in data.items():
        if isinstance(entry, str):
            stamps[src] = entry
        elif isinstance(entry, dict) and isinstance(entry.get("since"), str):
            stamps[src] = entry["since"]
            values = entry.get("delivered")
            if isinstance(values, dict) and all(isinstance(d, str) for d in values.values()):
                seen[src] = values
    return stamps, seen


def snapshot(key: str) -> tuple[dict[str, str], Delivered]:
    """Read positions and the message IDs already shown in still-open windows."""
    _seed(key)
    return _unpack(_load(key))


def get(key: str, source: str) -> str | None:
    """Return the timestamp for *source* within *key*, or None."""
    return get_all(key).get(source)


def update(
    key: str, timestamps: dict[str, str], *,
    delivered: Delivered | None = None,
    expected: tuple[dict[str, str], Delivered] | None = None,
) -> None:
    """Merge *timestamps* into *key*'s watermark file."""
    from ts4k.state._io import safe_write_json
    from ts4k.state._lock import file_lock

    _seed(key)
    with file_lock(_key_file(key)):
        data = _load(key)
        current, seen = _unpack(data)
        for src, stamp in timestamps.items():
            # A slower concurrent poll must never overwrite a later position.
            if expected and (current.get(src), seen.get(src)) != (
                expected[0].get(src), expected[1].get(src)
            ):
                continue
            if delivered and delivered.get(src):
                data[src] = {"since": stamp, "delivered": delivered[src]}
            else:
                data[src] = stamp
        safe_write_json(_key_file(key), data)


def list_keys() -> list[str]:
    """Return all watermark key names."""
    d = _wm_dir()
    if not d.is_dir():
        return []
    return sorted(f.stem for f in d.glob("*.json"))
