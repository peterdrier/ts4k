"""Message cache — local SQLite store for normalized messages.

One stdlib ``sqlite3`` database in WAL mode at ``<config>/cache/cache.db``:

- ``messages`` — one row per header; the full header dict is kept as JSON,
  with the fields we filter/aggregate on (source, mailbox, UTC date, thread,
  sender, subject, schema version) denormalized into indexed columns.
- ``bodies`` — full normalized body text keyed by message ID.
- ``messages_fts`` — FTS5 index over subject, sender and body, kept in sync
  by triggers.  Builds without FTS5 fall back to ``LIKE`` search.

Each call opens a short-lived connection (``busy_timeout`` + short
``BEGIN IMMEDIATE`` write transactions), so the cache is safe across the
MCP server's threads and concurrent CLI processes.  Nothing here builds a
filesystem path from a message ID.

The legacy JSON layout (``index.json`` + ``bodies/*.json``) is imported
automatically on first use and renamed to ``*.migrated`` once every entry
is verified present in the database.  The import is idempotent and safe to
re-run after an interruption.

Only adapters that make network round-trips (Gmail, O365) participate.
WhatsApp reads from a local SQLite DB and is excluded.

Rows carry the ``SCHEMA_VERSION`` they were written under.  When normalize
logic or cache format changes, bump ``SCHEMA_VERSION``; older rows are then
treated as cache misses.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from ts4k.core.tz import parse_utc
from ts4k.state._lock import file_lock

logger = logging.getLogger(__name__)

_CONFIG_DIR = Path(os.environ.get("TS4K_CONFIG_DIR", "~/.config/ts4k")).expanduser()
_CACHE_DIR = _CONFIG_DIR / "cache"
# Legacy JSON layout — read only by the one-time migration.
_INDEX_FILE = _CACHE_DIR / "index.json"
_BODIES_DIR = _CACHE_DIR / "bodies"

DB_NAME = "cache.db"

# 2: readable-body-mode work changed compact normalization output — nested
# tables inside layout wrappers now convert to pipe rows, and link dedup no
# longer duplicates emphasized url-as-text anchors. Entries cached under v1
# hold the old text and have no expiry, so without this bump an upgraded
# install serves the superseded body indefinitely.
# 3: entries now record the mailbox they came from (``_mailbox``), so a
# source prefix repointed at a different account can't surface the old
# account's cached messages (ts4k#87). Entries cached under v2 carry no
# mailbox identity to validate against, so they are discarded as stale.
# 4: the normalization-corpus fixes changed compact output again (sign-off,
# unsubscribe and security-alert stripping no longer swallow content; tables,
# forwards and inline replies survive). Bodies cached under v3 may hold the
# truncated text.
SCHEMA_VERSION = 4

# Providers that participate in caching (network-heavy adapters only).
# Prefixes are user-chosen (e.g. "oy", "gw"), so gating on the provider —
# passed in explicitly by callers, who already have it from source config —
# is what actually reflects "which adapters make network round-trips".
CACHEABLE_PROVIDERS = {"gmail", "o365"}

# Minimum free disk space required for preload operations.
MIN_FREE_BYTES = 5 * 1024 ** 3  # 5 GB

_BUSY_TIMEOUT_S = 15.0


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    msg_id TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL DEFAULT '',
    mailbox TEXT NOT NULL DEFAULT '',
    date_utc TEXT NOT NULL DEFAULT '',
    thread_id TEXT,
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    schema_version INTEGER NOT NULL DEFAULT 0,
    cached_at TEXT NOT NULL DEFAULT '',
    header TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_src_mbox_date
    ON messages(source, mailbox, date_utc);
CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages(thread_id);
CREATE INDEX IF NOT EXISTS ix_messages_sender ON messages(sender);
CREATE INDEX IF NOT EXISTS ix_messages_schema ON messages(schema_version);
CREATE INDEX IF NOT EXISTS ix_messages_date ON messages(date_utc);
-- Covering indexes so overview aggregates never touch the wide rows.
CREATE INDEX IF NOT EXISTS ix_messages_by_sender
    ON messages(source, sender, schema_version, mailbox, date_utc);
CREATE INDEX IF NOT EXISTS ix_messages_by_thread
    ON messages(source, thread_id, schema_version, mailbox, date_utc);
CREATE TABLE IF NOT EXISTS bodies (
    msg_id TEXT PRIMARY KEY,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    subject, sender, body, tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, subject, sender, body) VALUES (
        new.id, new.subject, new.sender,
        coalesce((SELECT body FROM bodies WHERE msg_id = new.msg_id), ''));
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF subject, sender ON messages BEGIN
    UPDATE messages_fts SET subject = new.subject, sender = new.sender
        WHERE rowid = new.id;
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    DELETE FROM messages_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS bodies_fts_ai AFTER INSERT ON bodies BEGIN
    UPDATE messages_fts SET body = new.body
        WHERE rowid = (SELECT id FROM messages WHERE msg_id = new.msg_id);
END;
CREATE TRIGGER IF NOT EXISTS bodies_fts_au AFTER UPDATE OF body ON bodies BEGIN
    UPDATE messages_fts SET body = new.body
        WHERE rowid = (SELECT id FROM messages WHERE msg_id = new.msg_id);
END;
CREATE TRIGGER IF NOT EXISTS bodies_fts_ad AFTER DELETE ON bodies BEGIN
    UPDATE messages_fts SET body = ''
        WHERE rowid = (SELECT id FROM messages WHERE msg_id = old.msg_id);
END;
"""

