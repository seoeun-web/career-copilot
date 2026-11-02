# notion-records

Standalone HTTP tool exposing `POST /save_record` and `POST /list_record`
for two kinds of Notion records. Designed to be registered in Dify as a
custom tool (OpenAPI schema).

## Run

```bash
export NOTION_TOKEN=secret_xxx          # required, never logged
export RECORDS_DB_ID=<database_id>      # required for type="일정", never logged
export NOTES_ROOT_PAGE_ID=<page_id>     # required for type="노트"/"페이지", never logged
export PORT=8000                         # optional, defaults to 8000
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
  given. `category` must be one of the database's current select options,
  checked live on every call — otherwise `"저장 실패: 허용되지 않는 구분 (가능한 값: ...)"`.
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
- `content` (markdown) is converted to Notion blocks: headings, bulleted
  and numbered lists, checkboxes, tables, code blocks, quotes, dividers,
  and inline `**bold**`.
- `original`, if given, is appended unmodified inside a trailing "원문"
  toggle block (only split across blocks for Notion's 2000-char rich-text
  limit — never altered).

## Common

- `content` and `original` are each capped at 3000 characters.
- Every Notion list/query call is paginated to exhaustion (`has_more` /
  `next_cursor`), not just the first page.
- Failures return `{"success": false, "message": "저장 실패: <reason>"}`
  (save) or `{"success": false, "message": "조회 실패: <reason>"}` (list).
- `NOTION_TOKEN` and all Notion page/database IDs are read only from
  environment variables and are never written to logs (list_record does
  return `record_id` in its response, by design, so it can be passed back
  to `action: "update"`).

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
