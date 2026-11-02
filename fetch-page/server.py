#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /fetch.

Fetches a single HTTPS page from an allowlisted domain and extracts any
date/period mentions from its visible text. Never logs in, never follows
a redirect outside the allowlist, never evaluates JavaScript.

Run with `--serve`; listens on PORT (default 8787). Intended to be
registered as a Dify custom tool via openapi.yaml in this directory.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

# ../schedule_cache_store.py — the one shared module that writes the
# schedule cache (see its docstring). fetch-page is its only automatic
# writer; notion-records only reads it, schedule-watch writes through the
# same upsert_cache_entry function.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import schedule_cache_store as cache_store  # noqa: E402

# Domains this tool is allowed to fetch from. Empty by default — add real
# hostnames here, or extend at runtime via the ALLOWED_DOMAINS env var
# (comma-separated). A subdomain of an allowed domain is allowed too.
DEFAULT_ALLOW: list[str] = []

USER_AGENT = "fetch-page-tool/1.0"
FETCH_TIMEOUT = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
JS_ONLY_TEXT_THRESHOLD = 200  # heuristic: fewer non-whitespace chars than this looks like a JS shell
MAX_SOFT_REDIRECTS = 3  # meta-refresh / script-redirect / frame hops, separate from HTTP 3xx hops
MAX_EVENTS = 30  # events capped in the response; total_events reports the true count

KST = ZoneInfo("Asia/Seoul")

# Most-specific-first: a leading 4-digit year must be tried before the
# bare "M월 D일" alternative, otherwise re.finditer would happily match
# just the "10월30일" tail of "2026년10월30일" and silently drop the year.
DATE_PATTERN = re.compile(
    r"\d{4}\.\d{1,2}\.\d{1,2}"
    r"|\d{4}-\d{1,2}-\d{1,2}"
    r"|\d{4}년\s*\d{1,2}월\s*\d{1,2}일"
    r"|\d{1,2}월\s*\d{1,2}일"
)
LOGIN_URL_RE = re.compile(r"(?:^|[/.])(login|signin|sign-in|log-in)(?:[/?._-]|$)", re.IGNORECASE)

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

# A date next to any of these words is boilerplate (terms of service,
# privacy policy, when a notice took effect/was posted), never a real
# exam date — excluded regardless of how it was extracted.
BOILERPLATE_KEYWORDS = (
    "약관", "개인정보처리방침", "개인정보취급방침", "시행일", "공고일자", "게시일", "저작권",
)


def is_boilerplate(text: str) -> bool:
    return any(k in text for k in BOILERPLATE_KEYWORDS)


def _year_known(date_text: str) -> bool:
    return bool(re.match(r"^\d{4}", date_text))

