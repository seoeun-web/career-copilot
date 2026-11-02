# schedule-watch

One-shot script (not a server) that re-checks cached exam schedule pages
daily, detects date changes, and keeps a 일정 (schedule) row's date in
sync — only when the source re-verifies as official.

The 시험 일정 보관함 (schedule cache) itself lives in a local SQLite
database (`../data/schedule_cache.db`, shared with fetch-page and
notion-records via `../schedule_cache_store.py`) — this script reads it
with `list_cache_entries()` and writes to it only with
`upsert_cache_entry()`, the exact same function fetch-page uses to
auto-save. There is no other write path into the cache. Every write goes
through a WAL-mode connection with a busy timeout so it's safe to run
concurrently with the tool servers, and every update snapshots the row's
prior values into a history table first (see that module's docstring) —
nothing here or in the shared store serves the `.db` file over HTTP.

## What it does

1. Loads every row from the local schedule-cache SQLite store and groups
   them by 출처 (source URL) — also folds in every distinct 출처링크
   already used in the main 일정 database, so nothing obviously relevant
   is skipped, even though only cache rows (which carry group/회차/항목)
   can actually be compared against freshly fetched events. The fetch it
   makes passes along the cache rows' own `exam_name`, so fetch-page's own
   auto-save (triggered by that same call) doesn't fork off a second,
   differently-named copy of the same rows.
2. For each distinct source URL, calls the already-running fetch-page
   tool (`FETCH_PAGE_URL`, default `http://127.0.0.1:8787/fetch`) once.
   - **Page unreadable** (fetch fails, or 상태 isn't "읽음"): every cache
     row for that URL gets 상태 = "확인 실패" and 마지막 확인일 bumped.
     Nothing else is touched.
   - **Page readable**: each cache row's (group, 회차, 항목) is looked up
     among the fetched `events`.
     - Same date as before → 상태 = "정상", 마지막 확인일 bumped.
     - Different date → 상태 = "변경됨", 날짜/원문/마지막 확인일 updated,
       and:
       - a 일정 변경 알림 entry is always created (읽음 = false), and
       - if the fetch result's `verified_official` is true AND a 일정 row
         exists with 보관함 키 = `"{시험명}::{회차}::{항목}"`, that row's
         날짜 is corrected and its 메모 gets a line appended:
         `변경: <이전> → <새> (<오늘, KST> 자동 확인)`.
     - (group, 회차, 항목) not found on the page this run → left untouched
       (could be a session that already dropped off the table — not
       guessed at).

fetch_page's literal date strings (e.g. `"2026.11.08"`) are normalized to
`YYYY-MM-DD` before being written to the schedule cache or a Notion date
property; the 원문 field still keeps the literal text unmodified. A date
that can't be parsed as a real calendar date (e.g. `"11월 7일"`, no year)
is skipped for that run rather than guessed.

## Run

Reads the environment directly — no `.env` of its own; run it with the
same credentials as notion-records:

```bash
set -a; source ../notion-records/.env; set +a
python3 watch.py
```

Required: `NOTION_TOKEN`, `RECORDS_DB_ID`, `CHANGE_LOG_PAGE_ID` (actually
a database ID — see the main repo's tool notes). Optional:
`FETCH_PAGE_URL`, `SCHEDULE_CACHE_DB_PATH` (overrides where the SQLite
file lives — see `../schedule_cache_store.py`).

## Autostart (systemd --user timer)

Installed as `~/.config/systemd/user/schedule-watch.{service,timer}`
(outside this repo, machine-specific — not tracked in git):

```bash
systemctl --user daemon-reload
systemctl --user enable --now schedule-watch.timer
systemctl --user list-timers schedule-watch.timer
```

Runs daily at 07:40 local time (the system is already Asia/Seoul, so this
is 07:40 KST). `schedule-watch.service` is `Type=oneshot` with
`EnvironmentFile=../notion-records/.env` so it shares that tool's
credentials without a second copy. Logs: `journalctl --user -u
schedule-watch.service`.
