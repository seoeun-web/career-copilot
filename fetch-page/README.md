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
- Only on such a thin page: a `<meta http-equiv="refresh">`, a JS
  `location`/`document.location`/`window.location` assignment (or
  `location.replace(...)`), or (as a last resort) a `<frame>`/`<iframe>`
  `src` is pattern-matched (never executed) and followed, up to 3 hops,
  re-validated against the allowlist/SSRF/login checks at every hop.
  Matches inside `<!-- -->` or after `//` are ignored as dead code,
  except the classic `<script><!-- ... --></script>` wrapper, which still
  executes. This only fires when the current page is already too thin to
  use (a `location.href` buried in a conditional on an otherwise
  content-rich page is left alone, since it may never actually run).

## source_type

`source_type: "official"` is the default (same as omitting the field):
enforces the configured allowlist as usual.

Pass `source_type: "user"` or `source_type: "search"` (identical behavior
— "search" is for a link picked from search results) to skip the
configured allowlist for that one call. Everything else still applies:
https-only, private-IP/SSRF blocking, login detection, and a 10s/2MB cap.
Redirects, soft-redirects, and returned `links` are restricted to the
*same site* as the originally requested URL (its domain under a small
built-in Korean-suffix-aware heuristic in `derive_base_domain` — not a
full public-suffix list, but enough to treat `license.x.or.kr` and
`www.x.or.kr` as the same site without opening up all of `.or.kr`).

Every fetch result (any `상태`) also includes `verified_official`: `true`
if the final page's domain is on the configured allowlist or ends in
`.go.kr`, else `false`. In default (no `source_type`) mode this is
trivially `true` whenever a fetch happens at all, since the allowlist was
already enforced — it's mainly useful with `source_type` to check whether
a search result actually landed on a known-official or `.go.kr` domain.

## Date extraction

Every visible text line (after stripping tags/scripts/styles) is scanned
for `YYYY.MM.DD`, `YYYY-MM-DD`, and `M월 D일`. Matched text is never
reformatted or guessed — `start`/`end` are the literal matched substrings.
Two dates on the same line joined by `~` become one range event; other
matches become single-date events (`start == end`). A line with no match
produces no event. A page with no dates anywhere returns `events: []`.

## Link extraction

Every `<a href>` on the page (menu or body) whose resolved absolute URL
is `https://` and on the domain allowlist (subdomains included) is
returned as `{"text": ..., "url": ...}`, in document order, capped at 50.
Links to disallowed domains, non-https links, `#fragment`/`javascript:`/
`mailto:`/`tel:` links are dropped. Link text is the page's own text
(only whitespace is collapsed) — never paraphrased.

## Response shape

- Failures caught before any request is attempted (bad input, disallowed
  domain, non-https, private IP, blocked/too-many redirects) return
  `{"success": false, "message": "요청 실패: <reason>"}`.
- An actual fetch attempt always returns `{"success": true, "상태": ...,
  "source": ..., "fetchedAt": <KST ISO8601>, "events": [...], "links": [...],
  "verified_official": true|false, "message": ...}`.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