META_REFRESH_RE = re.compile(
    r'<meta\s+[^>]*http-equiv=["\']refresh["\'][^>]*content=["\']?[^"\';]*;\s*url=([^"\'>\s]+)',
    re.IGNORECASE,
)
JS_LOCATION_ASSIGN_RE = re.compile(
    r"(?:window\.location|document\.location|location)(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
JS_LOCATION_REPLACE_RE = re.compile(r"location\.replace\(\s*['\"]([^'\"]+)['\"]\s*\)", re.IGNORECASE)
FRAME_SRC_RE = re.compile(r'<i?frame\s+[^>]*\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)

BLOCK_TAGS = {
    "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "header", "footer", "table", "ul", "ol", "blockquote",
}
SKIP_TAGS = {"script", "style", "noscript", "template"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("fetch_page")


# --- HTML text extraction -----------------------------------------------


LABEL_PREFIX_RE = re.compile(r"([^:\n：]{1,30}?)\s*[:：]\s*$")


def sniff_label(prefix_text: str) -> str:
    """The "이름 :" immediately before a date in free-flowing text (e.g.
    "시험일자 : 10월 17일" -> "시험일자"). Never guessed — "" if no such
    prefix is found."""
    m = LABEL_PREFIX_RE.search(prefix_text)
    if not m:
        return ""
    return m.group(1).strip(" \t-•*·")


class PageParser(HTMLParser):
    """A single parse pass producing everything fetch_page's event
    extraction needs:

      - chunks / get_text(): the flattened non-table, non-dt/dd visible
        text (same role the old TextExtractor played) — used for the
        JS-only-page length heuristic and as the source for the
        line-based date scan.
      - grouped_lines(): that same text split into non-empty lines, each
        tagged with the nearest preceding heading (h1-h6) text as its
        `group` — so a page with several exam blocks (e.g. HSK IBT / HSK
        지필 / HSKK / YCT, each under its own heading) keeps each block's
        시험일자/접수기간 lines distinguishable instead of flattening
        every block into one undifferentiated sequence.
      - labeled_segments: 정의 목록 (dl/dt/dd) pairs — each dd's text,
        tagged with its dt's text as `label` and the heading active at
        that point as `group`.
      - tables: table rows (as the old TableParser produced), each table
        additionally tagged with the heading active when its <table>
        opened.
      - links, has_password_input: unchanged.

    Table and dt/dd content is excluded from the general chunks/line
    stream (table content always was) so the same date is never scanned
    twice under two different extraction paths.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.links: list[dict] = []
        self.has_password_input = False
        self.labeled_segments: list[dict] = []
        self.tables: list[dict] = []

        self._skip_depth = 0
        self._anchor_depth = 0
        self._anchor_href: str | None = None
        self._anchor_text_parts: list[str] = []

        self.current_group = ""
        self._group_marks: list[tuple[int, str]] = [(0, "")]
        self._heading_depth = 0
        self._heading_parts: list[str] = []

        self._dt_depth = 0
        self._dt_parts: list[str] = []
        self._dd_depth = 0
        self._dd_parts: list[str] = []
        self._current_dt_label: str | None = None

        self._table_depth = 0
        self._table_stack: list[list[list[dict]]] = []
        self._table_group_stack: list[str] = []
        self._row: list[dict] | None = None
        self._cell: list[str] | None = None
        self._cell_tag: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip_depth += 1
            return

        if tag == "input" and (dict(attrs).get("type") or "").lower() == "password":
            self.has_password_input = True
        if tag == "a":
            if self._anchor_depth == 0:
                self._anchor_href = dict(attrs).get("href")
                self._anchor_text_parts = []
            self._anchor_depth += 1

        if tag == "table":
            self._table_depth += 1
            self._table_stack.append([])
            self._table_group_stack.append(self.current_group)
        elif self._table_depth:
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th"):
                if self._row is not None:
                    self._cell = []
                    self._cell_tag = tag
            elif tag == "br" and self._cell is not None:
                self._cell.append("\n")
        else:
            if tag == "dl":
                self._current_dt_label = None
            elif tag == "dt":
                self._dt_depth += 1
                if self._dt_depth == 1:
                    self._dt_parts = []
            elif tag == "dd":
                self._dd_depth += 1
                if self._dd_depth == 1:
                    self._dd_parts = []
            elif tag in HEADING_TAGS:
                self._heading_depth += 1
                if self._heading_depth == 1:
                    self._heading_parts = []

        if tag in BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return

        if tag == "a" and self._anchor_depth > 0:
            self._anchor_depth -= 1
            if self._anchor_depth == 0:
                self.links.append({"href": self._anchor_href, "text": "".join(self._anchor_text_parts)})
                self._anchor_href = None
                self._anchor_text_parts = []

        if tag in ("td", "th") and self._table_depth:
            if self._row is not None and self._cell is not None:
                self._row.append({"tag": self._cell_tag, "text": "".join(self._cell)})
            self._cell = None
            self._cell_tag = None
        elif tag == "tr" and self._table_depth:
            if self._table_stack and self._row is not None:
                self._table_stack[-1].append(self._row)
            self._row = None
        elif tag == "table":
            if self._table_stack:
                table_rows = self._table_stack.pop()
                table_group = self._table_group_stack.pop()
                if not self._table_stack:
                    self.tables.append({"group": table_group, "rows": table_rows})
            self._table_depth = max(0, self._table_depth - 1)
        elif not self._table_depth:
            if tag == "dt" and self._dt_depth > 0:
                self._dt_depth -= 1
                if self._dt_depth == 0:
                    label = re.sub(r"\s+", " ", "".join(self._dt_parts)).strip()
                    if label:
                        self._current_dt_label = label
            elif tag == "dd" and self._dd_depth > 0:
                self._dd_depth -= 1
                if self._dd_depth == 0:
                    text = re.sub(r"\s+", " ", "".join(self._dd_parts)).strip()
                    if text and self._current_dt_label:
                        self.labeled_segments.append(
                            {"label": self._current_dt_label, "group": self.current_group, "text": text}
                        )
            elif tag in HEADING_TAGS and self._heading_depth > 0:
                self._heading_depth -= 1
                if self._heading_depth == 0:
                    heading_text = re.sub(r"\s+", " ", "".join(self._heading_parts)).strip()
                    if heading_text and heading_text != self.current_group:
                        self.current_group = heading_text
                        self._group_marks.append((len("".join(self.chunks)), self.current_group))

        if tag in BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._table_depth:
            if self._cell is not None:
                self._cell.append(data)
            return
        if self._dt_depth:
            self._dt_parts.append(data)
        if self._dd_depth:
            self._dd_parts.append(data)
        if self._heading_depth:
            self._heading_parts.append(data)
        if not self._dt_depth and not self._dd_depth:
            self.chunks.append(data)
        if self._anchor_depth > 0:
            self._anchor_text_parts.append(data)

    def get_text(self) -> str:
        return "".join(self.chunks)

    def grouped_lines(self) -> list[tuple[str, str]]:
        """[(group, line_text)] for every non-empty line of the general
        text stream, each tagged with whichever heading was most recently
        closed before that point in the document (never guessed — "" if
        none preceded it)."""
        text = self.get_text()
        marks = self._group_marks
        mark_idx = 0
        current_group = ""
        result = []
        offset = 0
        for raw_line in text.split("\n"):
            while mark_idx < len(marks) and marks[mark_idx][0] <= offset:
                current_group = marks[mark_idx][1]
                mark_idx += 1
            line = re.sub(r"\s+", " ", raw_line).strip()
            if line:
                result.append((current_group, line))
            offset += len(raw_line) + 1
        return result


def parse_page(html_text: str) -> PageParser:
    parser = PageParser()
    try:
        parser.feed(html_text)
    except Exception:
        pass
    return parser


def extract_links(raw_links: list[dict], base_url: str, allowed: set[str], limit: int = 20) -> list[dict]:
    out = []
    seen = set()
    for link in raw_links:
        href = (link.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:")):
            continue
        absolute = urllib.parse.urljoin(base_url, href)
        parsed = urllib.parse.urlsplit(absolute)
        if parsed.scheme != "https" or not is_domain_allowed(parsed.hostname or "", allowed):
            continue
        text = re.sub(r"\s+", " ", link.get("text", "")).strip()
        if not text:
            continue
        key = (text, absolute)
        if key in seen:
            continue
        seen.add(key)
        out.append({"text": text, "url": absolute})
        if len(out) >= limit:
            break
    return out


def pair_dates_in_segment(line: str) -> list[tuple[int, bool, str, str]]:
    """Finds date matches in one line/cell of text and pairs adjacent
    matches joined by '~' into a single range; other matches become
    single-date spans (start == end). Returns a list of
    (pos, year_known, start, end) tuples: `pos` is the character offset of
    the span's first date (used to sniff a label from the text right
    before it), and `year_known` is whether BOTH dates in the span began
    with a 4-digit year (a range can mix formats, e.g. "2026년10월30일 ~
    11월16일" — the end date's year is never guessed from the start's)."""
    matches = list(DATE_PATTERN.finditer(line))
    spans = []
    i = 0
    while i < len(matches):
        m = matches[i]
        if i + 1 < len(matches) and "~" in line[m.end() : matches[i + 1].start()]:
            end_text = matches[i + 1].group()
            spans.append((m.start(), _year_known(m.group()) and _year_known(end_text), m.group(), end_text))
            i += 2
            continue
        spans.append((m.start(), _year_known(m.group()), m.group(), m.group()))
        i += 1
    return spans


def extract_line_events(lines: list[tuple[str, str]]) -> list[dict]:
    """General free-text events: `lines` is [(group, line_text)]. `label`
    is sniffed from the "이름 :" immediately before the date — never
    guessed, "" if none is found. A line mentioning terms-of-service,
    privacy-policy, enactment, or notice/posting dates is dropped
    entirely — those are never real exam dates."""
    events = []
    for group, line in lines:
        if is_boilerplate(line):
            continue
        for pos, year_known, start, end in pair_dates_in_segment(line):
            events.append(
                {
                    "group": group, "label": sniff_label(line[:pos]), "row": "",
                    "start": start, "end": end, "text": line, "year_known": year_known,
                }
            )
    return events


def extract_labeled_segment_events(segments: list[dict]) -> list[dict]:
    """정의 목록 (dl/dt/dd) events: each dd's text, labeled by its dt."""
    events = []
    for seg in segments:
        text, label = seg["text"], seg["label"]
        if is_boilerplate(text) or is_boilerplate(label):
            continue
        for pos, year_known, start, end in pair_dates_in_segment(text):
            events.append(
                {
                    "group": seg["group"], "label": label, "row": "",
                    "start": start, "end": end, "text": text, "year_known": year_known,
                }
            )
    return events


def extract_cell_events(cell_text: str, row_label: str, col_label: str, group: str) -> list[dict]:
    line = re.sub(r"\s+", " ", cell_text).strip()
    if not line or is_boilerplate(line):
        return []
    events = []
    for pos, year_known, start, end in pair_dates_in_segment(line):
        # A column header (th) is the primary label source; a headerless
        # table (or a header-less column) falls back to sniffing a
        # "이름 :" prefix directly off the cell text, same as free text.
        label = col_label or sniff_label(line[:pos])
        events.append(
            {
                "group": group, "row": row_label, "label": label,
                "start": start, "end": end, "text": line, "year_known": year_known,
            }
        )
    return events


def table_text_length(tables: list[dict]) -> int:
    """Non-whitespace character count across all table cells — added back
    into the JS-only-page length heuristic, since table text is excluded
    from the general text stream (see PageParser) to avoid duplicating
    dates between the line-based and table-based extractors."""
    return sum(len(re.sub(r"\s+", "", cell["text"])) for t in tables for row in t["rows"] for cell in row)


def labeled_segment_text_length(segments: list[dict]) -> int:
    """Same role as table_text_length, for dt/dd-sourced text — also
    excluded from the general text stream, so it must be added back for
    the JS-only-page heuristic (otherwise a page built mostly of
    <dl>/<dt>/<dd> blocks, like HSK's per-session schedule page, could be
    mistaken for a JS shell with almost no real content)."""
    return sum(len(re.sub(r"\s+", "", seg["label"] + seg["text"])) for seg in segments)


def extract_table_events(tables: list[dict]) -> list[dict]:
    events = []
    for table in tables:
        rows = table["rows"]
        group = table["group"]
        if not rows:
            continue
        # The first row where at least half the cells are <th> is treated
        # as the header row (column index -> header text). No such row ->
        # headers stay empty and every event's label is "" (never guessed).
        header_idx = None
        headers: dict[int, str] = {}
        for ridx, row in enumerate(rows):
            if row and 2 * sum(1 for c in row if c["tag"] == "th") >= len(row):
                header_idx = ridx
                for cidx, cell in enumerate(row):
                    label = re.sub(r"\s+", " ", cell["text"]).strip()
                    if label:
                        headers[cidx] = label
                break
        for ridx, row in enumerate(rows):
            if ridx == header_idx or not row:
                continue
            row_label = re.sub(r"\s+", " ", row[0]["text"]).strip()
            for cidx, cell in enumerate(row):
                events.extend(extract_cell_events(cell["text"], row_label, headers.get(cidx, ""), group))
    return events


def dedup_events(events: list[dict]) -> list[dict]:
    """Keeps only the first occurrence of each (group, label, start, end)
    combination — document order preserved."""
    seen = set()
    out = []
    for ev in events:
        key = (ev.get("group", ""), ev.get("label", ""), ev.get("start"), ev.get("end"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ev)
    return out


def parse_date_loose(s: str) -> date | None:
    s = (s or "").strip()
    m = re.match(r"^(\d{4})[.\-](\d{1,2})[.\-](\d{1,2})$", s)
    if not m:
        m = re.match(r"^(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일$", s)
    if not m:
        return None  # e.g. "M월 D일" has no year and can't be safely parsed
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _cache_date(s: str | None) -> str | None:
    """Normalize a table event's literal date string ("2026.10.31" /
    "2026-10-31") to ISO YYYY-MM-DD for the schedule cache only — never
    touches the literal strings returned in the API's `events` field."""
    d = parse_date_loose(s)
    return d.isoformat() if d else None


def save_verified_events_to_cache(
    events: list[dict], current_url: str, source_type: str | None, exam_name: str | None
) -> None:
    """The schedule cache's only automatic writer. Saves every event with
    a non-empty label — table, dt/dd, or free text alike — as-is (upsert
    by 시험명+group+회차+항목) only when this fetch is for an
    official/default source_type AND the current page is verified_official
    — source_type="user"/"search" is never trusted here even if the page
    happens to resolve as verified_official. A cache-write failure must
    never break the actual /fetch response, hence the broad except.

    `exam_name` is the caller-supplied name (e.g. "HSK 지필"); falls back
    to a friendly per-domain default (see DEFAULT_EXAM_NAMES), then the
    bare domain if the site has no configured default. It is only ever
    used as part of the cache's lookup key — it never touches any date
    value.

    Two events can share the same (group, row, label) — e.g. a table
    cell with two date spans ("정기접수: ... 특별추가: ...") — so these are
    collapsed to the last one (document order) before upserting, one call
    per key. Upserting every one in sequence would otherwise
    overwrite-then-immediately-revert the row within a single fetch,
    writing spurious entries into the history table on every single fetch
    even when nothing actually changed."""
    if source_type not in (None, "official"):
        return
    hostname = urllib.parse.urlsplit(current_url).hostname or ""
    if not is_verified_official(hostname):
        return
    resolved_exam_name = exam_name.strip() if isinstance(exam_name, str) and exam_name.strip() else default_exam_name(hostname)
    by_key: dict[tuple[str, str, str], dict] = {}
    for ev in events:
        if ev.get("label"):
            by_key[(ev.get("group", ""), ev.get("row", ""), ev["label"])] = ev
    for (group, row, label), ev in by_key.items():
        try:
            cache_store.upsert_cache_entry(
                exam_name=resolved_exam_name,
                group=group,
                row=row,
                label=label,
                start=_cache_date(ev.get("start")),
                end=_cache_date(ev.get("end")),
                text=ev.get("text"),
                source=current_url,
            )
        except Exception:
            logger.exception("보관함 저장 실패 (exam_name=%s)", resolved_exam_name)


def prioritize_events(events: list[dict], today: date, limit: int) -> tuple[list[dict], int]:
    """Rows with a start/end date on or after `today` are listed first
    (document order preserved within each group); events whose date can't
    be parsed (e.g. "M월 D일", no year) are treated as not-clearly-future.
    Returns (events capped at `limit`, total count before capping)."""
    total = len(events)
    future, other = [], []
    for ev in events:
        d = parse_date_loose(ev.get("start")) or parse_date_loose(ev.get("end"))
        (future if d is not None and d >= today else other).append(ev)
    return (future + other)[:limit], total


def looks_like_login_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return bool(LOGIN_URL_RE.search(parsed.path)) or bool(LOGIN_URL_RE.search(parsed.netloc))


def _in_script_tag(html_text: str, pos: int) -> bool:
    last_open = html_text.rfind("<script", 0, pos)
    if last_open == -1:
        return False
    last_close = html_text.rfind("</script", 0, pos)
    return last_open > last_close


def _is_commented_out(html_text: str, pos: int) -> bool:
    """True if `pos` is dead code: after `//` on its own line, or inside a
    `<!-- -->` block that is NOT the classic "hide this <script> body from
    old browsers" wrapper (which still executes and is not disabled).
    A regex-only approximation (we never execute JS) — good enough to skip
    the common case of a dead redirect left behind in a real comment."""
    line_start = html_text.rfind("\n", 0, pos) + 1
    if "//" in html_text[line_start:pos]:
        return True
    if _in_script_tag(html_text, pos):
        return False
    last_open = html_text.rfind("<!--", 0, pos)
    last_close = html_text.rfind("-->", 0, pos)
    return last_open > last_close


def detect_soft_redirect(html_text: str, meaningful_len: int) -> tuple[str, str] | None:
    """Pattern-match (never execute) a meta-refresh, JS location assignment, or a
    frame/iframe that is plausibly the page's real content, in that priority order.
    Matches inside comments are ignored.

    Only considered on pages that are already too thin to stand on their own
    (meaningful_len below the JS-only threshold). A content-rich page can
    contain a `location.href = ...` buried in a conditional branch we have no
    way to evaluate without running JS (e.g. an auth check that is false for
    this particular page) — treating every such page as a redirect would
    throw away real, already-readable content on a false pretext.
    """
    if meaningful_len >= JS_ONLY_TEXT_THRESHOLD:
        return None

    m = META_REFRESH_RE.search(html_text)
    if m and not _is_commented_out(html_text, m.start()):
        return "meta refresh", m.group(1).strip()

    candidates = [
        (mm.start(), mm.group(1))
        for mm in JS_LOCATION_ASSIGN_RE.finditer(html_text)
        if not _is_commented_out(html_text, mm.start())
    ]
    candidates += [
        (mm.start(), mm.group(1))
        for mm in JS_LOCATION_REPLACE_RE.finditer(html_text)
        if not _is_commented_out(html_text, mm.start())
    ]
    if candidates:
        candidates.sort(key=lambda c: c[0])
        return "script redirect", candidates[-1][1].strip()

    for mm in FRAME_SRC_RE.finditer(html_text):
        if not _is_commented_out(html_text, mm.start()):
            return "frame/iframe", mm.group(1).strip()

    return None


# --- allowlist / SSRF guards ----------------------------------------------


def get_allowed_domains() -> set[str]:
    allowed = {d.lower() for d in DEFAULT_ALLOW}
    for d in os.environ.get("ALLOWED_DOMAINS", "").split(","):
        d = d.strip().lower()
        if d:
            allowed.add(d)
    return allowed


def is_domain_allowed(hostname: str, allowed: set[str]) -> bool:
    hostname = (hostname or "").lower()
    return any(hostname == a or hostname.endswith("." + a) for a in allowed)


# Korean second-level public-suffix labels where the registrable domain is
# the label in front of them (e.g. "q-net.or.kr", not "or.kr"). Not a full
# public-suffix-list implementation — good enough to scope same-domain
# navigation for source_type="user"/"search" without a PSL dependency.
KR_SLD_SUFFIXES = {"co.kr", "or.kr", "go.kr", "ac.kr", "ne.kr", "pe.kr", "re.kr", "ms.kr", "hs.kr", "es.kr"}


def derive_base_domain(hostname: str) -> str:
    labels = (hostname or "").lower().split(".")
    if len(labels) <= 2:
        return ".".join(labels)
    last_two = ".".join(labels[-2:])
    if last_two in KR_SLD_SUFFIXES:
        return ".".join(labels[-3:])
    return last_two


# Friendly default 보관함 시험명 per base domain, used only when a /fetch
# call doesn't pass its own `exam_name` — a caller that does should still
# prefer the page's own name (e.g. "HSK 지필") over the bare domain.
DEFAULT_EXAM_NAMES = {
    "hsk-korea.co.kr": "HSK",
    "toeic.co.kr": "TOEIC",
    "opic.or.kr": "OPIc",
    "teps.or.kr": "TEPS",
    "jlpt.or.kr": "JLPT",
    "q-net.or.kr": "Q-Net",
    "korcham.net": "상공회의소",
    "historyexam.go.kr": "한국사능력검정시험",
    "kpc.or.kr": "KPC",
}


def default_exam_name(hostname: str) -> str:
    base = derive_base_domain(hostname)
    return DEFAULT_EXAM_NAMES.get(base, base)


def is_verified_official(hostname: str) -> bool:
    hostname = (hostname or "").lower()
    if hostname == "go.kr" or hostname.endswith(".go.kr"):
        return True
    return is_domain_allowed(hostname, get_allowed_domains())


def unsafe_host_reason(hostname: str) -> str | None:
    try:
        infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return "도메인을 확인할 수 없습니다"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return "도메인을 확인할 수 없습니다"
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return "사설 IP 또는 로컬 주소로는 요청할 수 없습니다"
    return None


def validate_url_or_reason(url: str, allowed_override: set[str] | None = None) -> str | None:
    """allowed_override, when given, replaces the configured allowlist check
    with membership in that specific set (used by source_type="user"/"search"
    to scope navigation to the single site the caller originally asked for,
    instead of the globally configured domain allowlist). https-only and the
    private-IP/SSRF check always apply regardless."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return "https만 허용됩니다"
    if not parsed.hostname:
        return "URL 형식이 올바르지 않습니다"
    if allowed_override is not None:
        if not is_domain_allowed(parsed.hostname, allowed_override):
            return "다른 도메인으로 이동할 수 없습니다"
    else:
        allowed = get_allowed_domains()
        if not allowed:
            return "허용된 도메인이 설정되지 않았습니다"
        if not is_domain_allowed(parsed.hostname, allowed):
            return f"허용되지 않는 도메인입니다 (허용: {', '.join(sorted(allowed))})"
    return unsafe_host_reason(parsed.hostname)


# --- fetch orchestration ---------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def normalize_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/%")
    query = urllib.parse.quote(parts.query, safe="=&%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _result(
    status: str,
    source: str,
    message: str,
    events: list[dict] | None = None,
    total_events: int | None = None,
    links: list[dict] | None = None,
    verified_official: bool | None = None,
) -> dict:
    events = events or []
    return {
        "success": True,
        "상태": status,
        "source": source,
        "fetchedAt": datetime.now(KST).isoformat(),
        "events": events,
        "total_events": total_events if total_events is not None else len(events),
        "links": links or [],
        "verified_official": verified_official,
        "message": message,
    }


def _fail(reason: str) -> dict:
    return {"success": False, "message": f"요청 실패: {reason}"}


def fetch_page(url, source_type: str | None = None, exam_name: str | None = None) -> dict:
    if not isinstance(url, str) or not url.strip():
        return _fail("url 값이 올바르지 않습니다")
    if source_type is not None and source_type not in ("official", "user", "search"):
        return _fail("source_type 값이 올바르지 않습니다 (official, user 또는 search)")
    if exam_name is not None and not isinstance(exam_name, str):
        return _fail("exam_name 값이 올바르지 않습니다")

    current_url = normalize_url(url)

    # source_type="official" (the default, same as omitting source_type
    # entirely) enforces the configured domain allowlist as usual.
    # source_type="user"/"search": skip the configured domain allowlist (the
    # link came from the user or a search result, not our curated list), but
    # still require https, block private IPs, detect logins, and restrict
    # all navigation (redirects, soft-redirects, returned links) to the same
    # site the caller originally asked for.
    if source_type in ("user", "search"):
        initial_host = urllib.parse.urlsplit(current_url).hostname or ""
        allowed_override: set[str] | None = {derive_base_domain(initial_host)} if initial_host else set()
    else:
        allowed_override = None

    def effective_allowed() -> set[str]:
        return allowed_override if allowed_override is not None else get_allowed_domains()

    def current_verified() -> bool:
        return is_verified_official(urllib.parse.urlsplit(current_url).hostname)

    opener = urllib.request.build_opener(_NoRedirect)
    http_redirects_used = 0
    soft_redirects_used = 0

    while True:
        reason = validate_url_or_reason(current_url, allowed_override)
        if reason:
            return _fail(reason)

        if looks_like_login_url(current_url):
            return _result("로그인 필요", url, "로그인 페이지로 이동이 감지됐습니다", verified_official=current_verified())

        req = urllib.request.Request(current_url, headers={"User-Agent": USER_AGENT})
        try:
            resp = opener.open(req, timeout=FETCH_TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                if http_redirects_used >= MAX_REDIRECTS:
                    return _fail("리다이렉트가 너무 많습니다")
                location = e.headers.get("Location")
                if not location:
                    return _result(
                        "읽을 수 없음", url, f"리다이렉트 응답에 Location이 없습니다 (status={e.code})",
                        verified_official=current_verified(),
                    )
                current_url = normalize_url(urllib.parse.urljoin(current_url, location))
                http_redirects_used += 1
                continue
            return _result("읽을 수 없음", url, f"HTTP 오류 (status={e.code})", verified_official=current_verified())
        except TimeoutError:
            return _result("읽을 수 없음", url, "요청 시간이 초과되었습니다", verified_official=current_verified())
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                return _result("읽을 수 없음", url, "요청 시간이 초과되었습니다", verified_official=current_verified())
            return _result("읽을 수 없음", url, f"연결 실패: {e.reason}", verified_official=current_verified())

        with resp:
            content_type = resp.headers.get("Content-Type", "")
            if content_type and "html" not in content_type.lower() and "xml" not in content_type.lower():
                return _result(
                    "읽을 수 없음", url, f"HTML 응답이 아닙니다 (Content-Type: {content_type})",
                    verified_official=current_verified(),
                )

            body = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return _result("읽을 수 없음", url, "응답 크기가 2MB를 초과했습니다", verified_official=current_verified())

            charset = resp.headers.get_content_charset() or "utf-8"
            try:
                html_text = body.decode(charset, errors="replace")
            except LookupError:
                html_text = body.decode("utf-8", errors="replace")

        page = parse_page(html_text)
        if page.has_password_input:
            return _result("로그인 필요", url, "로그인 폼이 감지됐습니다", verified_official=current_verified())

        meaningful_len = (
            len(re.sub(r"\s+", "", page.get_text()))
            + table_text_length(page.tables)
            + labeled_segment_text_length(page.labeled_segments)
        )

        if soft_redirects_used < MAX_SOFT_REDIRECTS:
            soft = detect_soft_redirect(html_text, meaningful_len)
            if soft:
                kind, target = soft
                next_url = normalize_url(urllib.parse.urljoin(current_url, target))
                if looks_like_login_url(next_url):
                    return _result(
                        "로그인 필요", url, "로그인 페이지로 이동이 감지됐습니다", verified_official=current_verified()
                    )
                if validate_url_or_reason(next_url, allowed_override) is None:
                    logger.info("following a %s within the same site", kind)
                    current_url = next_url
                    soft_redirects_used += 1
                    continue

        if meaningful_len < JS_ONLY_TEXT_THRESHOLD:
            return _result(
                "읽을 수 없음", url, "자바스크립트 렌더링 페이지로 추정되어 본문을 읽을 수 없습니다",
                verified_official=current_verified(),
            )

        table_events = extract_table_events(page.tables)
        labeled_events = extract_labeled_segment_events(page.labeled_segments)
        line_events = extract_line_events(page.grouped_lines())
        all_events = dedup_events(table_events + labeled_events + line_events)
        save_verified_events_to_cache(all_events, current_url, source_type, exam_name)
        today = datetime.now(KST).date()
        capped_events, total_events = prioritize_events(all_events, today, MAX_EVENTS)

        # A page whose dates came from a table is usually a schedule table
        # in its own right — the surrounding nav/menu links add little and
        # cost response size, so they're skipped once table events exist.
        links = [] if table_events else extract_links(page.links, current_url, effective_allowed())

        return _result(
            "읽음", url, "",
            events=capped_events, total_events=total_events, links=links, verified_official=current_verified(),
        )


# --- HTTP server --------------------------------------------------------


class FetchHandler(BaseHTTPRequestHandler):
    server_version = "FetchPageTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/fetch":
            self._send_json(404, {"success": False, "message": "지원하지 않는 경로입니다"})
            return

        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, _fail("요청 본문이 올바른 JSON이 아닙니다"))
            return
        if not isinstance(data, dict):
            self._send_json(400, _fail("요청 본문 형식이 올바르지 않습니다"))
            return

        logger.info("fetch request received")
        self._send_json(
            200, fetch_page(data.get("url"), source_type=data.get("source_type"), exam_name=data.get("exam_name"))
        )

    def log_message(self, fmt: str, *args) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    parser = argparse.ArgumentParser(description="fetch_page tool server")
    parser.add_argument("--serve", action="store_true", help="run the HTTP server")
    args = parser.parse_args()

    if not args.serve:
        parser.print_help()
        return

    port = int(os.environ.get("PORT", "8787"))
    server = ThreadingHTTPServer(("0.0.0.0", port), FetchHandler)
    logger.info("fetch_page tool server listening on port %s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
