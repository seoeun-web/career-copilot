#!/usr/bin/env python3
"""Shared local SQLite store for the 시험 일정 보관함 (schedule cache), its
변경 알림 (change notification) log, and its 학습된 경로 (learned route)
table.

Single source of truth, used by:
  - fetch-page: the ONLY automatic writer of 보관함 (upsert_cache_entry),
    triggered when a fetch finds a verified_official event with a label
    (table, dt/dd, or free text — not just tables). Also the primary
    writer of 학습된 경로 (save_learned_route/touch_learned_route_success/
    delete_learned_route — see that section's docstring). Never touches
    변경 알림.
  - notion-records: read-only for all three — list_cache_entries for
    list_record type="보관함", list_unread_change_log/mark_change_log_read
    for type="변경 알림", list_learned_routes for type="학습 경로" (the only
    write it ever makes is flipping 변경 알림's `read` flag). The model
    can't write 보관함 or 학습된 경로 at all, and can only mark 변경 알림
    rows read, never create them.
  - schedule-watch: reads 보관함 via list_cache_entries and writes it only
    through upsert_cache_entry — the same function fetch-page uses, no
    separate write path. It's the only writer of 변경 알림
    (add_change_log_entry), once per detected date change or newly
    confirmed check failure, and the only caller of
    record_learned_route_failure/delete_learned_route for a 학습된 경로
    that fails to even read across consecutive daily runs.
  - exam_status (per-exam complete flag): written only by fetch-page
    (set_exam_status), read by schedule-watch (re-explores complete=false
    exams) and notion-records (list_record type="보관함").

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
from datetime import datetime, timedelta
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
# at the boundary. Same for `grp_hint` / `group_hint`.
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_name TEXT NOT NULL,
    grp TEXT NOT NULL DEFAULT '',
    grp_hint TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    start TEXT,
    end TEXT,
    text TEXT,
    source TEXT,
    status TEXT NOT NULL DEFAULT '정상',
    year_known INTEGER,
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
    grp_hint TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL,
    label TEXT NOT NULL,
    start TEXT,
    end TEXT,
    text TEXT,
    source TEXT,
    status TEXT,
    year_known INTEGER,
    last_checked TEXT,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_name TEXT NOT NULL,
    grp TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    old_text TEXT,
    new_text TEXT,
    status TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS exam_status (
    exam_name TEXT PRIMARY KEY,
    complete INTEGER NOT NULL,
    start_url TEXT NOT NULL,
    final_url TEXT,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS official_candidate (
    domain TEXT PRIMARY KEY,
    exam_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    score INTEGER NOT NULL,
    reasons TEXT NOT NULL DEFAULT '',
    success_days INTEGER NOT NULL DEFAULT 0,
    last_success_day TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    approved_at TEXT,
    source TEXT,
    approve_reasons TEXT,
    revoked_at TEXT,
    revoke_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate_event (
    domain TEXT NOT NULL,
    exam_name TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    start TEXT NOT NULL,
    end TEXT,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (domain, exam_name, row, label, start)
);
CREATE TABLE IF NOT EXISTS search_cache (
    domain TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    exam_name TEXT NOT NULL DEFAULT '',
    results TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS official_link (
    target_domain TEXT NOT NULL,
    source_domain TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (target_domain, source_domain)
);
CREATE TABLE IF NOT EXISTS fetch_failure (
    exam_name TEXT NOT NULL DEFAULT '',
    start_url TEXT NOT NULL,
    final_url TEXT,
    cause TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    resolved_at TEXT,
    last_retry TEXT,
    PRIMARY KEY (exam_name, start_url)
);
CREATE TABLE IF NOT EXISTS learned_route (
    exam_name TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    method TEXT NOT NULL,
    http_method TEXT NOT NULL DEFAULT 'GET',
    params TEXT,
    source_domain TEXT NOT NULL,
    last_success TEXT NOT NULL,
    fail_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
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


def _migrate_add_hint_and_year_known(conn: sqlite3.Connection) -> None:
    """Additive migration for two columns introduced after the schema
    above: `grp_hint` (a literal badge/link signal that disambiguates an
    otherwise-identical heading, e.g. HSK's bare "중국어 능력 평가" blocks —
    see fetch-page's PageParser.hint_for_group) and `year_known` (mirrors
    the event field of the same name). Plain ADD COLUMN — unlike the grp
    rename above, there's no existing data to move, just a default for
    rows written before this migration ran."""
    for table in ("schedule_cache", "schedule_cache_history"):
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not existing:
            continue
        if "grp_hint" not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN grp_hint TEXT NOT NULL DEFAULT ''")
        if "year_known" not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN year_known INTEGER")
    conn.commit()


_ADDED_COLUMNS = {
    "official_candidate": (("title", "TEXT NOT NULL DEFAULT ''"), ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
                           ("source", "TEXT"), ("approve_reasons", "TEXT"), ("revoked_at", "TEXT"),
                           ("revoke_reason", "TEXT")),
    "fetch_failure": (("last_retry", "TEXT"),),
}


def _migrate_official_candidate(conn: sqlite3.Connection) -> None:
    """Additive: columns added to these tables after their first version."""
    for table, cols in _ADDED_COLUMNS.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not existing:
            continue
        for col, decl in cols:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()


def get_connection() -> sqlite3.Connection:
    _ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    _migrate_schema(conn)
    _migrate_add_hint_and_year_known(conn)
    _migrate_official_candidate(conn)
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
    d["group_hint"] = d.pop("grp_hint", "")
    year_known = d.get("year_known")
    d["year_known"] = bool(year_known) if year_known is not None else None
    return d


def upsert_cache_entry(
    exam_name: str,
    row: str,
    label: str | None,
    group: str | None = None,
    group_hint: str | None = None,
    start: str | None = None,
    end: str | None = None,
    text: str | None = None,
    source: str | None = None,
    status: str = "정상",
    year_known: bool | None = None,
) -> dict:
    """Insert or update a 보관함 entry keyed by (exam_name, group, row,
    label). On an update that actually changes start/end/text/source/
    status/group_hint/year_known, the row's prior values are snapshotted
    into schedule_cache_history first, so the change can be undone by
    hand. A call that matches the existing row's values exactly just
    refreshes last_checked/updated_at, with no history row (so a daily
    re-check with no real change doesn't pile up identical history
    entries) — its action is "unchanged".
    Returns {"action": "created"|"updated"|"unchanged", "id": <row id>}.
    Raises ValueError without a `source`: every 보관함 row must say where
    its date came from (cross-source checks and schedule-watch need it).
    """
    if not (isinstance(source, str) and source.strip()):
        raise ValueError("보관함 항목에는 source가 필요합니다")
    group = group or ""
    group_hint = group_hint or ""
    label = label or ""
    year_known_db = None if year_known is None else int(bool(year_known))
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
                    and existing["status"] == status and existing["grp_hint"] == group_hint
                    and existing["year_known"] == year_known_db
                )
                if not unchanged:
                    conn.execute(
                        """INSERT INTO schedule_cache_history
                           (cache_id, exam_name, grp, grp_hint, row, label, start, end, text, source, status, year_known, last_checked, changed_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            existing["id"], existing["exam_name"], existing["grp"], existing["grp_hint"],
                            existing["row"], existing["label"], existing["start"], existing["end"],
                            existing["text"], existing["source"], existing["status"], existing["year_known"],
                            existing["last_checked"], ts,
                        ),
                    )
                conn.execute(
                    """UPDATE schedule_cache
                       SET start = ?, end = ?, text = ?, source = ?, status = ?, grp_hint = ?, year_known = ?,
                           last_checked = ?, updated_at = ?
                       WHERE id = ?""",
                    (start, end, text, source, status, group_hint, year_known_db, checked, ts, existing["id"]),
                )
                action, row_id = ("unchanged" if unchanged else "updated"), existing["id"]
            else:
                cur = conn.execute(
                    """INSERT INTO schedule_cache
                       (exam_name, grp, grp_hint, row, label, start, end, text, source, status, year_known, last_checked, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (exam_name, group, group_hint, row, label, start, end, text, source, status, year_known_db, checked, ts, ts),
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


# --- change log (변경 알림) --------------------------------------------------
#
# Written only by schedule-watch (add_change_log_entry), once per detected
# 보관함 date change ("변경됨") or newly confirmed check failure ("확인
# 실패") — not re-logged on a day a row stays in the same state, since
# schedule-watch only calls this when the matching upsert_cache_entry call
# on the same row reported an actual change (see its own docstring). Read
# only by notion-records (list_unread_change_log / mark_change_log_read),
# for list_record type="변경 알림".


def add_change_log_entry(
    exam_name: str,
    row: str,
    label: str,
    title: str,
    status: str,
    group: str | None = None,
    old_text: str | None = None,
    new_text: str | None = None,
) -> dict:
    """Appends one unread 변경 알림 row. Returns {"id": <row id>}."""
    with _lock:
        conn = get_connection()
        try:
            cur = conn.execute(
                """INSERT INTO change_log
                   (exam_name, grp, row, label, title, old_text, new_text, status, occurred_at, read)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (exam_name, group or "", row, label, title, old_text, new_text, status, now_iso()),
            )
            conn.commit()
            return {"id": cur.lastrowid}
        finally:
            conn.close()


