"""StateContext / PATH_REGISTRY — config-dir propagation can't silently miss a module."""

from __future__ import annotations

import importlib
import pkgutil
from pathlib import Path

import pytest

import ts4k.state as state_pkg
from ts4k import state


def _path_globals(mod) -> set[str]:
    return {
        name for name, val in vars(mod).items()
        if name.startswith("_") and name[1:].isupper() and isinstance(val, Path)
    }


def _state_modules():
    for info in pkgutil.iter_modules(state_pkg.__path__):
        yield info.name, importlib.import_module(f"ts4k.state.{info.name}")


@pytest.fixture(autouse=True)
def _restore_paths(monkeypatch):
    """set_config_dir patches globals; restore them after each test."""
    for name in state.PATH_REGISTRY:
        mod = importlib.import_module(f"ts4k.state.{name}")
        for attr in state.PATH_REGISTRY[name]:
            monkeypatch.setattr(mod, attr, getattr(mod, attr))
    yield
    state.reset()


def test_every_path_global_is_registered():
    """A state module with a module-level Path global must be in PATH_REGISTRY,
    with every such global listed — otherwise set_config_dir would miss it."""
    missing = {}
    for name, mod in _state_modules():
        globs = _path_globals(mod)
        registered = set(state.PATH_REGISTRY.get(name, {}))
        if globs - registered:
            missing[name] = sorted(globs - registered)
    assert not missing, f"Unregistered state path globals: {missing}"


def test_registry_entries_exist():
    for name, attrs in state.PATH_REGISTRY.items():
        mod = importlib.import_module(f"ts4k.state.{name}")
        for attr in attrs:
            assert isinstance(getattr(mod, attr), Path), f"{name}.{attr}"


def test_set_config_dir_patches_every_registered_path(tmp_path):
    state.set_config_dir(tmp_path, reason="test")
    ctx = state.StateContext(tmp_path)
    for name in state.PATH_REGISTRY:
        mod = importlib.import_module(f"ts4k.state.{name}")
        for attr, expected in ctx.paths(name).items():
            assert getattr(mod, attr) == expected, f"{name}.{attr}"
            assert expected == tmp_path or tmp_path in expected.parents


def test_set_config_dir_patches_cache_bodies_dir(tmp_path):
    """Regression: _apply_to_modules used to miss cache._BODIES_DIR."""
    from ts4k.state import cache

    state.set_config_dir(tmp_path, reason="test")
    assert cache._BODIES_DIR == tmp_path / "cache" / "bodies"


def test_context_scoped_modules_are_registered():
    assert set(state.CONTEXT_SCOPED) <= set(state.PATH_REGISTRY)


def test_server_context_patches_keyed_watermarks(tmp_path):
    """Regression: server._apply_context used to miss keyed_watermarks."""
    from ts4k.server import _apply_context
    from ts4k.state import contacts, keyed_watermarks

    state.set_config_dir(tmp_path, reason="test")
    _apply_context("ctx")
    ctx_dir = tmp_path / "contexts" / "ctx"
    assert keyed_watermarks._CONFIG_DIR == ctx_dir
    assert contacts._CONFIG_DIR == tmp_path

    keyed_watermarks.update("k", {"g": "2026-01-01T00:00:00Z"})
    assert (ctx_dir / "watermarks" / "k.json").exists()
