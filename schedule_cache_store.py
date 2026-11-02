#!/usr/bin/env python3
"""Shared local SQLite store for the 시험 일정 보관함 (schedule cache).

Single source of truth, used by:
  - fetch-page: the ONLY automatic writer (upsert_cache_entry), triggered
    when a fetch finds a verified_official event with a label (table,
    dt/dd, or free text — not just tables).
  - notion-records: read-only (list_cache_entries), for
    list_record type="보관함". The model can no longer write to this
    store at all — there is no save path exposed to it.
  - schedule-watch: reads via list_cache_entries and writes only through
    upsert_cache_entry — the same function fetch-page uses, no separate
    write path.

WAL journal mode + a busy_timeout are set on every connection so the
three processes can access the database concurrently without "database
is locked" errors. The db file and its directory are chmod'd narrowly
(700/600) on every connection open, and this module is a plain sqlite3
wrapper — nothing here (or in any of the three tools above) serves this
file over HTTP.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

DATA_DIR = os.path.dirname(os.path.abspath(__file__)) + "/data"
DB_PATH = os.environ.get("SCHEDULE_CACHE_DB_PATH", os.path.join(DATA_DIR, "schedule_cache.db"))

# One process-local lock in addition to SQLite's own locking: the upsert
# is a read-then-write (check for an existing row, then insert/update),
# which needs to be atomic even against other threads in the *same*
# process (fetch-page's ThreadingHTTPServer). Cross-process safety comes
# from WAL mode + busy_timeout below.
_lock = threading.Lock()

# Column is named `grp` (not `group`, a SQL keyword) internally; every
# public function here takes/returns a `group` key instead, translated
# at the boundary.
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_name TEXT NOT NULL,
    grp TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    start TEXT,
    end TEXT,
    text TEXT,
    source TEXT,
    status TEXT NOT NULL DEFAULT '정상',
    last_checked TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(exam_name, grp, row, label)
);
CREATE TABLE IF NOT EXISTS schedule_cache_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_id INTEGER NOT NULL,
    exam_name TEXT NOT NULL,
    grp TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL,
    label TEXT NOT NULL,
    start TEXT,
    end TEXT,
    text TEXT,
    source TEXT,
    status TEXT,
    last_checked TEXT,
    changed_at TEXT NOT NULL
);
"""


def _chmod_quiet(path: str, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _ensure_data_dir() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    _chmod_quiet(DATA_DIR, 0o700)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """One-time migration for a database created before `grp` existed.
    schedule_cache's uniqueness used to be (exam_name, row, label); a page
    with no table at all (e.g. a plain exam-info page with several exam
    blocks, each only distinguished by its heading) has no `row` to rely
    on, so `grp` joined the key to keep those blocks from colliding."""
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(schedule_cache)").fetchall()}
    if not existing or "grp" in existing:
        return
    conn.executescript("ALTER TABLE schedule_cache RENAME TO schedule_cache_old;")
    conn.executescript(SCHEMA)
    conn.execute(
        """INSERT INTO schedule_cache
           (id, exam_name, grp, row, label, start, end, text, source, status, last_checked, created_at, updated_at)
           SELECT id, exam_name, '', row, label, start, end, text, source, status, last_checked, created_at, updated_at
           FROM schedule_cache_old"""
    )
    conn.execute("DROP TABLE schedule_cache_old")

    hist_cols = {r["name"] for r in conn.execute("PRAGMA table_info(schedule_cache_history)").fetchall()}
    if hist_cols and "grp" not in hist_cols:
        conn.execute("ALTER TABLE schedule_cache_history ADD COLUMN grp TEXT NOT NULL DEFAULT ''")
    conn.commit()


def get_connection() -> sqlite3.Connection:
    _ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    _migrate_schema(conn)
    conn.executescript(SCHEMA)
    conn.commit()
    _chmod_quiet(DB_PATH, 0o600)
    for suffix in ("-wal", "-shm"):
        _chmod_quiet(DB_PATH + suffix, 0o600)
    return conn


def now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def today_iso() -> str:
    return datetime.now(KST).date().isoformat()


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["group"] = d.pop("grp")
    return d


def upsert_cache_entry(
    exam_name: str,
    row: str,
    label: str | None,
    group: str | None = None,
    start: str | None = None,
    end: str | None = None,
    text: str | None = None,
    source: str | None = None,
    status: str = "정상",
) -> dict:
    """Insert or update a 보관함 entry keyed by (exam_name, group, row,
    label). On an update that actually changes start/end/text/source/
    status, the row's prior values are snapshotted into
    schedule_cache_history first, so the change can be undone by hand. A
    call that matches the existing row's values exactly just refreshes
    last_checked/updated_at, with no history row (so a daily re-check
    with no real change doesn't pile up identical history entries) — its
    action is "unchanged".
    Returns {"action": "created"|"updated"|"unchanged", "id": <row id>}.
    """
    group = group or ""
    label = label or ""
    ts = now_iso()
    checked = today_iso()

    with _lock:
        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT * FROM schedule_cache WHERE exam_name = ? AND grp = ? AND row = ? AND label = ?",
                (exam_name, group, row, label),
            ).fetchone()

            if existing:
                unchanged = (
                    existing["start"] == start and existing["end"] == end
                    and existing["text"] == text and existing["source"] == source
                    and existing["status"] == status
                )
                if not unchanged:
                    conn.execute(
                        """INSERT INTO schedule_cache_history
                           (cache_id, exam_name, grp, row, label, start, end, text, source, status, last_checked, changed_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            existing["id"], existing["exam_name"], existing["grp"], existing["row"], existing["label"],
                            existing["start"], existing["end"], existing["text"], existing["source"],
                            existing["status"], existing["last_checked"], ts,
                        ),
                    )
                conn.execute(
                    """UPDATE schedule_cache
                       SET start = ?, end = ?, text = ?, source = ?, status = ?, last_checked = ?, updated_at = ?
                       WHERE id = ?""",
                    (start, end, text, source, status, checked, ts, existing["id"]),
                )
                action, row_id = ("unchanged" if unchanged else "updated"), existing["id"]
            else:
                cur = conn.execute(
                    """INSERT INTO schedule_cache
                       (exam_name, grp, row, label, start, end, text, source, status, last_checked, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (exam_name, group, row, label, start, end, text, source, status, checked, ts, ts),
                )
                action, row_id = "created", cur.lastrowid

            conn.commit()
            return {"action": action, "id": row_id}
        finally:
            conn.close()


def list_cache_entries(exam_name: str | None = None) -> list[dict]:
    """All columns for every row, each with a `group` key (translated
    from the `grp` column). `exam_name`, when given, is a case-sensitive
    substring match (e.g. "HSK" matches "HSK 지필" and "HSK IBT"), not an
    exact match — so a model doesn't need to know a page's exact saved
    name to look it up. Ordered by exam_name/group/row/label for stable
    output."""
    with _lock:
        conn = get_connection()
        try:
            if exam_name is not None:
                cur = conn.execute(
                    "SELECT * FROM schedule_cache WHERE exam_name LIKE ? ESCAPE '\\' "
                    "ORDER BY exam_name, grp, row, label",
                    (f"%{_escape_like(exam_name)}%",),
                )
            else:
                cur = conn.execute("SELECT * FROM schedule_cache ORDER BY exam_name, grp, row, label")
            return [_row_to_dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