def list_unread_change_log() -> list[dict]:
    """Every change_log row with read=0, newest first, each with a `group`
    key (translated from `grp`) and `read` as a bool."""
    with _lock:
        conn = get_connection()
        try:
            # id DESC as a tiebreaker: occurred_at has only second
            # precision, so two entries logged in the same second (e.g.
            # two sources failing back-to-back in one schedule-watch run)
            # would otherwise sort in an unspecified order.
            cur = conn.execute("SELECT * FROM change_log WHERE read = 0 ORDER BY occurred_at DESC, id DESC")
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["group"] = d.pop("grp")
                d["read"] = bool(d["read"])
                rows.append(d)
            return rows
        finally:
            conn.close()


def mark_change_log_read(ids: list[int]) -> None:
    """Flips `read` to true for the given change_log row ids. A no-op for
    an empty list."""
    if not ids:
        return
    with _lock:
        conn = get_connection()
        try:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"UPDATE change_log SET read = 1 WHERE id IN ({placeholders})", ids)
            conn.commit()
        finally:
            conn.close()


# --- learned route (학습된 경로) ---------------------------------------------
#
# Keyed by exam_name, not domain — a single domain can host more than one
# exam_name (e.g. HSK's main page vs its "HSK 지필" schedule sub-page both
# live on hsk-korea.co.kr), so domain alone would let two exam_names
# clobber each other's learned route. `source_domain` is kept only as a
# record of which domain this was learned from (fetch-page only ever
# *writes* a route when that domain is verified_official — domain is a
# write-time gate, not part of the lookup key).
#
# Written by fetch-page (save_learned_route on a fresh success,
# touch_learned_route_success on a learned-route call that still works,
# delete_learned_route the instant a learned-route call yields 0 events)
# and by schedule-watch (record_learned_route_failure/delete_learned_route
# on a learned route that fails to even read, tracked across daily runs —
# see its own docstring). Read by notion-records for
# list_record type="학습 경로" (no save path exposed to the model).


