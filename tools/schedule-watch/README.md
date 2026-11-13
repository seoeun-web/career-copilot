# schedule-watch

One-shot script (not a server) that re-checks cached exam schedule pages
daily, detects date changes, and keeps a 일정 (schedule) row's date in
sync — only when the source re-verifies as official.

The 시험 일정 보관함 (schedule cache), its 변경 알림 (change notification)
log, and the 학습된 경로 (learned route) table all live in the same local
SQLite database (`../data/schedule_cache.db`, shared with fetch-page and
notion-records via `../schedule_cache_store.py`). This script reads 보관함
with `list_cache_entries()` and writes to it only with
`upsert_cache_entry()`, the exact same function fetch-page uses to
auto-save — there is no other write path into the cache. It's also the
*only* writer of 변경 알림, via `add_change_log_entry()` — not Notion, as it
used to be. Every write goes through a WAL-mode connection with a busy
timeout so it's safe to run concurrently with the tool servers, and every
보관함 update snapshots the row's prior values into a history table first
(see that module's docstring) — nothing here or in the shared store serves
the `.db` file over HTTP.

The fetch_page calls below go through fetch-page's full read pipeline — see
[fetch-page](../fetch-page/)'s README — including its own step-0 학습된
경로 lookup (keyed by the cache rows' own `exam_name`): this script doesn't
have to know or care whether a given run used a learned shortcut, headless
Chromium, or a plain fetch. What it *does* track is whether a learned route
**fails to even read**: `record_learned_route_failure()` bumps a per-
exam_name counter on each such failure (reset by fetch-page itself on any
success), and after 2 in a row this script deletes the route
(`delete_learned_route()`) and logs a 변경 알림 entry — a route that reads
fine but yields 0 events is instead deleted immediately, by fetch-page
itself, the moment that happens (a different, faster-tripping failure
mode).

## What it does

0. **Re-explores incomplete exams.** Every exam whose 보관함 `exam_status`
   says `complete=false` (fetch-page's last check found no page with both
   시험일 and 접수 labels) gets the full fetch-page search re-run from its
   original entry URL. fetch-page follows links / clicks menus, saves what
   it finds, and updates the flag and learned route itself. The fetch-page
   call timeout is 180s, since a full search can include several headless
   renders.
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
     row for that URL gets 상태 = "확인 실패" and 마지막 확인일 bumped. The
     first time a given row turns 확인 실패 (not yet while it stays down on
     later runs), a 변경 알림 entry is logged too. Nothing else is touched.
   - **Page readable**: each cache row's (group, 회차, 항목) is looked up
     among the fetched `events`.
     - Same date as before → 상태 = "정상", 마지막 확인일 bumped.
     - Different date → 상태 = "변경됨", 날짜/원문/마지막 확인일 updated,
       and:
       - a 변경 알림 entry is always logged (읽음 = false), and
       - if the fetch result's `verified_official` is true AND a 일정 row
         exists with 보관함 키 = `"{시험명}::{회차}::{항목}"`, that row's
         날짜 is corrected and its 메모 gets a line appended:
         `변경: <이전> → <새> (<오늘, KST> 자동 확인)`.
     - (group, 회차, 항목) not found on the page this run → left untouched
       (could be a session that already dropped off the table — not
       guessed at).

fetch_page's literal date strings (`"2026.11.08"`, `"2026-11-08"`,
`"2026년 11월 8일"`) are normalized to `YYYY-MM-DD` before being written to
the schedule cache or a Notion date property; the 원문 field still keeps
the literal text unmodified. A date that can't be parsed as a real
calendar date (e.g. `"11월 7일"`, no year) is skipped for that run rather
than guessed.

## Run

Reads the environment directly — no `.env` of its own; run it with the
same credentials as notion-records:

```bash
set -a; source ../notion-records/.env; set +a
python3 watch.py
```

Required: `NOTION_TOKEN`, `RECORDS_DB_ID` (일정 lookups/updates only — 변경
알림 no longer needs any Notion credential). Optional: `FETCH_PAGE_URL`,
`SCHEDULE_CACHE_DB_PATH` (overrides where the SQLite file lives — see
`../schedule_cache_store.py`).

## Autostart (systemd --user timer)

After every run (success or failure) `schedule-watch.service` starts
`fetch-page-regression.service` (`OnSuccess=`/`OnFailure=`), which runs
fetch-page's regression set (`../fetch-page/tests/run_sites.py --record`)
and logs any site whose result flipped to 변경 알림 — see fetch-page's
README, section F.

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
