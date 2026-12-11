"""list --offline (FTS), cache prune, SQL overview helpers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from ts4k import cli, commands, offline
from ts4k.state import cache

GMAIL_BOX = "gmail:me@gmail.com"


@pytest.fixture
def cfg(ts4k_config):
    (ts4k_config / "sources.json").write_text(json.dumps({
        "g": {"provider": "gmail", "email": "me@gmail.com"},
        "o": {"provider": "o365", "mailbox": "me@corp.com"},
    }))
    yield ts4k_config
    cache.close()


def _store(mid, subject="Hello", body="", sender="alice@x.com", date=None,
           src="g", mailbox=GMAIL_BOX, provider="gmail"):
    date = date or "2026-03-01T10:00:00Z"
    cache.store_message(mid, {
        "id": mid, "source": src, "from": sender, "subject": subject,
        "date": date, "body": body,
    }, provider=provider, mailbox=mailbox)


def _ids(rows):
    return [r["id"] for r in rows]


class TestFtsSearch:
    def test_matches_subject_sender_body(self, cfg):
        _store("g:1", subject="Quarterly invoice")
        _store("g:2", body="please pay the invoice today")
        _store("g:3", sender="billing@invoices.example")
        _store("g:4", subject="lunch")
        assert sorted(_ids(cache.search_fts("invoice"))) == ["g:1", "g:2", "g:3"]

    def test_all_words_must_match_and_newest_first(self, cfg):
        _store("g:1", subject="invoice march", date="2026-03-01T00:00:00Z")
        _store("g:2", subject="invoice april", date="2026-04-01T00:00:00Z")
        _store("g:3", subject="march madness")
        assert _ids(cache.search_fts("invoice")) == ["g:2", "g:1"]
        assert _ids(cache.search_fts("march invoice")) == ["g:1"]

    @pytest.mark.parametrize("q", [
        '"', '""', "foo AND", "NEAR(a b", "*", "a OR", "subject:x", "-x",
        "^x", "(", "'; DROP TABLE messages; --", "\\", "%_",
    ])
    def test_hostile_input_never_raises(self, cfg, q):
        _store("g:1", subject="subject x a b foo")
        cache.search_fts(q)  # no sqlite3.OperationalError
        assert cache.count() == 1

    def test_punctuation_only_matches_nothing(self, cfg):
        _store("g:1")
        assert cache.search_fts("!!!") == []
        assert _ids(cache.search_fts("")) == ["g:1"]

    def test_fts_follows_body_updates_and_deletes(self, cfg):
        _store("g:1", body="alpha")
        assert _ids(cache.search_fts("alpha")) == ["g:1"]
        cache.store_body("g:1", "beta")
        assert cache.search_fts("alpha") == []
        assert _ids(cache.search_fts("beta")) == ["g:1"]
        cache.clear()
        assert cache.search_fts("beta") == []

    def test_like_fallback_without_fts5(self, cfg, monkeypatch):
        monkeypatch.setattr(cache, "_fts5", False)
        _store("g:1", body="Invoice 100%")
        _store("g:2", body="nothing")
        assert _ids(cache.search_fts("invoice")) == ["g:1"]
        assert cache.search_fts('"*') == []

    def test_fts_rebuilt_after_non_fts_build(self, cfg, monkeypatch):
        monkeypatch.setattr(cache, "_fts5", False)
        _store("g:1", body="gamma")
        cache.close()
        monkeypatch.setattr(cache, "_fts5", None)
        monkeypatch.setattr(cache, "_initialized", set())
        assert _ids(cache.search_fts("gamma")) == ["g:1"]

    def test_mailbox_and_source_filters(self, cfg):
        _store("g:1", subject="report")
        _store("g:2", subject="report", mailbox="gmail:old@gmail.com")
        _store("o:3", subject="report", src="o", provider="o365",
               mailbox="o365:me@corp.com")
        rows = cache.search_fts("report", mailboxes=commands._current_mailboxes())
        assert sorted(_ids(rows)) == ["g:1", "o:3"]
        assert _ids(cache.search_fts("report", sources=["o"])) == ["o:3"]


class TestListOffline:
    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("adapter contacted")
        monkeypatch.setattr(commands, "_make_adapter", boom)

    async def test_pipe_output_and_refs(self, cfg):
        _store("g:1", subject="Invoice due", sender="bob@acme.com")
        _store("g:2", subject="Lunch")
        res = await offline.list_offline(query="invoice")
        assert res.error is None
        assert "Invoice due" in res.output and "Lunch" not in res.output
        assert res.messages_processed == 1

    async def test_filters_stack(self, cfg):
        _store("g:1", subject="x", sender="bob@acme.com")
        _store("g:2", subject="x", sender="bob@other.com")
        _store("g:3", subject="x", sender="carol@acme.com",
               date="2020-01-01T00:00:00Z")
        res = await offline.list_offline(domain="acme.com", since="30000d")
        assert res.messages_processed == 2
        res = await offline.list_offline(sender="bob", domain="acme.com", count=5)
        assert res.messages_processed == 1
        res = await offline.list_offline(source="o")
        assert res.error

    def test_cli_flag(self, cfg, capsys):
        _store("g:1", subject="Offline hit")
        cli.main(["list", "--offline", "-q", "offline"])
        out = capsys.readouterr().out
        assert "Offline hit" in out


class TestPrune:
    def test_max_age_days(self, cfg):
        old = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _store("g:old", date=old, body="x" * 100)
        _store("g:new", date=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        r = cache.prune(max_age_days=365)
        assert r["removed"] == 1
        assert not cache.has("g:old") and cache.get_body("g:old") is None
        assert cache.has("g:new")

    def test_max_bytes_keeps_newest(self, cfg):
        for i in range(10):
            _store(f"g:{i}", date=f"2026-01-{i + 1:02d}T00:00:00Z", body="y" * 1000)
        r = cache.prune(max_bytes=4200)  # ~1.2 kB per row: 3 fit, 4 do not
        assert r["removed"] == 7
        assert sorted(_ids(cache.list_headers())) == ["g:7", "g:8", "g:9"]

    def test_cli(self, cfg, capsys):
        cli.main(["cache", "prune"])
        assert "Nothing to prune" in capsys.readouterr().out
        _store("g:1", date="2001-01-01T00:00:00Z")
        cli.main(["cache", "prune", "--max-age-days", "30"])
        assert "Pruned 1 cached messages" in capsys.readouterr().out

    def test_negative_bounds_are_refused(self, cfg):
        _store("g:1", date=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert offline.cache_prune(max_age_days=-5).startswith("Error")
        assert offline.cache_prune(max_bytes=-1).startswith("Error")
        assert cache.has("g:1")


def test_contacts_context_cli_exits_cleanly(cfg, capsys):
    """A sync handler must not be handed to asyncio.run (exit 1 after output)."""
    cli.main(["contacts", "context", "nobody"])
    assert capsys.readouterr().out.strip()


def test_media_path_fits_one_component_for_long_graph_ids(tmp_path, monkeypatch):
    from ts4k.state import media

    monkeypatch.setattr(media, "_MEDIA_DIR", tmp_path / "media")
    with media.MediaWriter("o:" + "A" * 152, "n" * 100 + ".pdf") as out:
        out.write(b"x")
    assert out.path.is_file() and len(out.path.name) < 200


class TestSenderResolverParity:
    def test_matches_commands_resolve_sender(self, cfg):
        from ts4k.state import contacts

        contacts.link("alice", "g:alice@x.com", "gw:al@y.com")
        contacts.link("bob", "bob@z.com")
        all_cfg = commands._ensure_sources()
        siblings = commands._sibling_prefixes(all_cfg)
        resolve = offline._sender_resolver(siblings)
        cases = [
            ("alice@x.com", "g"), ("g:alice@x.com", ""), ("bob@z.com", "o"),
            ("al@y.com", "g"), ("nobody@q.com", "g"), ("g:nobody@q.com", "g"),
            ("", "g"), (" alice@x.com", "g"),
        ]
        for frm, src in cases:
            assert resolve(frm, src) == commands._resolve_sender(frm, src, siblings), (frm, src)
