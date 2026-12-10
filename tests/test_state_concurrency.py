"""Real subprocesses hammer JSON state + the SQLite cache: no lost updates."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap

from ts4k.state import cache

WORKERS = 6
ITERATIONS = 30

_WORKER = textwrap.dedent('''
    import sys, time
    from pathlib import Path

    cfg, wid, n = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
    from ts4k import state
    state.set_config_dir(cfg, reason="test")
    from ts4k.state import (
        batch, cache, contacts, filters, keyed_watermarks, sources, stats, watermarks,
    )

    while not (cfg / "go").exists():  # start all workers together
        time.sleep(0.002)

    job = batch.create_job(f"w{wid}", "q")
    for i in range(n):
        tag = f"w{wid}-{i}"
        stats.record(command="l", source=f"w{wid}", bytes_in=1, bytes_out=2, messages=1)
        contacts.link("shared", f"g:{tag}@x.com")
        keyed_watermarks.update("k", {tag: "2026-01-01T00:00:00Z"})
        sources.add(f"p{wid}_{i}", provider="gmail", email=f"{tag}@x.com")
        filters.add_sender(f"{tag}@spam.com")
        watermarks.update(tag)
        batch.update_job(job, pages_fetched=i + 1)
        msg = {"source": "g", "from": "a@x.com", "subject": tag,
               "date": "2026-01-01T00:00:00Z", "body": tag}
        cache.store_message(f"g:{tag}", msg, provider="gmail", mailbox="m")
        cache.store_message("g:shared", msg, provider="gmail", mailbox="m")
    print(job)
''')


def test_concurrent_writers_lose_nothing(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text(_WORKER, encoding="utf-8")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    env = {**os.environ, "TS4K_CONFIG_DIR": str(cfg)}
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), str(cfg), str(w), str(ITERATIONS)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        for w in range(WORKERS)
    ]
    (cfg / "go").touch()
    jobs = []
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
        jobs.append(out.strip())

    total = WORKERS * ITERATIONS
    tags = {f"w{w}-{i}" for w in range(WORKERS) for i in range(ITERATIONS)}

    def load(name):
        return json.loads((cfg / name).read_text(encoding="utf-8"))

    st = load("stats.json")
    assert st["total_messages"] == total
    assert st["by_command"]["l"]["calls"] == total
    assert len(load("contacts.json")["shared"]) == total
    assert set(load("watermarks/k.json")) == tags
    assert len(load("sources.json")) == total
    assert len(load("filters.json")["skip_senders"]) == total
    assert set(load("watermarks.json")) == tags

    batch_jobs = load("batch.json")["jobs"]
    assert len(set(jobs)) == WORKERS
    assert all(batch_jobs[j]["pages_fetched"] == ITERATIONS for j in jobs)

    db = sqlite3.connect(cfg / "cache" / "cache.db")
    try:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == total + 1
        assert db.execute("SELECT COUNT(*) FROM bodies").fetchone()[0] == total + 1
        if cache.fts5_available():  # FTS rows track the messages table exactly
            fts = db.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
            assert fts == total + 1
    finally:
        db.close()
