"""Shared CLI helpers — secret redaction and ref tables."""

from __future__ import annotations

from pathlib import Path

from ts4k import state
from ts4k.state.refs import RefTable

# Source config keys holding a secret rather than a pointer to one. `src list`
# runs constantly in agent context and in terminal scrollback, so the value
# itself never gets printed — `bridge_token_file` (a path) still does.
# `header` (#31 HTTP sources) commonly carries "Authorization: Bearer ..."
# or an API key, so it's redacted the same way as the other credentials.
_SECRET_SOURCE_KEYS = frozenset({"bridge_token", "token", "header"})


def _shown(key: str, value: object) -> object:
    """Value to print for a source config field — secrets never print.

    Every place that echoes a source config goes through here; `src add` and
    `src list` both display the same entries, so redacting only one of them
    just moves where the key leaks.
    """
    return "<redacted>" if key in _SECRET_SOURCE_KEYS else value


# ---------------------------------------------------------------------------
# Ref table helpers
# ---------------------------------------------------------------------------


def _refs_path(key: str | None = None) -> "Path":
    """Path to the CLI refs file."""

    base = state.get_config_dir().path
    if key:
        return base / f"refs-{key}.json"
    return base / "refs.json"


def _suggest_ref_table(ref: str, current_key: str | None, cmd: str = "get") -> str:
    """Check other ref tables for the ref and suggest the right command."""
    base = state.get_config_dir().path

    # If agent used a key, check global
    if current_key is not None:
        rt = RefTable()
        rt.load(_refs_path(None))
        if rt.resolve(ref) is not None:
            return f" Found in global refs — try: ts4k {cmd} {ref}"

    # Check keyed tables
    for path in sorted(base.glob("refs-*.json")):
        k = path.stem.removeprefix("refs-")
        if k == current_key:
            continue
        rt = RefTable()
        rt.load(path)
        if rt.resolve(ref) is not None:
            return f" Found in key '{k}' — try: ts4k {cmd} -k {k} {ref}"

    return " Run 'whatsnew' or 'list' first."
