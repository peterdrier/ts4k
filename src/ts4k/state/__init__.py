"""ts4k state — centralized config directory resolution.

Resolution order (first match wins):
1. ``TS4K_CONFIG_DIR`` env var  →  reason: ``"env"``
2. ``.ts4k/`` in cwd            →  reason: ``"local"``
3. ``~/.config/ts4k/``          →  reason: ``"default"``

Call :func:`get_config_dir` to lazily resolve, or :func:`set_config_dir` to
override and propagate to all state modules.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ConfigDir:
    """Resolved config directory with provenance."""

    path: Path
    reason: str  # "env", "local", "default", "local-flag", "context", "test"


_current: ConfigDir | None = None


def resolve_config_dir() -> ConfigDir:
    """Resolve the config directory using the three-tier chain.

    Does NOT cache — use :func:`get_config_dir` for the cached version.
    """
    env = os.environ.get("TS4K_CONFIG_DIR")
    if env:
        return ConfigDir(path=Path(env).expanduser(), reason="env")

    local = Path.cwd() / ".ts4k"
    if local.is_dir():
        return ConfigDir(path=local, reason="local")

    return ConfigDir(path=Path.home() / ".config" / "ts4k", reason="default")


def get_config_dir() -> ConfigDir:
    """Return the cached config directory, resolving on first call."""
    global _current
    if _current is None:
        _current = resolve_config_dir()
    return _current


def set_config_dir(path: Path, reason: str = "override") -> ConfigDir:
    """Override the config directory and propagate to all state modules.

    Returns the new :class:`ConfigDir`.
    """
    global _current
    _current = ConfigDir(path=path, reason=reason)
    _apply_to_modules(path)
    return _current


# Every path-bearing module global in ``ts4k.state``, as module ->
# {global name: path relative to the config dir}.  This is the ONLY place
# that knows how state paths derive from the config dir; tests fail if a
# state module grows a ``Path`` global that isn't listed here.
PATH_REGISTRY: dict[str, dict[str, str]] = {
    "batch": {"_CONFIG_DIR": ".", "_BATCH_FILE": "batch.json"},
    "cache": {
        "_CONFIG_DIR": ".",
        "_CACHE_DIR": "cache",
        "_INDEX_FILE": "cache/index.json",
        "_BODIES_DIR": "cache/bodies",
    },
    "contacts": {"_CONFIG_DIR": ".", "_CONTACTS_FILE": "contacts.json"},
    "filters": {"_CONFIG_DIR": ".", "_FILTERS_FILE": "filters.json"},
    "keyed_watermarks": {"_CONFIG_DIR": ".", "_SEED_DIR": "."},
    "media": {"_CONFIG_DIR": ".", "_MEDIA_DIR": "media"},
    "meters": {"_CONFIG_DIR": ".", "_METERS_FILE": "meters.json"},
    "settings": {"_CONFIG_DIR": ".", "_SETTINGS_FILE": "settings.json"},
    "sources": {"_CONFIG_DIR": ".", "_SOURCES_FILE": "sources.json"},
    "stats": {"_CONFIG_DIR": ".", "_STATS_FILE": "stats.json"},
    "watermarks": {"_CONFIG_DIR": ".", "_WM_FILE": "watermarks.json"},
}

# Modules an MCP ``--context`` rescopes to ``<config>/contexts/<name>/``;
# sources, contacts, filters and the cache stay global.
CONTEXT_SCOPED: tuple[str, ...] = ("keyed_watermarks", "stats", "watermarks")


@dataclass(frozen=True)
class StateContext:
    """One config dir and every state path derived from it."""

    config_dir: Path

    def paths(self, module: str) -> dict[str, Path]:
        """Return ``{global name: path}`` for a registered state *module*."""
        return {
            name: self.config_dir if rel == "." else self.config_dir / rel
            for name, rel in PATH_REGISTRY[module].items()
        }

    def apply(self, modules: tuple[str, ...] | None = None) -> None:
        """Patch the path globals of *modules* (default: all registered)."""
        import importlib

        for module in modules or tuple(PATH_REGISTRY):
            mod = importlib.import_module(f"ts4k.state.{module}")
            for name, path in self.paths(module).items():
                setattr(mod, name, path)


def _apply_to_modules(config_dir: Path) -> None:
    """Patch ``_CONFIG_DIR`` and derived paths on all state modules."""
    StateContext(config_dir).apply()


def reset() -> None:
    """Clear cached state. Intended for tests."""
    global _current
    _current = None