_FTS_TRIGGERS = (
    "messages_fts_ai", "messages_fts_au", "messages_fts_ad",
    "bodies_fts_ai", "bodies_fts_au", "bodies_fts_ad",
)

_UPSERT_HEADER = """
INSERT INTO messages (msg_id, source, mailbox, date_utc, thread_id, sender,
                      subject, schema_version, cached_at, header)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(msg_id) DO UPDATE SET
    source = excluded.source, mailbox = excluded.mailbox,
    date_utc = excluded.date_utc, thread_id = excluded.thread_id,
    sender = excluded.sender, subject = excluded.subject,
    schema_version = excluded.schema_version, cached_at = excluded.cached_at,
    header = excluded.header
"""

_INSERT_HEADER_IGNORE = """
INSERT OR IGNORE INTO messages (msg_id, source, mailbox, date_utc, thread_id,
                                sender, subject, schema_version, cached_at, header)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_UPSERT_BODY = """
INSERT INTO bodies (msg_id, body) VALUES (?, ?)
ON CONFLICT(msg_id) DO UPDATE SET body = excluded.body
"""

# When a header changes hands between mailboxes, drop the old account's body
# so it can't be served under the new header (ts4k#87).
_DROP_STALE_BODY = """
DELETE FROM bodies WHERE msg_id = ? AND EXISTS (
    SELECT 1 FROM messages WHERE msg_id = ? AND mailbox != ?)
"""


# ---------------------------------------------------------------------------
# Connection management
# ---------------------------------------------------------------------------

_fts5: bool | None = None
_init_guard = threading.Lock()
_initialized: set[str] = set()
# Legacy files already handled this process; an import whose files can't be
# retired is retried only when they change, not on every connection.
_legacy_seen: set[tuple] = set()


def fts5_available() -> bool:
    """True if this Python's SQLite build has the FTS5 extension."""
    global _fts5
    if _fts5 is None:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            _fts5 = True
        except sqlite3.OperationalError:
            _fts5 = False
        finally:
            probe.close()
    return _fts5


def _db_path() -> Path:
    return _CACHE_DIR / DB_NAME


def _pylower(value: Any) -> str:
    return str(value).lower() if value is not None else ""


def _restrict(path: Path) -> None:
    """Make the cache directory and DB owner-only (POSIX).

    The DB is created 0600 before SQLite opens it; SQLite gives the
    ``-wal``/``-shm`` sidecars the main file's mode.  Existing files are
    tightened too.
    """
    if os.name == "nt":
        return
    try:
        os.chmod(path.parent, 0o700)
    except PermissionError:  # a mounted directory we can write but don't own
        pass
    os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
    for name in (path, f"{path}-wal", f"{path}-shm"):
        if os.path.exists(name):
            os.chmod(name, 0o600)


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_S, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_S * 1000)}")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -32768")  # 32 MB page cache, on demand
    conn.create_function("pylower", 1, _pylower, deterministic=True)
    return conn


# Per-thread connection pool (small LRU keyed by DB path).  Reusing a
# connection avoids the WAL checkpoint SQLite runs whenever the last
# connection closes; a thread never shares its connections.
_POOL_SIZE = 4
_local = threading.local()


def _pool() -> OrderedDict[str, sqlite3.Connection]:
    pool = getattr(_local, "pool", None)
    if pool is None:
        pool = _local.pool = OrderedDict()
    return pool


def close() -> None:
    """Close this thread's pooled cache connections."""
    pool = _pool()
    while pool:
        pool.popitem()[1].close()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Yield this thread's connection to an initialized cache DB."""
    path = _db_path()
    key = str(path)
    pool = _pool()
    legacy = _legacy_signature()
    if (
        key not in _initialized
        or not path.exists()
        or (legacy is not None and legacy not in _legacy_seen)
    ):
        stale = pool.pop(key, None)
        if stale is not None and not path.exists():
            stale.close()  # DB file was removed underneath us
        elif stale is not None:
            pool[key] = stale
        path.parent.mkdir(parents=True, exist_ok=True)
        with _init_guard, file_lock(path):
            _restrict(path)
            conn = _open(path)
            try:
                _init_schema(conn)
                _migrate_legacy(conn)
            finally:
                conn.close()
            _initialized.add(key)
            if legacy is not None:
                _legacy_seen.add(legacy)
    conn = pool.get(key)
    if conn is None:
        conn = pool[key] = _open(path)
        while len(pool) > _POOL_SIZE:
            pool.popitem(last=False)[1].close()
    else:
        pool.move_to_end(key)
    yield conn


