"""The ProviderSpec registry is complete and its flags tell the truth."""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest

import ts4k.adapters
from ts4k import commands
from ts4k.adapters.base import BaseAdapter
from ts4k.core.levels import AccessLevel, scopes_for
from ts4k.state import cache

SPECS = commands.all_specs()
SPEC_IDS = [s.name for s in SPECS]

_MANAGE_METHODS = (
    "archive_message", "unarchive_message", "label_message", "unlabel_message",
    "mark_read", "mark_unread", "trash_message", "move_to_folder",
)

# Smallest config each factory accepts.  A new provider must add one here.
MINIMAL_CFG = {
    "gmail": {"email": "a@example.com"},
    "whatsapp": {},
    "o365": {"client_id": "cid"},
    "github": {"token": "ghp_x"},
    "http": {"url": "https://example.com/feed"},
    "gcal": {"email": "a@example.com", "calendar_id": "primary"},
    "o365cal": {"email": "a@example.com", "client_id": "cid"},
    "caldav": {"email": "a@icloud.com", "calendar_id": "/cal/1/"},
    "carddav": {"email": "a@icloud.com"},
}


def _implements(cls: type, method: str) -> bool:
    """True when *cls* really provides *method* (not BaseAdapter's raise)."""
    impl = getattr(cls, method, None)
    if impl is None:
        return False
    return getattr(BaseAdapter, method, None) is not impl


def _adapter_classes() -> set[type]:
    found = set()
    for mod in pkgutil.iter_modules(ts4k.adapters.__path__):
        module = importlib.import_module(f"ts4k.adapters.{mod.name}")
        for name, obj in vars(module).items():
            if (inspect.isclass(obj) and name.endswith("Adapter")
                    and obj.__module__ == module.__name__ and obj is not BaseAdapter):
                found.add(obj)
    return found


def test_every_adapter_class_has_a_spec():
    registered = {s.adapter_class for s in SPECS}
    missing = {c.__name__ for c in _adapter_classes() - registered}
    assert not missing, f"adapters without a ProviderSpec: {sorted(missing)}"


def test_names_and_aliases_are_unique():
    names = [s.name for s in SPECS]
    aliases = [a for s in SPECS for a in s.aliases]
    assert len(set(names)) == len(names)
    assert len(set(aliases)) == len(aliases)
    assert not set(names) & set(aliases)


def test_cacheable_flag_matches_the_cache():
    assert set(commands.providers_with("cacheable")) == set(cache.CACHEABLE_PROVIDERS)


def test_every_provider_with_oauth_scopes_has_a_spec():
    known = {s.name for s in SPECS}
    for provider in ("gmail", "o365", "gcal", "o365cal"):
        assert scopes_for(provider, AccessLevel.READONLY)
        assert provider in known


def test_minimal_configs_cover_every_spec():
    assert set(MINIMAL_CFG) == set(SPEC_IDS)


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_flags_match_adapter_methods(spec):
    cls = spec.adapter_class
    assert spec.calendar == hasattr(cls, "list_events")
    assert spec.contacts == hasattr(cls, "list_contacts")
    assert spec.messaging == (issubclass(cls, BaseAdapter) and not spec.calendar)
    assert spec.manage == any(_implements(cls, m) for m in _MANAGE_METHODS)
    assert spec.draft == _implements(cls, "create_draft")
    assert spec.media == _implements(cls, "download_media")
    assert spec.thread_ops == _implements(cls, "modify_thread")


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_factory_builds_the_registered_adapter(spec):
    adapter = spec.factory("x", {"provider": spec.name, **MINIMAL_CFG[spec.name]})
    assert isinstance(adapter, spec.adapter_class)
    assert callable(spec.health)


@pytest.mark.parametrize("spec", SPECS, ids=SPEC_IDS)
def test_make_adapter_only_builds_message_and_calendar_sources(spec):
    adapter = commands._make_adapter("x", {"provider": spec.name, **MINIMAL_CFG[spec.name]})
    if spec.messaging or spec.calendar:
        assert isinstance(adapter, spec.adapter_class)
    else:
        assert adapter is None


def test_get_spec_is_case_insensitive_and_rejects_unknowns():
    assert commands.get_spec("Gmail") is commands.get_spec("gmail")
    assert commands.get_spec("nope") is None
    assert commands.get_spec("") is None


def test_aliases_resolve_to_their_provider(ts4k_config):
    from ts4k.state import sources

    for spec in SPECS:
        sources.add(f"p_{spec.name}", provider=spec.name)
    for spec in SPECS:
        for alias in spec.aliases:
            assert commands._resolve_prefixes(alias) == [f"p_{spec.name}"]
