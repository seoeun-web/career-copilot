#!/usr/bin/env python3
"""Daily schedule-watch: re-checks cached exam schedule pages (via the
already-running fetch-page tool server), detects date changes against the
local 시험 일정 보관함 (schedule cache) SQLite store, propagates a confirmed
change to a linked 일정 row in Notion (only when the source is
verified_official), and logs every detected date change ("변경됨") or newly
confirmed check failure ("확인 실패") to that same SQLite store's 변경 알림
table. A page that can't be read leaves everything else untouched and only
updates that cache row's 상태 to "확인 실패".

The schedule cache and its 변경 알림 log are read and written only through
../schedule_cache_store.py's functions (list_cache_entries/
upsert_cache_entry, add_change_log_entry) — the same ones fetch-page and
notion-records use — so there is no separate write path into either here.
변경 알림 is no longer a Notion database; only the 일정 (schedule) side of
this script still talks to Notion.

One-shot script — run once per invocation (e.g. by a systemd timer), not
as a server. Reads the environment directly; run it with the same env as
notion-records (NOTION_TOKEN, RECORDS_DB_ID — see ../notion-records/.env)
plus optionally FETCH_PAGE_URL (default http://127.0.0.1:8787/fetch).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import schedule_cache_store as cache_store  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fetch-page"))
import official  # noqa: E402  (config/official.yaml: probation_days)

PROBATION_DAYS = int(official.load_config()["probation_days"])


def in_probation(url: str) -> bool:
    """An auto-registered domain's first PROBATION_DAYS days: 보관함 only,
    no Notion edits (approve_domain.py --auto)."""
    return cache_store.in_probation(official.derive_base_domain(url), PROBATION_DAYS)

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
FETCH_PAGE_URL = os.environ.get("FETCH_PAGE_URL", "http://127.0.0.1:8787/fetch")
KST = ZoneInfo("Asia/Seoul")

# Mirrors the two year-bearing alternatives in fetch-page's own
# DATE_PATTERN ("YYYY.MM.DD"/"YYYY-MM-DD" and "YYYY년 MM월 DD일") — its
# three "M월 D일" alternative (no year) is deliberately NOT matched here,
# same as before: nothing to safely compare without guessing a year.
LOOSE_DATE_RE = re.compile(
    r"^(\d{4})(?:[.\-](\d{1,2})[.\-](\d{1,2})|년\s*(\d{1,2})월\s*(\d{1,2})일)$"
)


def normalize_loose_date(s: str | None) -> str | None:
    """fetch_page's events carry the page's own literal date format (e.g.
    "2026.11.08" or "2026년 11월 8일"); the schedule cache and Notion's date
    property both want "YYYY-MM-DD". Returns None for anything else (e.g.
    "11월 7일", no year) rather than guess."""
    if not s:
        return None
    m = LOOSE_DATE_RE.match(s.strip())
    if not m:
        return None
    y = int(m.group(1))
    mo = int(m.group(2) or m.group(4))
    d = int(m.group(3) or m.group(5))
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


CACHE_STATUS_OK = "정상"
CACHE_STATUS_CHANGED = "변경됨"
CACHE_STATUS_FAILED = "확인 실패"

SCHEDULE_PROP_DATE = "날짜"
SCHEDULE_PROP_MEMO = "메모"
SCHEDULE_PROP_SOURCE = "출처링크"
SCHEDULE_PROP_CACHE_KEY = "보관함 키"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("schedule_watch")


def get_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} environment variable is not set")
    return value


# --- Notion client (same minimal pattern as the other tools) ----------------


def notion_request(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{NOTION_API_BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def paginate(token: str, method: str, path: str, payload: dict | None = None) -> list[dict]:
    results: list[dict] = []
    cursor = None
    while True:
        if method == "GET":
            sep = "&" if "?" in path else "?"
            full_path = f"{path}{sep}page_size=100"
            if cursor:
                full_path += f"&start_cursor={urllib.parse.quote(cursor)}"
            page = notion_request(token, "GET", full_path)
        else:
            body = dict(payload or {})
            body["page_size"] = 100
            if cursor:
                body["start_cursor"] = cursor
            page = notion_request(token, method, path, body)
        results.extend(page.get("results", []))
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
    return results


def plain_rich_text(props: dict, name: str) -> str:
    return "".join(t.get("plain_text", "") for t in props.get(name, {}).get("rich_text", []))


def rich_text_of(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": text[:2000]}}]


# --- fetch-page client --------------------------------------------------


def fetch_page(url: str, exam_name: str | None = None) -> dict:
    """exam_name, when given, is passed straight through to fetch-page so
    its own auto-save (triggered by this same call, independent of the
    explicit upserts below) writes under the same 시험명 these cache rows
    already use — otherwise it would default to the per-domain name and
    fork off a second, diverging set of rows for a page whose exam_name
    was originally set to something custom (e.g. "HSK 지필")."""
    body: dict = {"url": url}
    if exam_name:
        body["exam_name"] = exam_name
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        FETCH_PAGE_URL, data=payload, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))


# --- schedule cache / records / change log -----------------------------


def load_schedule_sources(token: str, db_id: str) -> list[str]:
    pages = paginate(token, "POST", f"/databases/{db_id}/query", {})
    sources = []
    for page in pages:
        url = page.get("properties", {}).get(SCHEDULE_PROP_SOURCE, {}).get("url")
        if url:
            sources.append(url)
    return sources


def find_schedule_row_by_cache_key(token: str, db_id: str, cache_key: str) -> dict | None:
    payload = {"filter": {"property": SCHEDULE_PROP_CACHE_KEY, "rich_text": {"equals": cache_key}}, "page_size": 1}
    result = notion_request(token, "POST", f"/databases/{db_id}/query", payload)
    results = result.get("results", [])
    return results[0] if results else None


def update_schedule_date(token: str, page_id: str, start: str, end: str | None, note: str) -> None:
    page = notion_request(token, "GET", f"/pages/{page_id}")
    before_memo = plain_rich_text(page.get("properties", {}), SCHEDULE_PROP_MEMO)
    combined = f"{before_memo}\n{note}" if before_memo else note
    patch_props = {
        SCHEDULE_PROP_DATE: {"date": {"start": start, **({"end": end} if end else {})}},
        SCHEDULE_PROP_MEMO: {"rich_text": rich_text_of(combined)},
    }
    notion_request(token, "PATCH", f"/pages/{page_id}", {"properties": patch_props})


def log_change(
    exam_name: str, group: str, row: str, label: str, status: str,
    old_text: str | None = None, new_text: str | None = None,
) -> None:
    """Appends one 변경 알림 row to the schedule cache's SQLite store —
    status is CACHE_STATUS_CHANGED or CACHE_STATUS_FAILED, the only two
    this script ever logs."""
    title = f"{exam_name} {row} {label} {status}".strip()
    cache_store.add_change_log_entry(
        exam_name=exam_name, group=group, row=row, label=label,
        title=title, status=status, old_text=old_text, new_text=new_text,
    )


def date_text(start: str | None, end: str | None) -> str:
    if not start:
        return ""
    return f"{start}~{end}" if end and end != start else start


def reexplore_incomplete_exams() -> None:
    """Exams whose last fetch-page check found no complete schedule page
    (보관함 exam_status complete=false) get the whole search re-run from
    their original entry URL — fetch-page itself follows schedule links /
    clicks menus, saves whatever it finds into 보관함, and updates the flag
    (and the learned route, once a complete page turns up). Runs before
    the normal per-source comparison so newly found rows are compared too."""
    incomplete = cache_store.list_exam_status(complete=False)
    logger.info("re-exploring %d incomplete exam(s)", len(incomplete))
    for st in incomplete:
        try:
            result = fetch_page(st["start_url"], exam_name=st["exam_name"])
        except (urllib.error.URLError, OSError) as e:
            logger.warning("could not reach fetch-page while re-exploring: %s", e)
            continue
        logger.info(
            "re-explored exam (complete=%s, final=%s)", result.get("complete"), result.get("final_url") or "",
        )


# --- main -----------------------------------------------------------------


def main() -> None:
    token = get_env("NOTION_TOKEN")
    records_db_id = get_env("RECORDS_DB_ID")

    today = datetime.now(KST).date().isoformat()

    reexplore_incomplete_exams()

    cache_rows = cache_store.list_cache_entries()
    logger.info("loaded %d schedule-cache rows", len(cache_rows))

    # Group cache rows by source so a page shared by many rows (the usual
    # case — one schedule table, many 회차/항목) is only fetched once.
    by_source: dict[str, list[dict]] = {}
    for row in cache_rows:
        if row["source"]:
            by_source.setdefault(row["source"], []).append(row)

    # Also collect 일정's own 출처링크 values, per the spec, even though
    # only cache rows (which carry row/label) can actually be compared —
    # a 일정-only source with no matching cache row triggers a fetch with
    # no further action, which is harmless.
    for url in load_schedule_sources(token, records_db_id):
        by_source.setdefault(url, [])

    checked = changed = failed = 0

    for source, rows in by_source.items():
        exam_name_for_source = rows[0]["exam_name"] if rows else None
        try:
            result = fetch_page(source, exam_name=exam_name_for_source)
        except (urllib.error.URLError, OSError) as e:
            logger.warning("could not reach fetch-page for a source: %s", e)
            result = {"success": False}

        # A learned route (fetch-page's own step 0) that fails to even read
        # is tracked here, across consecutive daily runs — a single bad day
        # doesn't delete it (fetch-page itself already deletes on a *read
        # that succeeds but yields 0 events*, which is a different failure
        # mode), but two in a row does, with a 변경 알림 entry so it's
        # visible. A success resets the counter inside fetch-page itself
        # (touch_learned_route_success), not here.
        learned_from = result.get("learned_from")
        if learned_from and exam_name_for_source and (not result.get("success") or result.get("상태") != "읽음"):
            fail_n = cache_store.record_learned_route_failure(exam_name_for_source)
            if fail_n >= 2:
                cache_store.delete_learned_route(exam_name_for_source)
                log_change(
                    exam_name=exam_name_for_source, group="", row="", label="",
                    status=CACHE_STATUS_FAILED, old_text=learned_from, new_text="학습 경로 삭제됨",
                )

        if not result.get("success") or result.get("상태") != "읽음":
            for row in rows:
                try:
                    upsert_result = cache_store.upsert_cache_entry(
                        exam_name=row["exam_name"], group=row["group"], group_hint=row["group_hint"],
                        row=row["row"], label=row["label"],
                        start=row["start"], end=row["end"], text=row["text"], source=row["source"],
                        status=CACHE_STATUS_FAILED, year_known=row["year_known"],
                    )
                    # Only a freshly-confirmed failure is worth a 변경 알림
                    # entry — "unchanged" means this row was already 확인
                    # 실패 (and everything else about it is still the same)
                    # as of the last run, so logging again daily while a
                    # source stays down would just spam the same fact.
                    if upsert_result["action"] != "unchanged":
                        log_change(
                            exam_name=row["exam_name"], group=row["group"], row=row["row"], label=row["label"],
                            status=CACHE_STATUS_FAILED, old_text=row["status"], new_text=CACHE_STATUS_FAILED,
                        )
                except Exception:
                    logger.warning("failed to mark a cache row as 확인 실패")
                failed += 1
            continue

        # Only a fully verified site (not "likely") edits Notion, and not
        # while an auto-registered domain is still on probation.
        verified = result.get("verified_official") is True and not in_probation(result.get("final_url") or source)
        # A single cell can hold more than one date span (e.g. "정기접수: ...
        # 특별추가: ..."), producing multiple events with the same
        # (group, row, label) — the cache's auto-save (fetch-page's
        # save_verified_events_to_cache) upserts in document order, so the
        # *last* span for a key is what ends up stored. Mirror that here
        # (plain overwrite, not setdefault) so comparing against the cache
        # doesn't manufacture a spurious "change" out of picking a
        # different span than the one actually cached.
        by_key: dict[tuple[str, str, str], dict] = {}
        for ev in result.get("events", []):
            if "row" in ev:
                by_key[(ev.get("group", ""), ev["row"], ev.get("label", ""))] = ev

        for cache_row in rows:
            checked += 1
            ev = by_key.get((cache_row["group"], cache_row["row"], cache_row["label"]))
            if ev is None:
                # That 회차/항목 wasn't found on the page this run (e.g. an
                # expired session dropped off the table) — leave it as-is
                # rather than guess what happened to it.
                continue

            new_start = normalize_loose_date(ev.get("start"))
            new_end = normalize_loose_date(ev.get("end"))
            if new_start is None:
                # Unparseable (e.g. "11월 7일", no year) — nothing to
                # safely compare or write as a date; leave this row alone.
                continue
            if new_start == cache_row["start"] and new_end == cache_row["end"]:
                try:
                    cache_store.upsert_cache_entry(
                        exam_name=cache_row["exam_name"], group=cache_row["group"],
                        group_hint=cache_row["group_hint"],
                        row=cache_row["row"], label=cache_row["label"],
                        start=cache_row["start"], end=cache_row["end"], text=cache_row["text"],
                        source=cache_row["source"], status=CACHE_STATUS_OK, year_known=cache_row["year_known"],
                    )
                except Exception:
                    logger.warning("failed to refresh a cache row's last-checked date")
                continue

            changed += 1
            old_text = date_text(cache_row["start"], cache_row["end"])
            new_text = date_text(new_start, new_end)
            logger.info(
                "change detected: %s %s/%s %s -> %s",
                cache_row["exam_name"], cache_row["row"], cache_row["label"], old_text, new_text,
            )

            try:
                cache_store.upsert_cache_entry(
                    exam_name=cache_row["exam_name"], group=cache_row["group"],
                    group_hint=ev.get("group_hint", cache_row["group_hint"]),
                    row=cache_row["row"], label=cache_row["label"],
                    start=new_start, end=new_end, text=ev.get("text"), source=cache_row["source"],
                    status=CACHE_STATUS_CHANGED, year_known=ev.get("year_known", cache_row["year_known"]),
                )
            except Exception:
                logger.warning("failed to update a changed cache row")

            if verified and new_start:
                cache_key = f"{cache_row['exam_name']}::{cache_row['row']}::{cache_row['label']}"
                try:
                    schedule_row = find_schedule_row_by_cache_key(token, records_db_id, cache_key)
                except (urllib.error.HTTPError, urllib.error.URLError):
                    schedule_row = None
                if schedule_row:
                    note = f"변경: {old_text} → {new_text} ({today} 자동 확인)"
                    try:
                        update_schedule_date(token, schedule_row["id"], new_start, new_end, note)
                    except (urllib.error.HTTPError, urllib.error.URLError):
                        logger.warning("failed to propagate a date change to a linked 일정 row")

            try:
                log_change(
                    exam_name=cache_row["exam_name"], group=cache_row["group"], row=cache_row["row"],
                    label=cache_row["label"], status=CACHE_STATUS_CHANGED, old_text=old_text, new_text=new_text,
                )
            except Exception:
                logger.warning("failed to create a change-log entry")

    logger.info("done: checked=%d changed=%d failed=%d", checked, changed, failed)


if __name__ == "__main__":
    main()
