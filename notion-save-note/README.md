# save_note

Standalone HTTP tool that saves a note as a Notion sub-page under one of a
fixed set of category pages beneath a single root page. Designed to be
registered in Dify as a custom tool (OpenAPI schema).

## Run

```bash
export NOTION_TOKEN=secret_xxx          # required, never logged
export NOTES_ROOT_PAGE_ID=<page_id>     # required, never logged
export PORT=8000                         # optional, defaults to 8000
python3 save_note.py --serve
```

## Categories

Allowed categories are fixed in code (`ALLOWED_CATEGORIES` in
`save_note.py`): 자격증 공부, 프로젝트, 어학, 취업 정보, 기타.

For each category, the tool looks for a same-named child page directly
under `NOTES_ROOT_PAGE_ID`; if none exists it creates one on first save,
then reuses it afterwards. The model only ever passes a category *name*;
page IDs are resolved server-side and are never accepted as input or
written to logs.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set the
`servers[0].url` to wherever this server is reachable.

## Behavior

- `POST /save_note` with JSON body `{category, title, content, date?}`.
- Unknown category, no Notion access, or `content` over 3000 characters
  returns `{"success": false, "message": "저장 실패: <reason>"}`.
- Success returns `{"success": true, "category": ..., "page_url": ...}`.
- `content` is inserted into the page body unmodified (split across
  paragraph blocks only where Notion's 2000-character rich-text limit
  requires it — no text is altered).
