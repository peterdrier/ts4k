"""50k-message synthetic benchmark: FTS search and overview stay under 100 ms.

Measures warm query time (best of several runs) against a prebuilt cache —
DB construction is excluded.  Runs in the default suite; ``-s`` prints the
measured numbers.
"""

from __future__ import annotations

import json
import random
import time

import pytest

from ts4k import commands, state
from ts4k.state import cache

N_MESSAGES = 50_000
BUDGET_MS = 100.0

_WORDS = (
    "project meeting update report budget review contract travel lunch team "
    "deadline invoice payment schedule notes draft proposal design launch "
    "customer support release planning agenda summary follow quarterly "
    "renewal shipment order account security password reminder event"
).split()


def _build(config_dir) -> None:
    rnd = random.Random(1234)
    sources_cfg = {
        "g": {"provider": "gmail", "email": "me@gmail.com"},
        "gw": {"provider": "gmail", "email": "me@work.com"},
        "o": {"provider": "o365", "mailbox": "me@corp.com"},
    }
    (config_dir / "sources.json").write_text(json.dumps(sources_cfg))
    contacts_map = {
        f"person{i}": [f"g:sender{i}@example{i % 40}.com"] for i in range(60)
    }
    (config_dir / "contacts.json").write_text(json.dumps(contacts_map))
    mailboxes = commands._current_mailboxes()

    senders = [f"sender{i}@example{i % 40}.com" for i in range(2_000)]
    weights = [1.0 / (i + 1) for i in range(len(senders))]
    picked = rnd.choices(senders, weights, k=N_MESSAGES)  # Zipf-ish senders
    prefixes = list(sources_cfg)
    headers, bodies = [], []
    for i in range(N_MESSAGES):
        src = prefixes[i % 3]
        ts = 1_700_000_000 + rnd.randrange(3 * 365 * 86400)
        date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        subject = " ".join(rnd.choices(_WORDS, k=5))
        mid = f"{src}:m{i:06d}"
        headers.append((mid, {
            "id": mid, "source": src, "date": date, "subject": subject,
            "from": picked[i],
            "thread_id": f"t{rnd.randrange(8_000)}",
        }))
        bodies.append((mid, " ".join(rnd.choices(_WORDS, k=30))))

    now = "2026-01-01T00:00:00Z"
    rows = [
        cache._header_row(mid, {
            **h, "_schema_version": cache.SCHEMA_VERSION,
            "_mailbox": mailboxes[h["source"]], "_cached_at": now,
        })
        for mid, h in headers
    ]
    # Bodies first, so each header's insert trigger indexes it in one pass.
    with cache._write() as conn:
        conn.executemany(cache._UPSERT_BODY, bodies)
        conn.executemany(cache._INSERT_HEADER_IGNORE, rows)


@pytest.fixture(scope="module")
def big_cache(tmp_path_factory):
    config_dir = tmp_path_factory.mktemp("bench")
    mp = pytest.MonkeyPatch()
    mp.setenv("TS4K_CONFIG_DIR", str(config_dir))
    for name, attrs in state.PATH_REGISTRY.items():
        mod = __import__(f"ts4k.state.{name}", fromlist=["_"])
        for attr in attrs:
            mp.setattr(mod, attr, getattr(mod, attr))
    state.set_config_dir(config_dir, reason="test")
    t0 = time.perf_counter()
    _build(config_dir)
    print(f"\n[bench] built {N_MESSAGES} msgs in {time.perf_counter() - t0:.1f}s")
    yield config_dir
    cache.close()
    mp.undo()
    state.reset()


def _best_ms(fn, runs: int = 5) -> float:
    fn()  # warm
    best = float("inf")
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        best = min(best, (time.perf_counter() - t) * 1000)
    return best


@pytest.mark.benchmark
def test_fts_search_under_budget(big_cache):
    assert cache.count() == N_MESSAGES
    hits = cache.search_fts("invoice payment", limit=20)
    assert len(hits) == 20
    ms = _best_ms(lambda: cache.search_fts("invoice payment", limit=20))
    ms_rare = _best_ms(lambda: cache.search_fts("sender1999", limit=20))
    print(f"\n[bench] FTS search: {ms:.1f} ms (common terms), {ms_rare:.1f} ms (rare)")
    assert ms < BUDGET_MS
    assert ms_rare < BUDGET_MS


@pytest.mark.benchmark
def test_overview_under_budget(big_cache):
    out = commands.overview()
    assert "50000" in out or "50,000" in out
    ms = _best_ms(lambda: commands.overview())
    ms_src = _best_ms(lambda: commands.overview(source="g"))
    ms_contact = _best_ms(lambda: commands.overview(contact="person1"))
    print(
        f"\n[bench] overview: top {ms:.1f} ms, source {ms_src:.1f} ms, "
        f"contact {ms_contact:.1f} ms"
    )
    assert ms < BUDGET_MS
    assert ms_src < BUDGET_MS
    assert ms_contact < BUDGET_MS


@pytest.mark.benchmark
def test_contact_context_under_budget(big_cache):
    """Attendee context and dossiers aggregate in SQL, never scan headers in Python."""
    from ts4k import enrich

    # Heavy (Zipf head) and rare senders, linked and unlinked, plus a miss.
    attendees = [f"sender{i}@example{i % 40}.com" for i in (0, 1, 2, 5, 17, 59, 300, 1999)]
    attendees += ["nobody@nowhere.example", "PERSON3"]
    rows = enrich.attendee_context(attendees)
    assert rows[0]["who"] == "person0" and rows[0]["count"] > 1000
    assert rows[0]["last"] and rows[0]["subject"]
    dossier = enrich.contact_dossier("person1")
    assert dossier["count"] > 0 and dossier["threads"]

    ms = _best_ms(lambda: enrich.attendee_context(attendees))
    ms_dossier = _best_ms(lambda: enrich.contact_dossier("person1"))
    print(f"\n[bench] attendee context (10): {ms:.1f} ms, dossier: {ms_dossier:.1f} ms")
    assert ms < BUDGET_MS
    assert ms_dossier < BUDGET_MS
