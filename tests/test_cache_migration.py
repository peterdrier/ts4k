"""Legacy JSON cache (index.json + bodies/) -> SQLite migration."""

from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from ts4k.state import cache


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(cache, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "_INDEX_FILE", tmp_path / "cache" / "index.json")
    monkeypatch.setattr(cache, "_BODIES_DIR", tmp_path / "cache" / "bodies")
    yield tmp_path
    cache.close()


def _entry(src="g", date="2026-02-20T10:00:00Z", **extra):
    return {
        "from": "alice@x.com", "subject": "Hi", "date": date, "source": src,
        "_schema_version": cache.SCHEMA_VERSION, "_mailbox": "gmail:me@x.com",
        "_cached_at": "2026-02-20T11:00:00Z", **extra,
    }


def _write_legacy(tmp_path, messages, bodies=None):
    cdir = tmp_path / "cache"
    (cdir / "bodies").mkdir(parents=True, exist_ok=True)
    (cdir / "index.json").write_text(
        json.dumps({"_meta": {"schema_version": 3}, "messages": messages}),
        encoding="utf-8",
    )
    for msg_id, body in (bodies or {}).items():
        name = msg_id.replace(":", "_") + ".json"
        (cdir / "bodies" / name).write_text(json.dumps({"body": body}), encoding="utf-8")
    return cdir


def test_migrates_headers_and_bodies(tmp_path):
    cdir = _write_legacy(
        tmp_path,
        {"g:1": _entry(), "g:2": _entry(thread_id="t1"), "o:3": _entry("o")},
        {"g:1": "body one", "o:3": "body three"},
    )
    assert cache.count() == 3
    assert cache.get_message("g:1")["body"] == "body one"
    assert cache.get_message("g:2", mailbox="gmail:me@x.com")["thread_id"] == "t1"
    assert cache.get_body("o:3") == "body three"
    # Legacy kept as a backup, out of the way.
    assert not (cdir / "index.json").exists()
    assert not (cdir / "bodies").exists()
    assert (cdir / "index.json.migrated").is_file()
    assert (cdir / "bodies.migrated" / "g_1.json").is_file()


def test_migration_is_idempotent(tmp_path):
    cdir = _write_legacy(tmp_path, {"g:1": _entry()}, {"g:1": "b"})
    assert cache.count() == 1
    # Re-running (legacy files restored from backup) changes nothing and
    # never clobbers the earlier backup.
    shutil.copy(cdir / "index.json.migrated", cdir / "index.json")
    shutil.copytree(cdir / "bodies.migrated", cdir / "bodies")
    assert cache.count() == 1
    assert cache.get_body("g:1") == "b"
    assert (cdir / "index.json.migrated.1").exists()


def test_existing_db_rows_win_over_legacy(tmp_path):
    cache.store_message("g:1", {**_entry(), "body": "new"}, provider="gmail",
                        mailbox="gmail:me@x.com")
    _write_legacy(tmp_path, {"g:1": _entry(subject="old")}, {"g:1": "old"})
    assert cache.get_body("g:1") == "new"
    assert cache.get_header("g:1")["subject"] == "Hi"


def test_interrupted_insert_leaves_legacy_and_retries(tmp_path, monkeypatch):
    cdir = _write_legacy(tmp_path, {"g:1": _entry(), "g:2": _entry()}, {"g:1": "b"})

    real = cache._header_row
    calls = {"n": 0}

    def boom(msg_id, entry):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt  # simulate a kill mid-import
        return real(msg_id, entry)

    monkeypatch.setattr(cache, "_header_row", boom)
    with pytest.raises(KeyboardInterrupt):
        cache.count()
    assert (cdir / "index.json").exists()  # nothing retired
    monkeypatch.setattr(cache, "_header_row", real)

    db = sqlite3.connect(cdir / "cache.db")
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0  # rolled back
    db.close()

    assert cache.count() == 2
    assert cache.get_body("g:1") == "b"
    assert not (cdir / "index.json").exists()


def test_interrupted_between_retirements(tmp_path, monkeypatch):
    """Index retired but bodies/ not (crash after first rename): re-run finishes."""
    cdir = _write_legacy(tmp_path, {"g:1": _entry()}, {"g:1": "b"})
    real = cache._retire

    def retire_once(path):
        if path.name == "bodies":
            raise OSError("simulated crash")
        real(path)

    monkeypatch.setattr(cache, "_retire", retire_once)
    assert cache.count() == 1
    assert (cdir / "bodies").exists()
    monkeypatch.setattr(cache, "_retire", real)

    assert cache.get_body("g:1") == "b"
    assert not (cdir / "bodies").exists()
    assert (cdir / "bodies.migrated").exists()


def test_empty_legacy(tmp_path):
    cdir = _write_legacy(tmp_path, {})
    assert cache.count() == 0
    assert (cdir / "index.json.migrated").exists()
    assert cache.stats()["total"] == 0


def test_corrupt_entries_are_skipped(tmp_path):
    cdir = _write_legacy(
        tmp_path,
        {
            "g:ok": _entry(),
            "g:notdict": "garbage",
            "g:badver": _entry(_schema_version="x", date=None),
            "": _entry(),
        },
        {"g:ok": "fine"},
    )
    (cdir / "bodies" / "g_badver.json").write_text("NOT JSON", encoding="utf-8")
    assert cache.has("g:ok")
    assert cache.get_body("g:ok") == "fine"
    assert not cache.has("g:notdict")
    assert not cache.has("g:badver")  # unparseable version -> stale, not a crash
    assert cache.get_body("g:badver") is None
    assert cache.stats()["stale"] == 1


def test_corrupt_index_file(tmp_path):
    cdir = tmp_path / "cache"
    cdir.mkdir()
    (cdir / "index.json").write_text("{ not json", encoding="utf-8")
    assert cache.count() == 0
    assert (cdir / "index.json.migrated").exists()


def test_stale_schema_entries_stay_stale(tmp_path):
    _write_legacy(tmp_path, {"g:old": _entry(_schema_version=2)})
    assert cache.get_header("g:old") is None
    assert cache.stats()["stale"] == 1
    assert cache.clear(stale_only=True) == 1


def test_unretirable_legacy_is_not_reimported_every_call(tmp_path, monkeypatch):
    _write_legacy(tmp_path, {"g:1": _entry()}, {"g:1": "b"})

    def stuck(path):
        raise OSError("locked by another program")

    calls = {"n": 0}
    real = cache._migrate_legacy

    def counting(conn):
        calls["n"] += 1
        real(conn)

    monkeypatch.setattr(cache, "_retire", stuck)
    monkeypatch.setattr(cache, "_migrate_legacy", counting)
    for _ in range(5):
        assert cache.count() == 1
    assert calls["n"] == 1
