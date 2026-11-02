# naver-search

Standalone HTTP tool exposing `POST /search`. Wraps the **NAVER API HUB**
search API on Naver Cloud Platform (NCP) — not the classic
developers.naver.com Open API; different host, different auth headers.
Designed to be registered in Dify as a custom tool (OpenAPI schema).

Previously this only existed as a Dify workflow/code-node; this is a
from-scratch standalone rewrite following the same pattern as the other
tools in `tools/`.

## Run

```bash
export NAVER_CLIENT_ID=...       # required, never logged — NCP Application's Client ID
export NAVER_CLIENT_SECRET=...   # required, never logged — NCP Application's Client Secret
export PORT=8789                 # optional, defaults to 8789
python3 server.py --serve
```

Credentials come from the NCP console (API Gateway / AI·NAVER API >
Search > your Application). That Application must have the **검색**
(Search) API selected under its permitted APIs, or every call fails with
401/403.

Despite the env var names, the actual HTTP request sent is:

```
GET https://naverapihub.apigw.ntruss.com/search/v1/{webkr|blog|news}?query=...&display=...&format=json
X-NCP-APIGW-API-KEY-ID: $NAVER_CLIENT_ID
X-NCP-APIGW-API-KEY: $NAVER_CLIENT_SECRET
```

## kind

`kind: "web"` (default), `"blog"`, or `"news"`, mapping via
`KIND_ENDPOINTS` in `server.py` to the NAVER API HUB endpoints `webkr`,
`blog`, and `news` respectively — add an entry there for another kind
later.

## Response shape

Every result has `{"제목": ..., "링크": ..., "요약": ..., "도메인": ...}`.
`제목`/`요약` have Naver's `<b>` highlight tags stripped and HTML entities
unescaped. `도메인` is the hostname parsed out of `링크`.

- `kind: "blog"` adds `작성일` (the API's `postdate`, `YYYYMMDD`).
- `kind: "news"` adds `발행일` (`pubDate`) and `언론사링크` (`originallink`
  — the publisher's own URL; `링크` can be a Naver-hosted copy instead).

Failures (bad input, unsupported `kind`, missing credentials, Naver API
error) return `{"success": false, "message": "검색 실패: <reason>"}`.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
