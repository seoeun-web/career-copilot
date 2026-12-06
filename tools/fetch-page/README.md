# fetch-page

Standalone HTTP tool exposing `POST /fetch` (and `POST /fetch/text`, the same
JSON labeled text/plain — the path Dify uses, since Dify shows an
application/json reply to the agent twice). One call —
`fetch_page(url, exam_name)` — explores the same site from `url` on its
own (up to 8 pages, 40 seconds), scores every page it reads, and returns
the single best page's exam-schedule events. The same rules apply to every
site; nothing is site-specific except two small data tables
(`DEFAULT_EXAM_NAMES`, `EXAM_ALIASES`) and the Q-Net 공지사항 reader below. Registered in Dify as a custom
tool (`openapi.yaml`).

Files: `server.py` (HTTP server, page parser, explorer), `dates.py` (date
parsing), `tables.py` (table → events), `documents.py` (PDF/HWP/HWPX
text), `headless.py` (sandboxed Chromium: render + menu clicks),
`pdf_extract.py`, `tests/` (regression set).

## Run

```bash
export PORT=8787                 # optional, defaults to 8787
export ALLOWED_DOMAINS=example.com,another.com  # optional, extends DEFAULT_ALLOW
.venv/bin/python3 server.py --serve
```

### One-time setup: venv dependencies

Headless rendering, PDF and HWP text and the regression runner need
packages the system Python (PEP 668, no system `pip`) doesn't have:

```bash
cd ~/career-copilot/tools/fetch-page
uv venv .venv
uv pip install --python .venv/bin/python playwright pdfminer.six pyhwp six pyyaml
```

Chromium is the system package (`/usr/bin/chromium`), not Playwright's
download. `start-tool-servers.sh` prefers `.venv/bin/python3`. Each piece
is optional at runtime: without playwright there is no headless step,
without pdfminer no PDF text, without `hwp5txt` (pyhwp) no HWP text —
the rest still works. HWPX needs nothing extra.

## A. Exploring a site (one call)

1. **Step 0 — learned route.** With an `exam_name` (official calls), the
   exam's 학습 경로 is read first with one plain request (a `headless`
   route — only ever a schedule page found past a widget — with a render).
   If that page is already complete for this exam, nothing else is fetched.
2. **Start page**, then the best-scoring **candidate links**, up to
   `MAX_PAGES` (8) pages within `EXPLORE_BUDGET_S` (40 s). Every request's
   timeout shrinks to what's left of the budget.