@contextmanager
def _write() -> Iterator[sqlite3.Connection]:
    """Yield a connection inside one short ``BEGIN IMMEDIATE`` transaction."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def _has_object(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ?", (name,)
    ).fetchone()
    return row is not None


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(_DDL)
    has_fts = _has_object(conn, "messages_fts")
    stale = conn.execute(
        "SELECT value FROM meta WHERE key = 'fts_stale'"
    ).fetchone()
    if fts5_available():
        if not has_fts or (stale and stale[0] == "1"):
            conn.execute("BEGIN IMMEDIATE")
            for stmt in _split_sql(_FTS_DDL):
                conn.execute(stmt)
            conn.execute("DELETE FROM messages_fts")
            conn.execute(
                "INSERT INTO messages_fts(rowid, subject, sender, body) "
                "SELECT m.id, m.subject, m.sender, coalesce(b.body, '') "
                "FROM messages m LEFT JOIN bodies b ON b.msg_id = m.msg_id"
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('fts_stale', '0')"
            )
            conn.execute("COMMIT")
    elif has_fts:
        # Opened by a build without FTS5: drop the sync triggers (they can't
        # run here) and rebuild the index next time FTS5 is available.
        for trig in _FTS_TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('fts_stale', '1')"
        )


def _split_sql(script: str) -> list[str]:
    """Split a DDL script into statements (triggers contain inner ``;``)."""
    stmts, buf = [], []
    for line in script.strip().splitlines():
        buf.append(line)
        joined = "\n".join(buf).strip()
        if joined.endswith(";") and (
            not joined.upper().startswith("CREATE TRIGGER") or joined.endswith("END;")
        ):
            stmts.append(joined)
            buf = []
    return stmts


def _use_fts(conn: sqlite3.Connection) -> bool:
    return fts5_available() and _has_object(conn, "messages_fts")


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------


def _utc_iso(value: Any) -> str:
    """Normalize a stored date to ``YYYY-MM-DDTHH:MM:SSZ`` (UTC); raw if unparseable."""
    if not value:
        return ""
    text = str(value)
    dt = parse_utc(text)
    if dt is None:
        return text
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _header_row(msg_id: str, entry: dict) -> tuple:
    tid = entry.get("thread_id")
    return (
        msg_id,
        str(entry.get("source", "") or ""),
        str(entry.get("_mailbox", "") or ""),
        _utc_iso(entry.get("date", "")),
        str(tid) if tid not in (None, "") else None,
        str(entry.get("from", "") or ""),
        str(entry.get("subject", "") or ""),
        _as_int(entry.get("_schema_version", 0)),
        str(entry.get("_cached_at", "") or ""),
        json.dumps(entry, ensure_ascii=False, default=str),
    )


def _new_entry(header: dict, mailbox: str) -> dict:
    entry = {k: v for k, v in header.items() if k != "body"}
    entry["_schema_version"] = SCHEMA_VERSION
    entry["_mailbox"] = mailbox
    entry["_cached_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return entry


def _mailbox_clause(mailboxes: dict[str, str] | None) -> tuple[str, list[Any]]:
    """SQL fragment dropping rows whose prefix now points at another mailbox."""
    if not mailboxes:
        return "", []
    marks = ", ".join("?" for _ in mailboxes)
    pairs = " OR ".join("(m.source = ? AND m.mailbox = ?)" for _ in mailboxes)
    params: list[Any] = list(mailboxes)
    for src, mbox in mailboxes.items():
        params += [src, mbox]
    return f" AND (m.source NOT IN ({marks}) OR {pairs})", params


# ---------------------------------------------------------------------------
# Legacy JSON migration
# ---------------------------------------------------------------------------


def _legacy_present() -> bool:
    return _INDEX_FILE.is_file() or _BODIES_DIR.is_dir()


def _legacy_signature() -> tuple | None:
    """Identity of the legacy files on disk (``None`` when there are none)."""
    sig = []
    for p in (_INDEX_FILE, _BODIES_DIR):
        try:
            st = p.stat()
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig) if any(sig) else None


def _retire(path: Path) -> None:
    """Rename a migrated legacy file/dir to ``<name>.migrated`` (never clobbers)."""
    target = path.with_name(path.name + ".migrated")
    n = 1
    while target.exists():
        target = path.with_name(f"{path.name}.migrated.{n}")
        n += 1
    os.rename(path, target)


def _read_legacy() -> tuple[dict[str, dict], dict[str, str]]:
    entries: dict[str, dict] = {}
    if _INDEX_FILE.is_file():
        try:
            data = json.loads(_INDEX_FILE.read_text(encoding="utf-8"))
            msgs = data.get("messages") if isinstance(data, dict) else None
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("legacy cache index unreadable, skipping: %s", exc)
            msgs = None
        if isinstance(msgs, dict):
            entries = {
                k: v for k, v in msgs.items()
                if isinstance(k, str) and k and isinstance(v, dict)
            }

    bodies: dict[str, str] = {}
    if _BODIES_DIR.is_dir() and entries:
        # Map existing files by stem rather than building paths from IDs.
        files = {f.stem: f for f in _BODIES_DIR.iterdir() if f.suffix == ".json"}
        for msg_id in entries:
            f = files.get(msg_id.replace(":", "_"))
            if f is None:
                continue
            try:
                body = json.loads(f.read_text(encoding="utf-8")).get("body")
            except (json.JSONDecodeError, OSError, UnicodeDecodeError, AttributeError):
                continue
            if isinstance(body, str):
                bodies[msg_id] = body
    return entries, bodies


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """Import ``index.json`` + ``bodies/`` once; retire them after verifying.

    Rows already in the database win (``INSERT OR IGNORE``), so re-running
    after an interrupted import is harmless.  The legacy files are renamed
    to ``*.migrated`` only after every importable entry is confirmed present.
    """
    if not _legacy_present():
        return
    entries, bodies = _read_legacy()

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            _INSERT_HEADER_IGNORE,
            (_header_row(mid, e) for mid, e in entries.items()),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO bodies(msg_id, body) VALUES (?, ?)",
            bodies.items(),
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")

    have_msgs = {r[0] for r in conn.execute("SELECT msg_id FROM messages")}
    have_bodies = {r[0] for r in conn.execute("SELECT msg_id FROM bodies")}
    missing = (set(entries) - have_msgs) | (set(bodies) - have_bodies)
    if missing:
        logger.warning(
            "legacy cache migration incomplete (%d missing); keeping JSON files",
            len(missing),
        )
        return

    for legacy in (_INDEX_FILE, _BODIES_DIR):
        if legacy.exists():
            try:
                _retire(legacy)
            except OSError as exc:
                logger.warning("could not retire legacy cache %s: %s", legacy, exc)
                return
    logger.info("migrated %d cached messages to %s", len(entries), _db_path())


# ---------------------------------------------------------------------------
# Write API
# ---------------------------------------------------------------------------


def _write_headers(items: Sequence[tuple[str, dict]]) -> None:
    """Upsert prepared ``(msg_id, entry)`` headers in one transaction."""
    with _write() as conn:
        for msg_id, entry in items:
            conn.execute(
                _DROP_STALE_BODY, (msg_id, msg_id, entry.get("_mailbox", ""))
            )
            conn.execute(_UPSERT_HEADER, _header_row(msg_id, entry))


def store_header(
    msg_id: str, header: dict, provider: str = "", mailbox: str = ""
) -> None:
    """Cache a message header (no body).

    *header* should contain at least ``from``, ``subject``, ``date``,
    ``source``.  The ``body`` key, if present, is stripped.

    *provider* is the source's configured provider (e.g. ``"gmail"``,
    ``"o365"``), supplied by the caller — cache.py never looks it up
    itself. Only providers in ``CACHEABLE_PROVIDERS`` are cached.

    *mailbox* is the stable identity of the account the header came from
    (e.g. the account email), independent of the user-chosen source
    prefix.  Read APIs invalidate entries whose stored mailbox doesn't
    match the caller's expectation (ts4k#87).
    """
    if provider.lower() not in CACHEABLE_PROVIDERS:
        return
    _write_headers([(msg_id, _new_entry(header, mailbox))])


def store_body(msg_id: str, body: str) -> None:
    """Cache a message body."""
    with _write() as conn:
        conn.execute(_UPSERT_BODY, (msg_id, body))


def store_message(
    msg_id: str, msg: dict, provider: str = "", mailbox: str = ""
) -> None:
    """Cache a full message (header + body in one transaction)."""
    if provider.lower() not in CACHEABLE_PROVIDERS:
        return
    entry = _new_entry(msg, mailbox)
    body = msg.get("body")
    with _write() as conn:
        conn.execute(_DROP_STALE_BODY, (msg_id, msg_id, mailbox))
        conn.execute(_UPSERT_HEADER, _header_row(msg_id, entry))
        if body:
            conn.execute(_UPSERT_BODY, (msg_id, body))


# ---------------------------------------------------------------------------
# Read API
# ---------------------------------------------------------------------------


def _hit(row: tuple | None, mailbox: str | None) -> dict | None:
    """Decode a ``(header, schema_version, mailbox)`` row, or None if stale/foreign."""
    if row is None or row[1] < SCHEMA_VERSION:
        return None
    if mailbox is not None and row[2] != mailbox:
        return None
    return json.loads(row[0])


def get_header(msg_id: str, mailbox: str | None = None) -> dict | None:
    """Return the cached header for *msg_id*, or ``None`` on miss/stale.

    When *mailbox* is given, an entry cached from a different mailbox is
    a miss — the prefix may have been repointed at another account since
    the entry was written (ts4k#87).
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT header, schema_version, mailbox FROM messages WHERE msg_id = ?",
            (msg_id,),
        ).fetchone()
    return _hit(row, mailbox)


