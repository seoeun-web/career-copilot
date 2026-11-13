# notion-records

Standalone HTTP tool exposing `POST /save_record` and `POST /list_record`
for two kinds of Notion records. Designed to be registered in Dify as a
custom tool (OpenAPI schema).

## Run

```bash
export NOTION_TOKEN=secret_xxx            # required, never logged
export RECORDS_DB_ID=<database_id>        # required for type="일정", never logged
export NOTES_ROOT_PAGE_ID=<page_id>       # required for type="노트"/"페이지", never logged
export SCHEDULE_CACHE_DB_PATH=<path>      # optional, overrides the local SQLite file for type="보관함"/"변경 알림"/"학습 경로" (see ../schedule_cache_store.py)
export PORT=8000                           # optional, defaults to 8000
python3 server.py --serve
```

## 일정 (schedule)

Rows in the `RECORDS_DB_ID` database, mapped to these exact property
names (confirmed against the live database schema before implementing):

| field    | Notion property | type      |
|----------|------------------|-----------|
| title    | 제목             | title     |
| date     | 날짜             | date      |
| category | 구분             | select    |
| memo     | 메모             | rich_text |
| source   | 출처링크         | url       |

- `action: "create"` (default): `title`, `date`, `category` required.
  `date` is a string: `"YYYY-MM-DD"` or `"YYYY-MM-DD~YYYY-MM-DD"` (a
  period, stored as the Notion date property's start/end). Surrounding
  whitespace and a wrapping pair of quotes are stripped — on either the
  whole value or each side of `~` independently, so both
  `'"2027-02-21"~"2027-02-25"'` and `'"2027-02-21~2027-02-25"'` work.
  `source` has surrounding whitespace and a wrapping `< >` pair stripped;
  it doesn't have to be an http(s) URL — non-URL text is still stored as
  given. `category` is matched against the database's current select
  options, checked live on every call (`list_record type="구분"` lists
  them). A name differing only in whitespace/case reuses the existing
  option. Otherwise, with `allow_new_category: false` (default) the call
  fails with `"저장 실패: 허용되지 않는 구분 (가능한 값: ...)"` plus an
  `allowed_categories` array; with `allow_new_category: true` the trimmed
  name (≤20 chars) is saved and Notion creates the new select option
  (`category_created: true` in the response).
  Before creating, checks for a duplicate: if `cache_key` was given, an
  exact 보관함 키 match is authoritative; otherwise same title + same date
  counts as a duplicate. A match returns
  `{"success": false, "already_exists": true, "message": "저장 실패: 이미 저장된 일정입니다", "record_id": ..., "page_url": ...}`
  (pointing at the existing row) instead of creating anything.
- `action: "update"`: `record_id` (from `list_record`) plus any subset of
  `title` / `memo` / `date`. Only the given fields are touched.
  - `memo_mode`: `"replace"` (default) or `"append"` (adds a newline then
    the new text after the existing memo).
  - Changing `date` requires `source` to be exactly
    `"사용자 직접 입력(공식 확인 안 됨)"`, otherwise
    `"저장 실패: 날짜 수정 시 출처 변경 필요"`. The 출처링크 property is
    overwritten with that string as an audit flag.
  - `record_id` must belong to `RECORDS_DB_ID`, otherwise
    `"저장 실패: 해당 일정을 찾을 수 없음"`.
  - Response includes `before`/`after` snapshots of the changed fields.
- `action: "delete"`: `record_id` required. Archives the Notion page
  (recoverable from Notion's trash for 30 days). A page not in
  `RECORDS_DB_ID`, or already archived, fails with
  `"저장 실패: 해당 일정을 찾을 수 없음"`. If the row had a 보관함 키 it is
  cleared first (`cache_key_unlinked` in the response) — the 보관함 entry
  itself is untouched. Response: `deleted: {title, date}` and a message
  noting the 30-day recovery window.
- `cache_key` (create or update): a free-form string, normally
  `"{시험명}::{회차}::{항목}"`, that links this row to a 보관함 entry — see
  [schedule-watch](../schedule-watch/) — stored in the 보관함 키 property.

## Titles in list output

Every title `list_record` returns (일정, 노트, 페이지, candidates, 변경 알림)
has `[ ]` replaced with `「 」`, so it can be used as a markdown link label.
Notion itself is unchanged, and a title passed back in `page_path` matches
either form.

## 보관함 (schedule cache) — read-only here

Rows in a local SQLite database (`../data/schedule_cache.db`), one per
(시험명, group, 회차, 항목), read through the shared
[`../schedule_cache_store.py`](../schedule_cache_store.py) module: this
tool only calls `list_cache_entries()` — there is **no save path for 보관함
exposed to the model**. `save_record` has no `type="보관함"`.

Each row carries `complete`, and the response has a top-level
`exam_status` list (per exam: `complete`, `final_url`, `checked_at`) read
from the store's `exam_status` table — whether fetch-page's last check of
that exam found a complete schedule page (`null` = not recorded yet).
Exams with `complete=false` are re-explored by schedule-watch on its next
run.

The store is written only by [fetch-page](../fetch-page/) (auto-save on a
verified-official page, see its README) and
[schedule-watch](../schedule-watch/) (daily change detection), both
through the same `upsert_cache_entry` function, with every update
snapshotted into a history table first (see the module's docstring) so a
bad write can be reverted by hand.

- `list_record` requires `exam_name` and returns every 보관함 row whose
  saved exam_name *contains* that string (substring match — "HSK" also
  returns "HSK 지필", "HSK IBT", ...), each with: `exam_name`, `group`
  (the page's own enclosing heading at save time, "" if none),
  `group_hint` (a literal badge/link signal that disambiguates an
  otherwise-identical `group`, e.g. HSK main page's "중국어 능력 평가
  1-6급" blocks vs its bare "중국어 능력 평가" block — see
  [fetch-page](../fetch-page/)'s README, "" if none was found), `row`,
  `label`, `date: {start, end?}` (`null`/absent when fetch-page couldn't
  normalize the source date — e.g. it had no year), `year_known`
  (true/false, mirroring fetch-page's event field; `null` for a row saved
  before this field existed), `text`, `source`, `last_checked`, `status`
  — no `page_url` (these rows are not Notion pages).

## 변경 알림 (change notifications) — read-only here

Rows in the same local SQLite database as 보관함 (`change_log` table in
`../data/schedule_cache.db`), read/mark-read through the shared
[`../schedule_cache_store.py`](../schedule_cache_store.py) module. Not a
Notion database — there is **no save path for 변경 알림 exposed to the
model** either; `save_record` has no `type="변경 알림"`.

Written automatically by [schedule-watch](../schedule-watch/) whenever it
detects a 보관함 date change ("변경됨") or a newly confirmed check failure
("확인 실패" — not re-logged while a source stays down, only on the day it
first fails): `exam_name`, `group`, `row`, `label`, `title`, `old_text`,
`new_text`, `status`, `occurred_at`, `read`.

- `list_record` returns `title`, `row`, `label`, `old_date` (from
  `old_text`), `new_date` (from `new_text`), `occurred_at` — same shape as
  before, minus `page_url` (these rows were never Notion pages). Only
  unread (`read = false`) entries, newest first. Pass `mark_read: true` to
  mark every returned entry as read in the same
  call.

## 학습 경로 (learned routes) — read-only here

Rows in the same local SQLite database (`learned_route` table), one per
**exam_name** (not domain — see [fetch-page](../fetch-page/)'s README for
why), written only by fetch-page (on a confirmed plain-HTTP-replayable
success) and deleted/retried by fetch-page (0-event reads) or
[schedule-watch](../schedule-watch/) (2 consecutive failed reads, logging a
변경 알림 entry). No save path exposed to the model.

- `list_record` (no parameters) returns every row: `exam_name`, `url`,
  `method` (`"html"` or `"json"` — a learned route is always
  plain-HTTP-replayable, never `"headless"`/`"pdf"`), `last_success`,
  `fail_count`.

## 노트 (note)

Pages nested under `NOTES_ROOT_PAGE_ID`, located by `page_path` (array of
titles, root to leaf) or a direct `page_url`.

- Path resolution, per level: exactly one same-titled child page →
  descend; 2+ matches → `{need_choice: true, level, name, candidates}`
  (nothing saved — resubmit with one candidate's `page_url`); 0 matches →
  created only if `create_missing: true`, otherwise
  `{missing: true, level, name}`.
- `mode: "new"` (default): creates a sub-page titled `title` under the
  resolved page. `mode: "append"`: appends `content`'s blocks to the end
  of the resolved page itself (no `title` needed).
- `content` (markdown) is converted by `notes_ext.py`: `#`–`###` headings,
  lists (indent = sub-list), `- [ ]`/`- [x]`, `>` quotes, `> [!note|tip|
  important|warning|caution]` callouts, `---`, `<details><summary>…</summary>
  …</details>` toggles, fenced code (language aliases like `py`), tables,
  `$$…$$` / `$…$` equations, **bold** *italic* ~~strike~~ `code` [link](url),
  a lone URL line (YouTube → video, Google Maps → embed, else bookmark),
  `[목차]`, and `:::database 제목` … `:::` around a table → an inline
  database (1st column title, "상태" select, date columns date; calendar /
  board views via API 2026-03-11, or `manual_steps` if that fails).
  Anything else becomes a paragraph and is listed in `warnings` (with the
  line number).
- Blocks are sent 100 at a time (nested children appended afterwards when
  needed); text is split at 2000 chars. If a request fails midway the
  response says `saved_blocks` / `total_blocks` and where it stopped — the
  page keeps what was saved.
- `original` is accepted but **no longer saved** (the "원문" toggle is
  gone). `action: "remove_original"` deletes the "원문" toggle(s) of an
  older note.
- Read / edit (5.0.0): `list_record type="노트 내용"` (page_url or
  page_path) returns `blocks` — `{index, block_id, type, preview(60)}`,
  toggle/column contents as `children`, inline databases with
  `database_id`, `properties` (select options) and `rows` (`row_id`,
  `values`, first 50). `save_record type="노트"` + `action`:
  `update_block` (block_id + text/checked → `before`), `delete_blocks`
  (≤20 block_ids, all checked first → `deleted_content` with a
  `restore_block`), `remove_original` (`not_found` if none), `add_row` /
  `update_row` (`values`; select must be an existing option, else
  `allowed_options`). Every block/row/database must belong to that page
  (walked up through toggles/columns); `action: "create"` or none = save.
- Templates: `list_record type="템플릿"` lists `tools/notion-templates`
  (id, name, description, inputs, preview); `action: "from_template"` +
  `template_id` + `inputs` creates it under page_path/page_url.
- Tests: `tests/test_note_blocks.py` (offline), `tests/test_notes_live.py`
  (real Notion, trashes what it makes).

## Common

- `content` is capped at 3000 characters.
- Every Notion list/query call is paginated to exhaustion (`has_more` /
  `next_cursor`), not just the first page.
- Failures return `{"success": false, "message": "저장 실패: <reason>"}`
  (save) or `{"success": false, "message": "조회 실패: <reason>"}` (list).
- `NOTION_TOKEN` and all Notion page/database IDs are read only from
  environment variables and are never written to logs (list_record does
  return `record_id` in its response, by design, so it can be passed back
  to `action: "update"`).

## Links in memo / note body

`[이름](URL)` (http/https) in a 일정 `memo` or a 노트 body is saved as a
Notion rich_text link; reading a memo back (`list_record`, `memo_mode:
"append"`) turns links into `[이름](URL)` again so they survive edits. The
일정 DB's 출처링크 column is a Notion **url** property, so `source:
"[이름](URL)"` stores just the URL there. Tests: `tests/test_links.py`.

## 8080 첫 화면 — `/home` (not in the Dify schema)

For the local demo page only (CORS: `http://localhost:8080`,
`http://127.0.0.1:8080`; the POSTs also reject any other `Origin`):

- `GET /home` → `{success, home, refresh_left, refresh_limit, interests:
  {auto, pinned, blocked, effective}}` — `home` is `tools/data/home.json`
  (404 + `success: false` until it is first built).
- `POST /home/interests` `{"action": "pin"|"unpin"|"block"|"unblock",
  "name"}` → edits `tools/data/interests.json`.
- `POST /home/refresh` → runs `../home/home.py build` now; 3 a KST day
  (an attempt counts), one at a time. Tests: `tests/test_home_endpoints.py`.

See `../home/README.md` for what goes into home.json.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