3. Each page: a plain fetch (hard/soft redirects followed). If that gives
   nothing usable — a JS shell, no labeled dates — and ≥10 s remain, a
   headless render, whose rendered HTML and same-domain JSON XHRs are both
   read. Attachments (PDF/HWP/HWPX) are read as documents. A deep link
   whose plain fetch lands on the main page (an intro/cookie gate —
   topik.go.kr sends every deep link to `/TWMAIN/TWMAIN0010.do` until the
   main page's JS sets a cookie) is rendered at its own URL instead, and
   reopened once in the same browser when the first load bounced.
4. **Candidate links** come from every page read: `<a href>`, a path inside
   `javascript:`/`onclick` (`fnNetFunnelAction('/x.do')`), the body of the
   function an onclick calls (`onclick="fnGoMain()"` → `function
   fnGoMain(){…"/main/mainPage.do"…}`), `<button onclick>`, image `alt`
   text as link text, `<frame>`/`<iframe>` sources, the site map, and
   attachments. Score (`score_link`):
   - +3 per word in the link text: 일정, 시행, 접수, 원서, 연간, 시험안내
     (+3 more for 시험일정/시행일정/접수일정); +1 per schedule word in the
     URL (schedule, calendar, receipt, plan…);
   - +4 if the text names the exam_name (+2 partly), +2 if the URL does;
   - a site map is at least 4; a short menu item +2; an attachment +1;
   - an intro page's way in (홈페이지/메인/바로가기, `/main/`) scores 3;
   - **−10 (never visited)**: 로그인, 회원, 채용, FAQ/자주하는, 마이페이지,
     나의, 개인정보, 이용약관, or login/member/join/recruit/mypage in the URL.
5. **Click fallback.** When no candidate scores ≥3 and ≥18 s remain,
   headless loads the start page and clicks (via `el.click()`, so hidden
   dropdown items work) each short element whose own text contains
   시험일정/시행일정/연간일정/접수안내, up to 4, and the pages they lead to
   become candidates (score 8). One-time parameters (`netfunnel_key`,
   `jsessionid`) are stripped.
6. **Stopping.** Exploration stops at 8 pages / 40 s, or once a page is
   complete for this exam — except that while ≥15 s remain and a strong
   link (score ≥6) is left, it keeps looking for a better page.
   **Widgets**: a schedule read off the start page or a main/index/home
   path (`/TWMAIN/TWMAIN0010.do`, `/main/…`) is `source_kind: "widget"`.
   Then, even when complete and while ≥8 s remain, up to 2 more pages
   (2 extra beyond the 8) are read toward the real schedule page: a link
   whose text names 시험일정/연간일정/시험 안내/일정 안내/접수 일정, else
   the site map (its links become candidates), else headless clicks on
   menu items with those words (`javascript:`/`#` menus).
7. **The answer** is the highest-scoring page (`assess`): +100 if the
   events match `exam_name` (so the right exam always wins), labeled events
   (≤20), 2 × upcoming labeled events (≤15), +10 for an exam-day label,
   +10 for a registration label, +30 if complete; a page with nothing
   usable is capped at 5 before the exam bonus. `visited` in the response
   lists every page read with its score. When a widget was read, a
   non-widget page of the same exam with at least as many rounds (distinct
   `row`s) and labeled items wins even if it scored lower; the widget only
   adds dates that page lacks (`from_widget: true`), and that page is what
   gets learned (as `headless` if plain requests can't read it).

Example — historyexam.go.kr from the bare domain: `/` is an intro page
whose only exits are buttons calling `fnGoMain()`; the function body gives
`/main/mainPage.do`; its menu links are `javascript:void(0)` +
`onclick="fnNetFunnelAction('/…')"`; the 시험 일정 page is linked only
from the 사이트맵. The site's anti-bot layer (mbuster/NetFunnel) answers
the same URL with 200 or 404 inconsistently, so a single fetch can fail
where the next succeeds.

## B. Filtering order (every format)

1. **Noise** is dropped at extraction: text inside `<footer>` or a
   footer/copyright-classed block (its links still count), lines with
   약관 / 개인정보 처리방침 / 등록일 / 작성일 / 게시일 / 공고일자 / 조회수 /
   저작권 / Copyright / "…부터 시행". Dates in a popup/notice layer are kept
   but marked `popup: true`. PDF metadata is never read (body text only),
   and a PDF served as text/html is detected by its signature, never parsed
   as HTML.
2. **exam_name.** Events whose own group/row/label/text/context contain
   every exam_name token (aliases: 토익↔TOEIC, SQLD↔SQL개발자, 컴활↔
   컴퓨터활용능력 …) are kept. If none do, page-level context decides for
   all: the page `<title>`, the text of the link that led to the page, and
   the site's own exam (`DEFAULT_EXAM_NAMES`, e.g. hanja.re.kr →
   한자능력검정 — a single-exam site's schedule page counts even if it
   never repeats the name; multi-exam sites like HSK or KPC still need the
   specific name). If still nothing matches, every event is returned with
   `exam_matched: false` — and nothing is saved to 보관함 or learned.
3. **Upcoming first**, then at most 15 (`total_events` is the full count,
   `truncated: true` when it is larger).
4. **complete** is judged on the filtered events: an exam-day-labeled event
   dated today or later AND a registration-labeled event, AND the exam
   matched. Exam-day labels: 시험일/시험일자/시험일시/국내시험일/응시일/
   시행일/시험기간, or a label that is the exam itself (필기시험, 실기시험,
   정기시험) unless it's about 접수 or results. Registration labels:
   접수/원서/신청 (신청마감일 included).
5. **다음 회차 미공고**: the exam matched but every exam-day date is past
   (a later 성적 발표 doesn't count). Up to 2 same-site 공지/notice/
   시행계획/연간일정/일정 안내 links are then read within the crawl
   budget: future dates there for this exam are added to `events` (with
   `notice_url`); otherwise the response has `status: "다음 회차 미공고"`,
   `last_round: {"name", "date"}` and the board as `notice_url`, instead
   of `complete`. Not a 실패 사례; counts as a 공식 후보 success.
   If the exam matched but no event is dated today or later (and there's no
   past exam-day round), the response keeps `complete: false` and adds
   `status: "다가오는 일정 없음"` — also not a 실패 사례.
6. **Response dedup**: one event per (start, end, text), the one with
   label and row kept (보관함 still gets every labeled event).

**Response cache**: the same url — or the previous answer's `final_url` —
asked again within 10 minutes (never another `visited` url: a page passed
through while exploring is a different page, e.g. another grade's schedule)
with the same exam_name/source_type returns that answer at once with
`cached: true` (`"retry": true` bypasses it). In-process, per server.

## C. Dates (`dates.py`)

Start forms: `YYYY.MM.DD`, `YYYY-MM-DD`, `YYYY/MM/DD`, `YYYY. M. D.`,
`YYYY년 M월 D일`, `YY.MM.DD` (official domain and within ±2 years only —
otherwise not a date at all), `M월 D일` (year unknown). A range is a start,
optional weekday/time (`(화) 10:00`, `오전 9시`), a separator (`~ ∼ 〜 ～ –
—`, ` - ` with spaces, or `부터` — `…부터 1. 19.(월) 18:00까지`), and an end that may omit the year or the
year+month — inherited from the start; an inherited end before the start
rolls to the next year (next month when only the day was given). Output
`start`/`end` are ISO `YYYY-MM-DD` when the year is known, else the literal
`M월 D일` with `year_known: false`. Weekday/time stay in `text`; a same-day
time range (`3. 21.(토) 09:00 ~ 12:00`) is one date. A range broken across
lines at the separator (`… 10:00 ~` / `1. 19.(월) 18:00`) is read as one.

**Table cells only**: `M.D` (`4.4(토)`, `3.3~9`, `2.13.(토)`) and `M월 D일`
take the year the table states in its caption, the heading above it, or
the text right before it (`2026년 … 일정표`, `<2027년도 …>`) —
`year_from_context: true`. A cell's end may also be a bare day (`~9`).

## D. Tables and structure (`tables.py`, parser)

- rowspan/colspan are expanded so every position knows its row and column
  titles; dates are read once, from the cell's own position. Unclosed
  `<td>`/`<tr>` are closed the way browsers do.
- Column titles: leading `<th>`-majority rows (several rows joined:
  `접수기간 / 정기`), or a first row without digits. None → the caption /
  heading labels every date, unless a cell carries its own label.
- Row title: the leading non-date cells (`빅데이터 분석기사 제12회 필기`).
- Key-value tables (`접수기간 | 2026.11.03 ~ 11.10`): the row title is the
  label. Transposed tables (labels down the first column, rounds across the
  top): label = first column(s), row = the column's title cell(s) — two
  title rows under a spanning corner join as `제105회 PBT`.
- A table nested in another table's cell is its own table — unless it is a
  small layout table (≤2 rows, ≤3 cells, no `<th>`: `국내(대한민국) |
  2026.12.15 ~ 12.21`), whose text is read as the enclosing cell's, so the
  dates keep that cell's row and column.
- A year-less cell (`02.20 (토)`) in a table with no stated year takes the
  year of the row's first full date, rolled forward when it sits right of
  that date yet would fall before it (접수 2026.12.15 → 시험 02.20 = 2027).
- Labels outside tables: `이름 :` before a date, a dt/dd pair, or a
  schedule word written right before the date (`시험일2026-12-12`,
  `성적발표일 2026.11.11`) — never a sentence fragment.
- A dl/dt/dd list right after a short round title (`<strong>한국어능력시험
  제105회</strong><dl>…`) gets that title as its `row` — only when it names a
  round/variant (`제N회`, `N차`, PBT/IBT/CBT, 국내/해외, `N월`, 상·하반기,
  정기/수시/추가), is ≤40 chars and has no date.
- `group`: nearest h1-h6, or a tab/card/box title (class `tit`, `title`,
  `card-title`…, outside nav/menus, never a link). A heading that only says
  `… 일정 보기` / `… 일정 조회` (a link to the schedule) is a `group_hint`, not
  the group; a table caption saying `… 일정 보기/안내/확인/조회` or `시험일정`
  never labels its dates. `group_hint`: badge text or a `…type…=` link
  parameter (`exam_type=HSK_IBT`).
- Tabs: a `role=tabpanel`'s name — `aria-label`, the tab its
  `aria-labelledby` points to, the tab whose `aria-controls` is its id, else
  the n-th `role=tab` — is the `group` inside it; hidden panels are read
  too. Headless clicks each `role=tab` (≤8, ≤6 s, never a real link) and
  appends any panel that only appeared on click.
- Duplicates are dropped by (group, row, label, start, end), so two rounds
  on the same day both stay. `pairing_uncertain: true` marks labeled events
  whose (group, row, label) repeats in separate places — nothing on the page
  says which 시험일 goes with which 성적발표.

Fixtures: `tests/fixtures/topik_main.html` (rendered topik.go.kr cards),
`topik_schedule.html` (rendered TWGUID0020 table), `nested_cell_table.html`,
`transposed_table.html`, `tab_panels.html`, `range_formats.html` —
`python3 tests/test_structures.py`.

## E. Formats (`documents.py`)

HTML; AJAX JSON seen by headless (scanned for dates; the JSON itself is
never put in the response; events from JSON have no `label`); PDF (pdfminer
body text — an image-only PDF is reported as "이미지로만 제공"); HWP v5
(`hwp5txt` from pyhwp, 15 s limit); HWPX (zip XML, built in). Documents are
detected by signature (`%PDF`, OLE, zip with `Contents/section*.xml`), not
by URL. Attachment text loses table structure, so its events are often
unlabeled. The HWP path has been checked only for the tool being installed
and runnable, not on a real schedule HWP (none was found on the test sites).

## Body sections (`sections`)

`{"url": ..., "sections": ["응시자격", "서류심사"]}` skips schedule extraction and reads just that one page
(HTML, PDF, HWP/HWPX) for the text after each heading: up to 2 places per heading, 1500 chars each, 8000 in all shared fairly (one place per heading first),
`missing` for headings not found. Headings match with spaces between letters (`자 격 요 건`); a hit followed only by
short lines (a menu) is dropped. HTML is read static first, then rendered headless when a heading is missing
(e.g. Q-net 종목 상세 loads its body by script); escaped HTML in the text is stripped. Same site only, https and
private-IP checks as always; nothing is saved. A comma string or objects (`[{"title": "변경", "keywords": [...]}]`,
as the agent model sometimes sends) also work — only `title` (else `keyword`/`name`) is used.
Self-check: `python3 tests/test_sections.py`.

## Q-Net 공지사항 (`man004.do`)

The one site-specific reader, checked before exploring: a `q-net.or.kr/man004.do` URL with
`id=man00401` (list) or `id=man00402` (detail), any `gSite`/`gId` (gId = 전문자격 seriesCd, 66 청소년지도사).
The list rows only arrive by XHR and a notice opens only by POST, so links can't reach either.
- List (`man00401`, or `man00402` without `ARTL_SEQ`): GET `id=man00401s01&…&page=N` →
  `notices: [{title, date (최종수정일, YYYY-MM-DD), dept, pinned, url}]`. `url` is the man00402 URL with
  `&ARTL_SEQ=<n>` appended — pass it back to fetch_page.
- Detail (`man00402` + `ARTL_SEQ`): POSTs `BOARD_ID=Q001&ARTL_SEQ=<n>…` →
  `notice: {title, date, text (≤8000 chars), truncated, attachments: [{name, url}]}`. An attachment `url`
  (GET `man00402s01`) reads as a document through fetch_page (or `sections`).
- With `sections`: a detail URL reads the notice the same way and finds the titles in `notice.text`
  (`sections`, `missing`, plus the whole `notice`); a list URL ignores `sections` and returns `notices`.

`method: "qnet_notice"`; nothing is saved (no 보관함, 학습 경로, exam_status). A failed read is
`읽을 수 없음`. Self-check: `python3 tests/test_qnet_notice.py`.

## Learned routes (학습 경로)

Keyed by exam_name; stored in `../schedule_cache_store.py`'s
`learned_route` table; read-only via notion-records `list_record
type="학습 경로"`. Saved only for an official call on a verified_official
domain, when the events matched the exam, for a plain-HTTP-replayable
result (html, json, or a redirect result saved as its final URL;
headless/pdf/hwp never). A complete page replaces the route — unless the
existing route was only unreadable this call (counted by schedule-watch
instead); an incomplete-but-usable page is saved only when there is none.
A route that reads fine but has nothing usable is deleted at once.

## 보관함 (schedule cache) and exam status

Every 보관함 row needs a `source`: `upsert_cache_entry` raises
`ValueError` without one (all callers already pass the page URL).

On an official call to a verified_official page whose events matched the
exam (or no exam_name was given), every labeled event is upserted into
보관함 (시험명 + group + 회차 + 항목). Each exam's `complete` flag goes to
`exam_status`; schedule-watch re-runs the whole search for exams still
`complete: false`. `source_type: "user"/"search"` never writes either.

## Allowlist and safety

- `DEFAULT_ALLOW` is empty; `ALLOWED_DOMAINS` (comma-separated) extends it.
  Subdomains are included. Only `https://`, only allowlisted hosts (or, for
  `source_type: "user"/"search"`, the one site asked for), never a private /
  loopback / link-local address — checked on every request, redirect,
  frame, followed link, click destination, and every request headless
  makes (images/fonts/media and downloads blocked).
- Login: `상태: "로그인 필요"` only when the start page redirects to a
  login-looking URL, answers HTTP 401/403, or its main area is the login
  form (a password field outside header/nav/aside/footer/popups AND under
  `LOGIN_MAIN_TEXT_MAX` chars of main-area text outside forms) with no
  schedule event extracted — judged after the headless step, so a JS shell
  whose static HTML is only a login box still gets rendered first
  (`tests/fixtures/js_shell_*.html`). A login box in the site chrome never counts. A
  followed link that hits one is skipped. login/member/
  mypage links are never followed. Nothing is ever typed. The click
  fallback clicks only short elements naming a schedule page, and aborts
  any non-GET navigation (no form can be submitted).
- Pacing: plain requests to one host are ≥0.3 s apart; one headless
  browser at a time; ≤8 pages and 40 s per call; 2 MB per page, 10 MB per
  document.

## source_type

`"official"` (default): an allowlisted start site may follow links across
the allowlist; any other start site stays on itself. `"user"`/`"search"`
always stay on the same site as `url` (Korean-suffix-aware
`derive_base_domain`), with every other guard unchanged.
`verified_official` / `official` (tool response): `true` only for a
government domain (`.go.kr`, `korea.kr`, `gov.kr`) or the official list
(`../official_domains.py` start list + `ALLOWED_DOMAINS` + approved 공식 후보).
"likely" is still used inside for exploration and 학습 경로, but the HTTP
response is decided by the list only (`official_gate`): when `false`, the
response carries `official_note` and its `events`/`rounds` are emptied
(`events_removed`), logged to `../data/unofficial_dates.jsonl` for the weekly
check. Sections mode: a keyword with no heading match returns up to 3
sentence lines containing it (`match: "문단"`). Requests send
`Accept-Language: ko-KR` (headless: `locale="ko-KR"`) so bilingual sites
serve their Korean labels.

## Official score (`official.py`) and 공식 후보

A start site that is neither allowlisted nor `.go.kr` gets
`official_score` + `official_signals` from its first readable page: exam
name's Latin spelling in the domain (+3) — or the exam's issuer domain from
`config/official.yaml` `issuers` (+3, e.g. kca-coffee.org for 바리스타) —
exam name in `<title>` (+2) /
footer (+1), `.or.kr`/`.re.kr`/`.ac.kr` (+2), `search_rank` 1–3 (+2),
linked from an allowlisted/`.go.kr` page fetch-page has read (+3, the
`official_link` table), a 접수/일정 menu (+1); academy/blog/cafe/wiki/shop
words in host or title, or a "N위" claim (−6), sales wording in the footer
(−3), a domain unrelated to the exam (−2), a hyphen/digit-heavy look-alike
domain (−2). At ≥5 (`LIKELY_THRESHOLD`) it is `verified_official:
"likely"`: explored, headless, 2-digit years like an official site — but
never written to 보관함, 학습 경로 or exam_status.

Every matched success of a likely (non-denylisted) domain, or of a
registered one, counts a distinct KST day and stores its dates
(`official_candidate`, `candidate_event`); a failed fetch (읽을 수 없음, 로그인
필요, exam_matched=false — not complete=false) bumps
`consecutive_failures`, a success resets it. notion-records `list_record
type="공식 후보"` shows candidates and registered/revoked domains,
read-only.

### Auto-registration (`approve_domain.py`, `config/`)

**Not chained any more** (2026-12-06): 공식 목록은 내용 점수로 자동 등록하지 않는다
(`../OFFICIAL_DOMAINS.md`). `approve_domain.py --auto` can still be run by hand; it used to run
after every schedule-watch run (`OnSuccess=`/`OnFailure=`). A candidate is
registered (`source="auto"`, `approved_at` = 등록일, reasons kept) when
ALL of `config/official.yaml`'s `auto_register` hold: ≥3 distinct success
days, `official_score` ≥ `min_score`, a verifying TLS certificate
(insecure=false), and ≥1 date also seen in another source — a 보관함 row of
the same exam from another domain, or, when 보관함 has none, a Naver
web/news snippet (see "Comparing sources" below) — and it matches nothing in `config/denylist.txt` (host or
title regexes: blogs, cafes, communities, academies/textbook sales,
shops). A revoked domain is never re-registered automatically.

A registered domain is revoked (`revoked_at`, `revoke_reason`) when its
latest dates conflict with another source or after `revoke_after_failures` (3) consecutive failed
fetches. For `probation_days` (14) after auto-registration it is saved to
보관함 but schedule-watch doesn't edit Notion for it.

```bash
python3 approve_domain.py topcit.or.kr          # manual (source="manual")
python3 approve_domain.py --revoke topcit.or.kr # reason "수동 해제"
python3 approve_domain.py --list
python3 tests/test_auto_register.py             # rule tests (scratch DB)
```

No HTTP API or Dify tool can change the allowlist. Every command first
merges rows stored under a non-base host (`www.x` → `x`); domains given on
the command line are normalized the same way (`official.derive_base_domain`).

### Comparing sources (`official.compare_sources`)

Both sides are turned into date points of one kind each — 시험일, 접수
시작, 접수 마감 (a registration range gives both), 발표 — and only points of
the same exam (`same_exam`: aliases included, both names must cover each
other, so TOEIC ≠ TOEIC 스피킹) and the same kind are compared: same date =
match; same 회차 (제N회 in row/group/label), different date = conflict;
no 회차 on either side: the two nearest future dates of that kind within
±3 days count as the same 회차 (different = conflict); anything else is
incomparable.

Search snippets (`official.compare_with_search`) are compared the same way
after `search_events` reads them: results not naming the exam or on the
candidate's own domain are dropped, each date (`dates.parse_date_spans`,
ranges included; a year-less "10월 30일" gets the year nearest today) takes
the clause right before it as its label. A same-kind, same-date hit is a
"검색 일치"; a different date there is only "불확실" — never a conflict, so
search never revokes anything. `approve_domain.naver_results` searches
(web + news, two phrasings) at most once per candidate domain per KST day;
results are cached in `search_cache` (a failed search isn't cached).

## Weekly report (`weekly_report.py`)

`weekly-report.timer` (Mondays 08:10) writes
`tools/data/reports/weekly-YYYY-MM-DD.json` + `.md` (600, dir 700): period,
auto-registered domains + reasons, revoked domains + reason, the 5
unresolved 실패 사례 retried longest ago, retried now, this week's resolved count, and the latest
daily regression run (`data/regression_last_run.json` from
`run_sites.py --record`). It adds one 변경 알림 line ("[주간 점검] 새 보고서가
있습니다 — 오른쪽 패널에서 확인"). notion-records serves them read-only at
`GET /reports` and `GET /reports/YYYY-MM-DD` (CORS: localhost:8080 /
127.0.0.1:8080 only; not in the Dify schema) for `~/index.html`'s 작업
보고서 panel.

## 실패 사례

Every `/fetch` that ends 읽을 수 없음, 로그인 필요, `complete: false` or
`exam_matched: false` is upserted into `fetch_failure` by (exam_name,
start url) — repeats only bump `count`. A call with `"retry": true` (the
regression run / weekly report re-check) never bumps it, only stamps
`last_retry`; retries pick the 5 unresolved cases retried longest ago; a later complete, matched call for
the same pair sets `resolved_at` (so does a 다음 회차 미공고 / 다가오는 일정 없음
read, which is a normal state). `exam_matched: false` rows are 소스 교체 필요:
the URL is another exam's page, so they're never retried and the weekly
report lists them separately. notion-records `list_record
type="실패 사례"` lists them; `sites_yaml_후보: true` marks resolved ones.

## Response shape

`{"success": true, "상태": "읽음"|"로그인 필요"|"읽을 수 없음", "source",
"fetchedAt", "events": [...≤15], "total_events", "truncated", "rounds"
(≤10, see below), "verified_official",
"official_score"/"official_signals" (non-allowlisted start site),
"method", "complete" (or "status": "다음 회차 미공고" + "last_round"),
"notice_url", "cached", "exam_matched" (with exam_name), "final_url" (when
not `url`), "learned_from" (when the learned route won), "visited":
[{"url", "score"}…≤10], "links" (only when not complete and no events: ≤8 schedule-related
links, `[ ]` → `「 」`), "message"}`. Events: `group`, `group_hint`, `row`,
`label`, `start`, `end`, `text` (≤ ~120 chars around the date), `context`
(only when no label), `year_known`, `year_from_2digit`,
`year_from_context`, `popup`, `round`/`title_unreadable` (round-title
tables) — empty/false ones omitted.

**Round-title tables** (`tables.py` 5, e.g. kca-coffee.org): group headers
(필기 / 실기) each over a "제목 | 일시" pair, every title naming its round and
stage ("145-2회(2급)필기 접수"). The groups are independent lists, so a date
takes round/stage from the title beside it and its type from the group
header — never from the row. Year-less "1/9" cells take the year nearest the
previous date in the table ("2026년 12/21" … "1/4" → 2027). `rounds` regroups
them: `{"round", "track", "필기": {"접수", "시험", "발표"}, "실기": {…}}`, only
rounds with a date today or later, `misaligned: true` when a type's dates
are out of 접수 < 시험 < 발표 order, a title names the other type, or a stage
has two dates; `rounds_truncated`/`total_rounds` past 10. Pre-request
failures: `{"success": false, "message": "요청 실패: …"}`.

## F. Regression set (`tests/`)

`tests/sites.yaml` lists each site's start URL, exam_name and expectation
(`upcoming_exam`, `registration`, `exam_matched`, or `unavailable` for a
site with nothing readable). `tests/run_sites.py` runs them all and prints
a table: pass, chosen page, method, labeled/total events, complete, pages
visited, seconds, response KB.

```bash
.venv/bin/python3 tests/run_sites.py            # via the running server
.venv/bin/python3 tests/run_sites.py --fresh    # in-process, empty DB: exploration from scratch
.venv/bin/python3 tests/run_sites.py --only HSK # name substring, repeatable
.venv/bin/python3 tests/run_sites.py --record   # log pass/fail flips to 변경 알림
.venv/bin/python3 tests/run_sites.py --no-failures  # skip the 실패 사례 retry
python3 tests/test_login.py && python3 tests/test_failure_cause.py \
  && python3 tests/test_auto_register.py && python3 tests/test_rounds.py \
  && python3 official.py  # rule self-checks
```

After the sites, the 5 unresolved 실패 사례 retried longest ago (not
already in sites.yaml) are retried with `"retry": true`; one that now passes with `complete: true` is marked resolved
and shown as a sites.yaml 후보.

Daily: `schedule-watch.service` triggers `fetch-page-regression.service`
(`OnSuccess=`/`OnFailure=`), which runs `--record` against the server and
appends to `~/.local/state/dify-notion-tools/regression.log`. Only a site
whose result flipped since the last recorded run gets a 변경 알림 entry
("… 일정 자동 확인 실패" / "… 복구"), so a site that stays broken isn't
re-announced every day.

## Register as a Dify custom tool

Import `openapi.yaml` as a custom tool schema in Dify, and set
`servers[0].url` to wherever this server is reachable.