def get_body(msg_id: str) -> str | None:
    """Return the cached body for *msg_id*, or ``None`` if not cached."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT body FROM bodies WHERE msg_id = ?", (msg_id,)
        ).fetchone()
    return row[0] if row else None


def get_message(msg_id: str, mailbox: str | None = None) -> dict | None:
    """Return full cached message (header + body), or ``None`` on miss."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT m.header, m.schema_version, m.mailbox, b.body "
            "FROM messages m LEFT JOIN bodies b ON b.msg_id = m.msg_id "
            "WHERE m.msg_id = ?",
            (msg_id,),
        ).fetchone()
    header = _hit(row[:3] if row else None, mailbox)
    if header is None:
        return None
    if row[3] is not None:
        return {**header, "body": row[3]}
    return header


def has(msg_id: str, mailbox: str | None = None) -> bool:
    """True if *msg_id* is in the cache and current schema."""
    return get_header(msg_id, mailbox=mailbox) is not None


# ---------------------------------------------------------------------------
# Query API
# ---------------------------------------------------------------------------


def list_headers(
    source: str | None = None,
    since: str | None = None,
    contact: str | None = None,
    mailboxes: dict[str, str] | None = None,
) -> list[dict]:
    """Return cached headers matching the filters, in insertion order.

    Parameters
    ----------
    source : str, optional
        Filter by source prefix (e.g. ``"g"``).
    since : str, optional
        ISO timestamp — only messages on or after this date.
    contact : str, optional
        Substring match on the ``from`` field (case-insensitive).
    mailboxes : dict, optional
        Mapping of source prefix to the mailbox identity that prefix
        currently points at.  Entries from a prefix present in the map
        but cached from a different mailbox are dropped (ts4k#87);
        prefixes absent from the map are not checked.
    """
    sql = "SELECT m.msg_id, m.header FROM messages m WHERE m.schema_version >= ?"
    params: list[Any] = [SCHEMA_VERSION]
    if source:
        sql += " AND m.source = ?"
        params.append(source)
    if since:
        sql += " AND m.date_utc >= ?"
        params.append(_utc_iso(since))
    if contact:
        sql += " AND instr(pylower(m.sender), ?) > 0"
        params.append(contact.lower())
    clause, mparams = _mailbox_clause(mailboxes)
    sql += clause + " ORDER BY m.id"
    with _connect() as conn:
        rows = conn.execute(sql, params + mparams).fetchall()
    return [{**json.loads(header), "id": msg_id} for msg_id, header in rows]