def get_learned_route(exam_name: str) -> dict | None:
    with _lock:
        conn = get_connection()
        try:
            row = conn.execute("SELECT * FROM learned_route WHERE exam_name = ?", (exam_name,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def save_learned_route(
    exam_name: str, url: str, method: str, source_domain: str,
    http_method: str = "GET", params: str | None = None,
) -> None:
    """Upsert — always resets fail_count to 0, since a save only happens
    on a fresh confirmed success."""
    ts = now_iso()
    with _lock:
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO learned_route
                   (exam_name, url, method, http_method, params, source_domain, last_success, fail_count, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                   ON CONFLICT(exam_name) DO UPDATE SET
                       url = excluded.url, method = excluded.method, http_method = excluded.http_method,
                       params = excluded.params, source_domain = excluded.source_domain,
                       last_success = excluded.last_success, fail_count = 0, updated_at = excluded.updated_at""",
                (exam_name, url, method, http_method, params, source_domain, ts, ts, ts),
            )
            conn.commit()
        finally:
            conn.close()


def touch_learned_route_success(exam_name: str) -> None:
    """A learned route was used and still worked — reset fail_count and
    bump last_success. No-op if the route is already gone."""
    ts = now_iso()
    with _lock:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE learned_route SET fail_count = 0, last_success = ?, updated_at = ? WHERE exam_name = ?",
                (ts, ts, exam_name),
            )
            conn.commit()
        finally:
            conn.close()


def record_learned_route_failure(exam_name: str) -> int:
    """Increments fail_count for a learned route that failed to even read
    (not the same as "read fine but 0 events", which deletes immediately
    instead — see fetch-page). Returns the new fail_count, or -1 if the
    route no longer exists (already deleted)."""
    with _lock:
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE learned_route SET fail_count = fail_count + 1, updated_at = ? WHERE exam_name = ?",
                (now_iso(), exam_name),
            )
            conn.commit()
            row = conn.execute(
                "SELECT fail_count FROM learned_route WHERE exam_name = ?", (exam_name,)
            ).fetchone()
            return row["fail_count"] if row else -1
        finally:
            conn.close()


def delete_learned_route(exam_name: str) -> None:
    with _lock:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM learned_route WHERE exam_name = ?", (exam_name,))
            conn.commit()
        finally:
            conn.close()


def list_learned_routes() -> list[dict]:
    with _lock:
        conn = get_connection()
        try:
            cur = conn.execute("SELECT * FROM learned_route ORDER BY exam_name")
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()


# --- exam status (시험별 complete 여부) -------------------------------------
#
# One row per 시험명: whether fetch-page's last verified-official fetch for
# it found a complete schedule page (see fetch-page's _is_complete).
# `start_url` is the entry point first used for that exam (kept on later
# writes), so schedule-watch can re-run the whole search from it while
# complete is false. Written only by fetch-page; read by schedule-watch
# and by notion-records (list_record type="보관함" reports `complete`).


def set_exam_status(exam_name: str, complete: bool, start_url: str, final_url: str | None) -> None:
    with _lock:
        conn = get_connection()
        try:
            conn.execute(
                """INSERT INTO exam_status (exam_name, complete, start_url, final_url, checked_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(exam_name) DO UPDATE SET
                       complete = excluded.complete, final_url = excluded.final_url,
                       checked_at = excluded.checked_at""",
                (exam_name, int(bool(complete)), start_url, final_url, now_iso()),
            )
            conn.commit()
        finally:
            conn.close()


def list_exam_status(complete: bool | None = None) -> list[dict]:
    with _lock:
        conn = get_connection()
        try:
            if complete is None:
                cur = conn.execute("SELECT * FROM exam_status ORDER BY exam_name")
            else:
                cur = conn.execute(
                    "SELECT * FROM exam_status WHERE complete = ? ORDER BY exam_name", (int(complete),)
                )
            out = []
            for r in cur.fetchall():
                d = dict(r)
                d["complete"] = bool(d["complete"])
                out.append(d)
            return out
        finally:
            conn.close()


# --- 공식 후보 / 자동 등록 / 실패 사례 -------------------------------------
#
# official_candidate: a non-allowlisted domain fetch-page scored "likely"
# (or one already registered), with the distinct KST days it yielded
# matched schedule events and its consecutive failed fetches. Registered =
# approved_at set and revoked_at NULL; source is "auto" (approve_domain.py
# --auto, run daily after schedule-watch) or "manual" (approve_domain.py
# <domain>). Nothing else — not the model, not any HTTP API — writes
# approved_at/revoked_at. candidate_event: the dates such a domain
# returned, for the cross-source match/conflict checks.
# official_link: external domains linked from allowlisted/.go.kr pages.
# fetch_failure: one row per (exam_name, start_url) whose fetch ended
# 읽을 수 없음 / 로그인 필요 / complete=false / exam_matched=false; a later
# complete, matched fetch of the same pair sets resolved_at.


def _run(sql: str, params: tuple = ()) -> list[dict]:
    with _lock:
        conn = get_connection()
        try:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            conn.commit()
            return rows
        finally:
            conn.close()


def record_official_success(domain: str, exam_name: str, score: int, reasons: list[str], title: str = "",
                            events: list[dict] | None = None) -> None:
    ts, day = now_iso(), today_iso()
    _run(
        """INSERT INTO official_candidate (domain, exam_name, title, score, reasons, success_days, last_success_day,
                                           created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
           ON CONFLICT(domain) DO UPDATE SET
               exam_name = CASE WHEN excluded.exam_name != '' THEN excluded.exam_name ELSE exam_name END,
               title = excluded.title, score = excluded.score, reasons = excluded.reasons,
               updated_at = excluded.updated_at, consecutive_failures = 0,
               success_days = success_days + (COALESCE(last_success_day, '') != excluded.last_success_day),
               last_success_day = excluded.last_success_day""",
        (domain, exam_name or "", title or "", score, "; ".join(reasons), day, ts, ts),
    )
    rows = [(domain, exam_name or "", e.get("row") or "", e.get("label") or "", e["start"], e.get("end"), ts)
            for e in events or [] if e.get("start")]
    if rows:
        with _lock:
            conn = get_connection()
            try:
                conn.executemany(
                    """INSERT INTO candidate_event (domain, exam_name, row, label, start, end, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(domain, exam_name, row, label, start) DO UPDATE SET end = excluded.end, seen_at = excluded.seen_at""",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()


def record_official_failure(domain: str) -> None:
    """A failed fetch of a known candidate/registered domain (no-op for others)."""
    _run("UPDATE official_candidate SET consecutive_failures = consecutive_failures + 1, updated_at = ? WHERE domain = ?",
         (now_iso(), domain))


def get_official_candidate(domain: str) -> dict | None:
    rows = _run("SELECT * FROM official_candidate WHERE domain = ?", (domain,))
    return rows[0] if rows else None


def list_official_candidates(include_all: bool = False) -> list[dict]:
    """Default: likely domains not registered and not revoked (any success_days)."""
    where = "" if include_all else " WHERE approved_at IS NULL AND revoked_at IS NULL"
    return _run(f"SELECT * FROM official_candidate{where} ORDER BY success_days DESC, score DESC")


def list_candidate_events(domain: str) -> list[dict]:
    return _run("SELECT * FROM candidate_event WHERE domain = ? ORDER BY start", (domain,))


def register_official_domain(domain: str, source: str, reasons: list[str] | None = None) -> None:
    """source: "auto" | "manual". Clears an earlier revocation. Only
    approve_domain.py calls this."""
    ts = now_iso()
    _run(
        """INSERT INTO official_candidate (domain, score, created_at, updated_at, approved_at, source, approve_reasons)
           VALUES (?, 0, ?, ?, ?, ?, ?)
           ON CONFLICT(domain) DO UPDATE SET approved_at = excluded.approved_at, source = excluded.source,
               approve_reasons = excluded.approve_reasons, revoked_at = NULL, revoke_reason = NULL,
               consecutive_failures = 0, updated_at = excluded.updated_at""",
        (domain, ts, ts, ts, source, "; ".join(reasons or [])),
    )


def revoke_official_domain(domain: str, reason: str) -> bool:
    rows = _run(
        """UPDATE official_candidate SET revoked_at = ?, revoke_reason = ?, updated_at = ?
           WHERE domain = ? AND approved_at IS NOT NULL AND revoked_at IS NULL RETURNING domain""",
        (now_iso(), reason, now_iso(), domain),
    )
    return bool(rows)


def list_registered_domains() -> list[dict]:
    return _run("SELECT * FROM official_candidate WHERE approved_at IS NOT NULL AND revoked_at IS NULL ORDER BY approved_at")


def list_approved_domains() -> list[str]:
    return [r["domain"] for r in list_registered_domains()]


def in_probation(domain: str, days: int) -> bool:
    """True while an auto-registered domain is younger than `days` days."""
    rows = _run(
        """SELECT 1 FROM official_candidate WHERE domain = ? AND source = 'auto' AND revoked_at IS NULL
           AND approved_at > ?""",
        (domain, (datetime.now(KST) - timedelta(days=days)).isoformat(timespec="seconds")),
    )
    return bool(rows)


def record_official_links(source_domain: str, target_domains: set[str]) -> None:
    if not target_domains:
        return
    ts = now_iso()
    with _lock:
        conn = get_connection()
        try:
            conn.executemany(
                """INSERT INTO official_link (target_domain, source_domain, seen_at) VALUES (?, ?, ?)
                   ON CONFLICT(target_domain, source_domain) DO UPDATE SET seen_at = excluded.seen_at""",
                [(t, source_domain, ts) for t in target_domains],
            )
            conn.commit()
        finally:
            conn.close()


def is_linked_from_official(domain: str) -> bool:
    return bool(_run("SELECT 1 FROM official_link WHERE target_domain = ? LIMIT 1", (domain,)))


def record_fetch_failure(exam_name: str | None, start_url: str, final_url: str | None, cause: str) -> None:
    ts = now_iso()
    _run(
        """INSERT INTO fetch_failure (exam_name, start_url, final_url, cause, count, first_seen, last_seen)
           VALUES (?, ?, ?, ?, 1, ?, ?)
           ON CONFLICT(exam_name, start_url) DO UPDATE SET
               count = count + 1, final_url = excluded.final_url, cause = excluded.cause,
               last_seen = excluded.last_seen, resolved_at = NULL""",
        (exam_name or "", start_url, final_url, cause, ts, ts),
    )


def resolve_fetch_failure(exam_name: str | None, start_url: str) -> None:
    _run(
        "UPDATE fetch_failure SET resolved_at = ? WHERE exam_name = ? AND start_url = ? AND resolved_at IS NULL",
        (now_iso(), exam_name or "", start_url),
    )


def mark_fetch_retry(exam_name: str | None, start_url: str) -> None:
    _run("UPDATE fetch_failure SET last_retry = ? WHERE exam_name = ? AND start_url = ?",
         (now_iso(), exam_name or "", start_url))


def list_fetch_failures(limit: int | None = None, unresolved_only: bool = False) -> list[dict]:
    """Most frequent first (list_record type="실패 사례")."""
    sql = "SELECT * FROM fetch_failure" + (" WHERE resolved_at IS NULL" if unresolved_only else "")
    sql += " ORDER BY count DESC, last_seen DESC" + (f" LIMIT {int(limit)}" if limit else "")
    return _run(sql)


def list_failures_to_retry() -> list[dict]:
    """Unresolved, least recently retried first (never retried = oldest).
    exam_matched=false is left out: the URL is about another exam, so
    retrying it can't help — it needs a different source (소스 교체 필요)."""
    return _run("SELECT * FROM fetch_failure WHERE resolved_at IS NULL AND cause != 'exam_matched=false' "
                "ORDER BY last_retry IS NOT NULL, last_retry, count DESC")


def list_official_changes(since: str, until: str) -> dict:
    """Registrations and revocations with a timestamp in [since, until) (ISO, KST)."""
    return {
        "registered": _run("SELECT * FROM official_candidate WHERE approved_at >= ? AND approved_at < ? ORDER BY approved_at",
                           (since, until)),
        "revoked": _run("SELECT * FROM official_candidate WHERE revoked_at >= ? AND revoked_at < ? ORDER BY revoked_at",
                        (since, until)),
    }


def count_resolved_failures(since: str, until: str) -> int:
    rows = _run("SELECT COUNT(*) AS n FROM fetch_failure WHERE resolved_at >= ? AND resolved_at < ?", (since, until))
    return rows[0]["n"]


def merge_candidate_domain(old: str, new: str) -> None:
    """Folds an official_candidate row stored under a non-base domain
    ("www.topcit.or.kr") into its base-domain row ("topcit.or.kr"). If
    either side is registered (and not revoked), the merged row is too."""
    if old == new:
        return
    with _lock:
        conn = get_connection()
        try:
            o = conn.execute("SELECT * FROM official_candidate WHERE domain = ?", (old,)).fetchone()
            if o is None:
                return
            n = conn.execute("SELECT * FROM official_candidate WHERE domain = ?", (new,)).fetchone()
            if n is None:
                conn.execute("UPDATE official_candidate SET domain = ? WHERE domain = ?", (new, old))
            else:
                keep_old_reg = bool(o["approved_at"] and not o["revoked_at"] and not (n["approved_at"] and not n["revoked_at"]))
                conn.execute(
                    """UPDATE official_candidate SET
                           success_days = MAX(success_days, ?), consecutive_failures = MAX(consecutive_failures, ?),
                           exam_name = CASE WHEN exam_name = '' THEN ? ELSE exam_name END,
                           approved_at = CASE WHEN ? THEN ? ELSE approved_at END,
                           source = CASE WHEN ? THEN ? ELSE source END,
                           approve_reasons = CASE WHEN ? THEN ? ELSE approve_reasons END,
                           revoked_at = CASE WHEN ? THEN NULL ELSE revoked_at END,
                           revoke_reason = CASE WHEN ? THEN NULL ELSE revoke_reason END,
                           updated_at = ?
                       WHERE domain = ?""",
                    (o["success_days"], o["consecutive_failures"], o["exam_name"],
                     keep_old_reg, o["approved_at"], keep_old_reg, o["source"], keep_old_reg, o["approve_reasons"],
                     keep_old_reg, keep_old_reg, now_iso(), new),
                )
                conn.execute("DELETE FROM official_candidate WHERE domain = ?", (old,))
            conn.execute("UPDATE OR IGNORE candidate_event SET domain = ? WHERE domain = ?", (new, old))
            conn.execute("DELETE FROM candidate_event WHERE domain = ?", (old,))
            conn.commit()
        finally:
            conn.close()


def get_search_cache(domain: str, day: str, exam_name: str) -> list[dict] | None:
    """Naver results cached for `domain` on `day` (KST) for `exam_name` — at
    most one search per candidate domain per day (approve_domain.py); a
    different exam on the same domain is a miss, not someone else's results."""
    import json

    rows = _run("SELECT results FROM search_cache WHERE domain = ? AND day = ? AND exam_name = ?",
                (domain, day, exam_name))
    return json.loads(rows[0]["results"]) if rows else None


def save_search_cache(domain: str, day: str, exam_name: str, results: list[dict]) -> None:
    import json

    _run("""INSERT INTO search_cache (domain, day, exam_name, results) VALUES (?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET day = excluded.day, exam_name = excluded.exam_name,
                results = excluded.results""",
         (domain, day, exam_name, json.dumps(results, ensure_ascii=False)))
