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

Scanned for `YYYY.MM.DD`, `YYYY-MM-DD`, `YYYY년 MM월 DD일`, and the
year-less `M월 D일`. Matched text is never reformatted or guessed —
`start`/`end` are the literal matched substrings, and a year is never
inferred for a year-less date (`year_known: false` marks it; `true` only
when every date in the event's start/end began with an explicit 4-digit
year — a range mixing a year-bearing date with a year-less one is
`false`). Two dates joined by `~` in the same line/cell/dd become one
range event; other matches become single-date events (`start == end`).

Every event carries `group` and `label`, from whichever of these three
sources applies:

- **Inside a `<table>`**: each cell is scanned on its own (not flattened
  together with its row-mates), so a range spanning two cells is never
  wrongly merged. `row` is the verbatim text of that row's first cell;
  `label` is the column header (the first row where at least half the
  cells are `<th>`; no such row, or no header for that column → falls
  back to sniffing a "이름 :" prefix straight off the cell text, same as
  free text below; still nothing → `""`, never guessed). `group` is the
  nearest heading (`<h1>`-`<h6>`) before that `<table>` opened.
- **A definition list (`<dl><dt>...</dt><dd>...</dd></dl>`)**: each
  `<dd>`'s dates are labeled with its `<dt>`'s text verbatim (e.g.
  `<dt>접수기간</dt>` labels everything in the following `<dd>`). `row` is
  always `""` here (no table row concept). Used for per-session pages
  like HSK's `schedule.aspx?exam_type=...`, which has no table at all.
- **Free-flowing text** (not inside a table or dt/dd): the line-based
  scan, now also sniffing a label from the "이름 :" immediately before
  the date (e.g. "시험일자 : 10월 17일" → `label: "시험일자"`; no such
  prefix → `""`, never guessed). `row` is always `""`.

In every case, `group` is the verbatim text of the nearest preceding
heading (`<h1>`-`<h6>`) — `""` if none precedes it — so a page with
several exam blocks, each under its own heading (e.g. HSK's main page:
HSK IBT / HSK 지필 / HSKK IBT / YCT, each further split into sub-headings
like "중국어 능력 평가 1-6급"), keeps each block's 시험일자/접수기간 pairs
distinguishable instead of flattening every block into one
undifferentiated sequence — two events from the same block always share
the same `group`. A page's table and dt/dd content is excluded from the
free-text scan, so the same date is never reported twice.

A date next to 약관/개인정보처리방침/개인정보취급방침/시행일/공고일자/게시일/
저작권 (terms of service, privacy policy, enactment/notice/posting dates,
copyright) is dropped — those are page boilerplate, never a real exam
date.

`events` is deduplicated by `(group, label, start, end)` (an identical
combination surfaces only once), then capped at 30 with rows dated today
(KST) or later listed first (document order preserved within that group,
then the rest) — see `total_events` for the count before capping and
deduplication. A page with no dates returns `events: []`.

## Link extraction

Every `<a href>` on the page (menu or body) whose resolved absolute URL
is `https://` and on the domain allowlist (subdomains included) is
returned as `{"text": ..., "url": ...}`, in document order, deduplicated,
non-empty text only, capped at 20. Links to disallowed domains, non-https
links, `#fragment`/`javascript:`/`mailto:`/`tel:` links are dropped. Link
text is the page's own text (only whitespace is collapsed) — never
paraphrased. **Omitted (`[]`) whenever any event came from a table** —
that table is usually the point of the page, and skipping links keeps
the response smaller.

## Schedule-cache auto-save (보관함)

When `source_type` is `"official"` (default) **and** the fetched page
resolves as `verified_official`, every event with a non-empty `label` —
table, dt/dd, or free text alike — is automatically upserted (by
시험명+group+회차+항목) into the local SQLite 시험 일정 보관함 store at
`../data/schedule_cache.db`, via the shared `../schedule_cache_store.py`
module (`upsert_cache_entry`). [notion-records](../notion-records/)'
`list_record type="보관함"` reads from that same store. `source_type:
"user"/"search"` never writes to it, even if the page happens to verify
as official. A cache-write failure is logged but never affects the
`/fetch` response. This is the *only* automatic writer to the cache — see
that module's docstring for the other one (schedule-watch).

- **시험명 (exam_name)**: the optional `exam_name` request field, used
  verbatim as the save key's 시험명 — it never affects any date value.
  Omit it to fall back to a friendly per-domain default (`DEFAULT_EXAM_NAMES`
  in `server.py`, e.g. `hsk-korea.co.kr` -> `"HSK"`, `toeic.co.kr` ->
  `"TOEIC"`), or the bare domain if the site has none configured.
- **group**: saved alongside 회차/항목 as part of the upsert key, so a
  page with no table at all (e.g. a plain exam-info page whose blocks are
  only distinguished by their headings) doesn't collide different blocks'
  같은-label events into one row — see "Date extraction" above for what
  `group` is.
- A date that couldn't be normalized (e.g. no year, like `"11월 16일"`)
  is saved with `start`/`end` left unset — `text` still keeps the literal
  value fetch-page found, so nothing is silently lost even when the date
  itself can't be compared/sorted.

## Response shape

- Failures caught before any request is attempted (bad input, disallowed
  domain, non-https, private IP, blocked/too-many redirects) return
  `{"success": false, "message": "요청 실패: <reason>"}`.
- An actual fetch attempt always returns `{"success": true, "상태": ...,
  "source": ..., "fetchedAt": <KST ISO8601>, "events": [...],
  "total_events": <int>, "links": [...], "verified_official": true|false,
  "message": ...}`.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