def count(source: str | None = None) -> int:
    """Return the number of current (non-stale) cached messages."""
    sql = "SELECT COUNT(*) FROM messages WHERE schema_version >= ?"
    params: list[Any] = [SCHEMA_VERSION]
    if source:
        sql += " AND source = ?"
        params.append(source)
    with _connect() as conn:
        return conn.execute(sql, params).fetchone()[0]


_WORD_RE = re.compile(r"\w+", re.UNICODE)


def fts_query(text: str) -> str | None:
    """Turn free user text into a safe FTS5 MATCH expression.

    Each word becomes a quoted prefix term (``"word"*``) and terms are
    ANDed, so FTS5 operators, quotes and column filters in user input are
    inert.  Returns ``None`` when *text* contains no searchable words.
    """
    words = _WORD_RE.findall(text or "")
    if not words:
        return None
    return " ".join('"' + w.replace('"', '""') + '"*' for w in words)


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_fts(
    query: str,
    *,
    sources: Iterable[str] | None = None,
    since: str | None = None,
    sender: str | None = None,
    mailboxes: dict[str, str] | None = None,
    limit: int | None = 20,
) -> list[dict]:
    """Full-text search over cached subject, sender and body; newest first.

    *query* is free user text (see :func:`fts_query`); an empty query lists
    the newest cached headers.  Without FTS5, each word must appear as a
    substring (``LIKE``) instead.  Returned dicts are headers plus ``id``.
    """
    words = _WORD_RE.findall(query or "")
    if (query or "").strip() and not words:
        return []

    sql = "SELECT m.msg_id, m.header FROM messages m"
    where = " WHERE m.schema_version >= ?"
    wparams: list[Any] = [SCHEMA_VERSION]
    with _connect() as conn:
        if words and _use_fts(conn):
            sql += " JOIN messages_fts f ON f.rowid = m.id"
            where += " AND messages_fts MATCH ?"
            wparams.append(fts_query(query))
        elif words:
            sql += " LEFT JOIN bodies b ON b.msg_id = m.msg_id"
            for w in words:
                like = f"%{_like_escape(w)}%"
                where += (
                    " AND (m.subject LIKE ? ESCAPE '\\' OR m.sender LIKE ? ESCAPE '\\'"
                    " OR coalesce(b.body, '') LIKE ? ESCAPE '\\')"
                )
                wparams += [like, like, like]
        if sources is not None:
            srcs = list(sources)
            where += f" AND m.source IN ({', '.join('?' for _ in srcs)})"
            wparams += srcs
        if since:
            where += " AND m.date_utc >= ?"
            wparams.append(_utc_iso(since))
        if sender:
            where += " AND instr(pylower(m.sender), ?) > 0"
            wparams.append(sender.lower())
        clause, mparams = _mailbox_clause(mailboxes)
        sql += where + clause + " ORDER BY m.date_utc DESC, m.id DESC"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        rows = conn.execute(sql, wparams + mparams).fetchall()
    return [{**json.loads(header), "id": msg_id} for msg_id, header in rows]


