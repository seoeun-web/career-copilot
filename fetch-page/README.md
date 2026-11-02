# fetch-page

Standalone HTTP tool exposing `POST /fetch`. Fetches a single HTTPS page
from an allowlisted domain and extracts date/period mentions from its
visible text. Designed to be registered in Dify as a custom tool (OpenAPI
schema).

## Run

```bash
export PORT=8787                 # optional, defaults to 8787
export ALLOWED_DOMAINS=example.com,another.com  # optional, extends DEFAULT_ALLOW
python3 server.py --serve
```

## Allowlist

`DEFAULT_ALLOW` in `server.py` is **empty by default** — with nothing
configured, every request is rejected (`"요청 실패: 허용된 도메인이 설정되지
않았습니다"`). Add real hostnames to `DEFAULT_ALLOW` in the code, and/or
set `ALLOWED_DOMAINS` (comma-separated) to extend it without editing code.
A subdomain of an allowed domain is allowed too (`docs.example.com` is
covered by `example.com`).

## Safety guards

- Only `https://` URLs on the allowlist are requested.
- The hostname is resolved and rejected if any address is private,
  loopback, link-local, reserved, or multicast (blocks `localhost`,
  `127.0.0.1`, `192.168.x.x`, etc.) — independent of the allowlist check.
- Redirects are followed manually (not by the HTTP client), re-validated
  at every hop against the same allowlist/SSRF checks; a redirect to a
  non-allowlisted host is blocked, and more than 5 hops fails.
- A redirect or page whose URL looks like a login page, or whose HTML
  contains a password input, returns `상태: "로그인 필요"` — the tool never
  attempts to log in or work around the login wall.
- Responses are capped at 2MB and a 10-second timeout; a non-HTML
  `Content-Type` is rejected without reading the body.
- Pages whose extracted text is very short relative to typical content
  are treated as JavaScript-only shells and return `상태: "읽을 수 없음"`
  (heuristic — this tool does not run a browser or execute JavaScript).

## Date extraction

Every visible text line (after stripping tags/scripts/styles) is scanned
for `YYYY.MM.DD`, `YYYY-MM-DD`, and `M월 D일`. Matched text is never
reformatted or guessed — `start`/`end` are the literal matched substrings.
Two dates on the same line joined by `~` become one range event; other
matches become single-date events (`start == end`). A line with no match
produces no event. A page with no dates anywhere returns `events: []`.

## Response shape

- Failures caught before any request is attempted (bad input, disallowed
  domain, non-https, private IP, blocked/too-many redirects) return
  `{"success": false, "message": "요청 실패: <reason>"}`.
- An actual fetch attempt always returns `{"success": true, "상태": ...,
  "source": ..., "fetchedAt": <KST ISO8601>, "events": [...], "message": ...}`.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