# Grouping keys for :func:`group_counts` — a fixed whitelist, never user text.
_GROUP_EXPRS = {
    "source": "m.source",
    "sender": "m.sender",
    "month": "substr(m.date_utc, 1, 7)",
}


def _overview_where(
    source: str | None,
    start: str | None,
    end: str | None,
    mailboxes: dict[str, str] | None,
    sender_terms: Sequence[str] | None,
) -> tuple[str, list[Any]]:
    where = " WHERE m.schema_version >= ?"
    params: list[Any] = [SCHEMA_VERSION]
    if source:
        where += " AND m.source = ?"
        params.append(source)
    if start:
        where += " AND m.date_utc >= ?"
        params.append(start)
    if end:
        where += " AND m.date_utc < ?"
        params.append(end)
    if sender_terms is not None:
        terms = list(sender_terms)
        if not terms:
            return where + " AND 0", params
        where += " AND (" + " OR ".join(
            "instr(pylower(m.sender), ?) > 0" for _ in terms
        ) + ")"
        params += [t.lower() for t in terms]
    clause, mparams = _mailbox_clause(mailboxes)
    return where + clause, params + mparams


def group_counts(
    keys: Sequence[str],
    *,
    source: str | None = None,
    start: str | None = None,
    end: str | None = None,
    mailboxes: dict[str, str] | None = None,
    sender_terms: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate current headers by *keys* (``source``/``sender``/``month``).

    Returns one dict per group with the key values plus ``count``,
    ``oldest`` and ``newest`` (UTC ISO, ``None`` if undated), ordered by each
    group's first-cached message.  *start*/*end* bound ``date_utc``
    (inclusive/exclusive); *sender_terms* keeps rows whose sender contains
    any term (case-insensitive).
    """
    exprs = [_GROUP_EXPRS[k] for k in keys]
    where, params = _overview_where(source, start, end, mailboxes, sender_terms)
    cols = ", ".join(exprs)
    sql = (
        f"SELECT {cols}, COUNT(*), MIN(NULLIF(m.date_utc, '')), "
        f"MAX(NULLIF(m.date_utc, '')) FROM messages m{where} "
        f"GROUP BY {cols} ORDER BY MIN(m.id)"
    )
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    n = len(keys)
    return [
        {**dict(zip(keys, r[:n])), "count": r[n], "oldest": r[n + 1], "newest": r[n + 2]}
        for r in rows
    ]


def thread_counts(
    *,
    source: str | None = None,
    start: str | None = None,
    end: str | None = None,
    mailboxes: dict[str, str] | None = None,
    top: int | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Count messages per thread.

    Returns ``(distinct_threads, rows)`` where *rows* are the *top* threads
    by count (ties keep first-cached order) as ``{"id", "subject", "count"}``;
    the subject is taken from each thread's first-cached message.
    """
    where, params = _overview_where(source, start, end, mailboxes, None)
    sql = (
        "SELECT m.thread_id, MIN(m.id), COUNT(*) FROM messages m"
        f"{where} AND m.thread_id IS NOT NULL AND m.thread_id != '' "
        "GROUP BY m.thread_id"
    )
    with _connect() as conn:
        groups = conn.execute(sql, params).fetchall()
        groups.sort(key=lambda g: g[1])
        ranked = sorted(groups, key=lambda g: g[2], reverse=True)[:top]
        subjects = dict(conn.execute(
            "SELECT id, subject FROM messages WHERE id IN "
            f"({', '.join('?' for _ in ranked)})",
            [g[1] for g in ranked],
        ).fetchall()) if ranked else {}
    return len(groups), [
        {"id": tid, "subject": subjects.get(first, ""), "count": n}
        for tid, first, n in ranked
    ]


# -- Per-sender aggregates (attendee / contact context) ---------------------
#
# Senders are stored as the raw ``from`` header ("Name <addr>" or "addr").
# Address terms match the whole field or an ``<addr>`` inside it, so
# "bob@x.com" never matches "jimbob@x.com".  SQLite's ``lower()`` folds
# ASCII only — terms are folded the same way so both sides agree.

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_lower(text: str) -> str:
    """Lower-case ASCII letters only (matches SQLite's built-in ``lower``)."""
    return text.translate(_ASCII_LOWER)


def sender_matches(sender: str, term: str) -> bool:
    """True if *sender* is address *term* (already :func:`ascii_lower`-ed)."""
    s = ascii_lower(sender)
    return s == term or f"<{term}>" in s


def matching_senders(terms: Sequence[str]) -> list[str]:
    """Distinct cached ``sender`` values matching any address in *terms*.

    Matches over the distinct senders (read from the sender index, no wide
    rows), so the per-term string tests run once per sender rather than
    once per message.  Stale or foreign-mailbox rows are not excluded here;
    :func:`sender_activity` and :func:`sender_threads` filter them.
    """
    terms = [t for t in dict.fromkeys(terms) if t]
    if not terms:
        return []
    match = " OR ".join("(s = ? OR instr(s, ?) > 0)" for _ in terms)
    params: list[Any] = []
    for t in terms:
        params += [t, f"<{t}>"]
    # OFFSET 0 keeps SQLite from flattening the subquery back into a
    # per-message scan.
    sql = (
        "SELECT sender FROM (SELECT sender, lower(sender) AS s FROM "
        f"(SELECT DISTINCT sender FROM messages LIMIT -1 OFFSET 0)) WHERE {match}"
    )
    with _connect() as conn:
        return [r[0] for r in conn.execute(sql, params).fetchall()]


def _in_list(values: Sequence[str]) -> str:
    return ", ".join("?" for _ in values)


def sender_activity(
    senders: Sequence[str], *, mailboxes: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Aggregate cached messages per ``(sender, source)`` for exact *senders*.

    Each row: ``sender``, ``source``, ``count``, ``unread`` (as last cached),
    ``last`` (UTC ISO or ``None``), and ``subject``/``thread_id`` of that
    newest message.
    """
    if not senders:
        return []
    clause, mparams = _mailbox_clause(mailboxes)
    # Bare columns next to a single MAX() come from the row holding the max.
    sql = (
        "SELECT m.sender, m.source, COUNT(*), "
        "SUM(coalesce(json_extract(m.header, '$.unread'), 0) = 1), "
        "MAX(NULLIF(m.date_utc, '')), m.subject, m.thread_id "
        f"FROM messages m WHERE m.sender IN ({_in_list(senders)}) "
        f"AND m.schema_version >= ?{clause} GROUP BY m.sender, m.source"
    )
    with _connect() as conn:
        rows = conn.execute(
            sql, [*senders, SCHEMA_VERSION, *mparams]
        ).fetchall()
    return [
        {"sender": r[0], "source": r[1], "count": r[2], "unread": r[3] or 0,
         "last": r[4], "subject": r[5] if r[4] else "", "thread_id": r[6] if r[4] else None}
        for r in rows
    ]


def sender_threads(
    senders: Sequence[str], *, mailboxes: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Threads containing messages from *senders*, newest first.

    Each row: ``source``, ``thread_id``, ``last`` (UTC ISO), ``subject`` of
    that newest message, ``count`` of messages from *senders* in it.
    """
    if not senders:
        return []
    clause, mparams = _mailbox_clause(mailboxes)
    sql = (
        "SELECT m.source, m.thread_id, MAX(NULLIF(m.date_utc, '')), m.subject, "
        f"COUNT(*) FROM messages m WHERE m.sender IN ({_in_list(senders)}) "
        f"AND m.schema_version >= ? AND m.thread_id IS NOT NULL "
        f"AND m.thread_id != ''{clause} "
        "GROUP BY m.source, m.thread_id ORDER BY 3 DESC"
    )
    with _connect() as conn:
        rows = conn.execute(sql, [*senders, SCHEMA_VERSION, *mparams]).fetchall()
    return [
        {"source": r[0], "thread_id": r[1], "last": r[2], "subject": r[3], "count": r[4]}
        for r in rows
    ]


def _db_bytes() -> int:
    total = 0
    for suffix in ("", "-wal"):
        p = _db_path().with_name(DB_NAME + suffix)
        if p.exists():
            total += p.stat().st_size
    return total


def stats() -> dict[str, Any]:
    """Return cache statistics.

    Returns a dict with ``total``, ``stale``, ``by_source``, ``bodies``,
    ``index_bytes`` (database size excluding body text), ``bodies_bytes``,
    ``oldest``, ``newest``, ``schema_version``.
    """
    with _connect() as conn:
        rows = conn.execute(
            "SELECT source, COUNT(*), MIN(NULLIF(date_utc, '')), "
            "MAX(NULLIF(date_utc, '')) FROM messages "
            "WHERE schema_version >= ? GROUP BY source",
            (SCHEMA_VERSION,),
        ).fetchall()
        stale = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE schema_version < ?",
            (SCHEMA_VERSION,),
        ).fetchone()[0]
        bodies_count, bodies_bytes = conn.execute(
            "SELECT COUNT(*), coalesce(SUM(length(CAST(body AS BLOB))), 0) FROM bodies"
        ).fetchone()

    by_source = {(src or "?"): n for src, n, _, _ in rows}
    oldest = min((r[2] for r in rows if r[2]), default=None)
    newest = max((r[3] for r in rows if r[3]), default=None)
    return {
        "total": sum(by_source.values()),
        "stale": stale,
        "by_source": by_source,
        "bodies": bodies_count,
        "index_bytes": max(_db_bytes() - bodies_bytes, 0),
        "bodies_bytes": bodies_bytes,
        "oldest": oldest,
        "newest": newest,
        "schema_version": SCHEMA_VERSION,
    }


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------


def _delete_ids(conn: sqlite3.Connection, ids: list[str]) -> None:
    conn.executemany("DELETE FROM bodies WHERE msg_id = ?", ((i,) for i in ids))
    conn.executemany("DELETE FROM messages WHERE msg_id = ?", ((i,) for i in ids))


def clear(source: str | None = None, stale_only: bool = False) -> int:
    """Remove cached messages.

    Parameters
    ----------
    source : str, optional
        Only clear messages from this source. ``None`` means all.
    stale_only : bool
        If True, only remove entries below the current schema version.

    Returns the number of entries removed.
    """
    sql = "SELECT msg_id FROM messages WHERE 1"
    params: list[Any] = []
    if stale_only:
        sql += " AND schema_version < ?"
        params.append(SCHEMA_VERSION)
    if source:
        sql += " AND source = ?"
        params.append(source)
    with _write() as conn:
        ids = [r[0] for r in conn.execute(sql, params)]
        _delete_ids(conn, ids)
        if not source and not stale_only:
            conn.execute("DELETE FROM bodies")  # orphan bodies too
    return len(ids)


def prune(
    max_age_days: int | None = None, max_bytes: int | None = None
) -> dict[str, int]:
    """Shrink the cache, then reclaim disk space.

    *max_age_days* drops messages dated more than N days ago (undated rows
    fall back to when they were cached).  *max_bytes* keeps only the newest
    messages whose stored header + body text fits in N bytes.

    Returns ``{"removed", "bytes_before", "bytes_after"}`` (database size).
    """
    before = _db_bytes()
    doomed: list[str] = []
    with _write() as conn:
        if max_age_days is not None:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(days=max_age_days)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            doomed += [r[0] for r in conn.execute(
                "SELECT msg_id FROM messages "
                "WHERE coalesce(NULLIF(date_utc, ''), cached_at) < ?",
                (cutoff,),
            )]
            _delete_ids(conn, doomed)
        if max_bytes is not None:
            over = [r[0] for r in conn.execute(
                "SELECT msg_id FROM (SELECT m.msg_id, SUM("
                "  length(CAST(m.header AS BLOB)) + "
                "  coalesce(length(CAST(b.body AS BLOB)), 0)"
                ") OVER (ORDER BY m.date_utc DESC, m.id DESC "
                "        ROWS UNBOUNDED PRECEDING) AS cum "
                "FROM messages m LEFT JOIN bodies b ON b.msg_id = m.msg_id) "
                "WHERE cum > ?",
                (max_bytes,),
            )]
            _delete_ids(conn, over)
            doomed += over
    if doomed:
        with _connect() as conn:
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return {"removed": len(doomed), "bytes_before": before, "bytes_after": _db_bytes()}


def check_disk_space() -> bool:
    """Return ``True`` if the cache directory has >= 5 GB free."""
    try:
        target = _CACHE_DIR if _CACHE_DIR.exists() else _CONFIG_DIR
        if not target.exists():
            target = Path.home()
        free = shutil.disk_usage(target).free
        return free >= MIN_FREE_BYTES
    except OSError:
        return True  # optimistic: don't block preload on inaccessible paths


# ---------------------------------------------------------------------------
# Batch API — accumulate header writes, flush once
# ---------------------------------------------------------------------------


class CacheBatch:
    """Context manager that batches ``store_header`` calls into one transaction.

    For preload loops where thousands of headers are cached per page, this
    writes each batch in a single short transaction instead of one per
    header.  Bodies are still written individually via ``store_body``.

    Usage::

        with CacheBatch() as cb:
            for entry in listing:
                cb.store_header(msg_id, entry, provider=provider)
            # one write transaction on exit

    Call ``flush()`` for an explicit mid-batch checkpoint.
    """

    def __init__(self) -> None:
        self._pending: list[tuple[str, dict]] | None = None

    def __enter__(self) -> CacheBatch:
        self._pending = []
        return self

    def __exit__(self, *exc: object) -> None:
        if self._pending:
            _write_headers(self._pending)
        self._pending = None

    def store_header(
        self, msg_id: str, header: dict, provider: str = "", mailbox: str = ""
    ) -> None:
        """Accumulate a header in memory (no disk write).

        *provider* and *mailbox* are supplied by the caller — see
        ``store_header`` at module scope for details.
        """
        if self._pending is None:
            raise RuntimeError("CacheBatch must be used as a context manager")

        if provider.lower() not in CACHEABLE_PROVIDERS:
            return
        self._pending.append((msg_id, _new_entry(header, mailbox)))

    def flush(self) -> None:
        """Write accumulated headers to disk without leaving the batch."""
        if self._pending is None:
            raise RuntimeError("CacheBatch must be used as a context manager")
        if self._pending:
            _write_headers(self._pending)
            self._pending = []
