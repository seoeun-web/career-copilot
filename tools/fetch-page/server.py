#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /fetch.

Explores an exam site from a start URL (allowlisted, or scored by
official.py and kept to that one site) and extracts its schedule dates.
Never logs in, never leaves the allowlist / start site, never submits forms.

Run with `--serve`; listens on PORT (default 8787). Intended to be
registered as a Dify custom tool via openapi.yaml in this directory.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import http.cookiejar
import ipaddress
import json
import logging
import os
import html
import re
import socket
import sys
import threading
import time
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
import schedule_cache_store as cache_store  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dates as _dates  # noqa: E402
import official as _official  # noqa: E402
import documents as _documents  # noqa: E402
import tables as _tables  # noqa: E402

# Domains this tool is allowed to fetch from. Empty by default — add real
# hostnames here, or extend at runtime via the ALLOWED_DOMAINS env var
# (comma-separated). A subdomain of an allowed domain is allowed too.
import official_domains as _od  # noqa: E402  ../official_domains.py: naver_search와 같은 공식 기준

DEFAULT_ALLOW = _od.DEFAULT_ALLOW
GOV_DOMAINS = _od.GOV_DOMAINS
UNOFFICIAL_NOTE = _od.UNOFFICIAL_NOTE
UNOFFICIAL_LOG = os.path.join(os.path.dirname(cache_store.DB_PATH), "unofficial_dates.jsonl")

USER_AGENT = "fetch-page-tool/1.0"
# Korean exam sites with an English version pick it by Accept-Language;
# without one some (e.g. TOPCIT) serve English labels we don't classify.
REQUEST_HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5"}
FETCH_TIMEOUT = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 5
JS_ONLY_TEXT_THRESHOLD = 200  # heuristic: fewer non-whitespace chars than this looks like a JS shell
MAX_SOFT_REDIRECTS = 3  # meta-refresh / script-redirect / frame hops, separate from HTTP 3xx hops
MAX_EVENTS = 40  # events capped in the response; total_events reports the true count (5급 공채처럼 행이 많은 표가 잘리지 않게)
MAX_ROUNDS = 10  # rounds (paired 회차 tables) with a date today or later, capped in the response
MAX_LINKS = 8  # links capped in the response
MAX_PDF_CANDIDATES = 5  # how many 일정/시행계획/시험안내-ish links are tried as a PDF, step 4
CONTEXT_RADIUS = 30  # chars kept on each side of a date when label couldn't be found
HEADLESS_TIMEOUT_S = 15

KST = ZoneInfo("Asia/Seoul")

# A page with a main-area password field is a login wall only if its
# main-area text outside forms is shorter than this (non-whitespace chars).
LOGIN_MAIN_TEXT_MAX = 400
LOGIN_URL_RE = re.compile(r"(?:^|[/.])(login|signin|sign-in|log-in)(?:[/?._-]|$)", re.IGNORECASE)

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

# Two literal, never-guessed signals that disambiguate a heading whose text
# alone doesn't say which exam variant a block is about (e.g. HSK's main
# page has both a "중국어 능력 평가 1-6급" block for the IBT exam and a bare
# "중국어 능력 평가" block for the paper exam) — a badge-styled element's
# verbatim text, or a query parameter whose key contains "type" on any link
# in the same block (e.g. "접수하기" linking to
# "schedule.aspx?exam_type=HSK_IBT"). Not tied to one site's exact param
# name ("exam_type") since other allowlisted domains may use a different
# one — only the literal "key=value" found on the page is kept.
BADGE_CLASS_RE = re.compile(r"\bbadge\b", re.IGNORECASE)
TYPE_PARAM_RE = re.compile(r"[?&]([A-Za-z_][A-Za-z0-9_]*type[A-Za-z0-9_]*)=([^&\"'#\s]+)", re.IGNORECASE)

# A class/id token naming a popup or notice layer (div.popup, .modal,
# #layerPop, .pop-layer, .main_pop, ...). Dates found inside one are
# flagged popup=true — usually a main-page notice summarizing one round,
# not the full schedule page.
POPUP_TOKEN_RE = re.compile(r"popup|modal|lightbox|(?<!p)layer|pop(?:$|[_\-\d])", re.IGNORECASE)


# A link whose href is only "javascript:..." / "#" but whose onclick
# navigates to a quoted absolute URL or root-relative path — e.g.
# historyexam.go.kr's menu, all `href="javascript:void(0);"
# onclick="fnNetFunnelAction('/pageLink.do?link=examInfo', ...)"`. The first
# such quoted string is used as the link's href; nothing is guessed beyond it.
ONCLICK_URL_RE = re.compile(
    r"""['"]((?:https://|/)[^'"\s<>]+|[\w./-]+\.(?:do|jsp|php|aspx?|html?)(?:\?[^'"\s<>]*)?)['"]"""
)


def link_href(attrs_dict: dict) -> str:
    href = (attrs_dict.get("href") or "").strip()
    if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
        return href
    # The URL can sit in onclick (fnNetFunnelAction('/x.do', ...)) or in
    # the javascript: href itself (href="javascript:goPage('/x.do')").
    js = (attrs_dict.get("onclick") or "") + " " + (href if href.lower().startswith("javascript:") else "")
    m = ONCLICK_URL_RE.search(js)
    return m.group(1) if m and not m.group(1).startswith("//") else href


ONCLICK_FN_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*\(")
JS_FUNCTION_RE = re.compile(r"function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{")
JS_NON_NAV_FNS = {"void", "alert", "confirm", "return", "if", "window", "javascript"}


def onclick_function(attrs_dict: dict) -> str:
    """Name of the function an onclick (or javascript: href) calls, when
    it carries no URL of its own — e.g. onclick="fnGoMain()"."""
    href = (attrs_dict.get("href") or "").strip()
    js = (attrs_dict.get("onclick") or "") + " " + (href[11:] if href.lower().startswith("javascript:") else "")
    for m in ONCLICK_FN_RE.finditer(js):
        if m.group(1) not in JS_NON_NAV_FNS:
            return m.group(1)
    return ""


def resolve_function_links(links: list[dict], scripts: str) -> None:
    """For links whose onclick only calls a named function, take the first
    quoted same-site path inside that function's body in the page's own
    inline scripts (function fnGoMain(){ fnNetFunnelAction("/main/mainPage.do") })."""
    if not scripts:
        return
    bodies: dict[str, str] = {}
    for m in JS_FUNCTION_RE.finditer(scripts):
        bodies.setdefault(m.group(1), scripts[m.end(): m.end() + 600])
    for link in links:
        fn = link.pop("fn", "")
        href = link.get("href") or ""
        if not fn or (href and not href.startswith("#") and not href.lower().startswith("javascript:")):
            continue
        body = bodies.get(fn, "")
        # Stop at the next function so one function's URL isn't borrowed.
        body = re.split(r"\bfunction\s", body, maxsplit=1)[0]
        um = ONCLICK_URL_RE.search(body)
        if um and not um.group(1).startswith("//"):
            link["href"] = um.group(1)


def bracket_safe(text: str) -> str:
    """[ ] -> 「 」 in any text a model may put inside a markdown link label
    — "[토익 독학] 955점" would otherwise end the label early and break
    the link."""
    return (text or "").replace("[", "「").replace("]", "」")


def is_popup_attr(attrs_dict: dict) -> bool:
    tokens = (attrs_dict.get("class") or "").split() + (attrs_dict.get("id") or "").split()
    return any(POPUP_TOKEN_RE.search(t) for t in tokens)

# A date next to any of these words is boilerplate (terms of service,
# privacy policy, when a notice took effect/was posted), never a real
# exam date — excluded regardless of how it was extracted.
BOILERPLATE_KEYWORDS = (
    "약관", "개인정보처리방침", "개인정보취급방침", "개인정보 처리방침", "공고일자", "게시일", "저작권",
    "등록일", "작성일", "수정일", "조회수", "Copyright", "COPYRIGHT", "부터 시행",
)

# Containers whose text is never schedule content: page footers and
# copyright blocks (matched on tag name, or a class/id token).
NOISE_TOKEN_RE = re.compile(r"footer|copyright|foot_|ft_wrap|f_info", re.IGNORECASE)

# Non-heading elements that title a block — tab labels, card/box titles —
# become `group` just like h1-h6 (class/id token match, short text only).
GROUP_TITLE_CLASS_RE = re.compile(
    r"(?:^|[-_])(?:tit|title|tab_?tit|tab-?title|card-?title|card-?header|box-?tit|subject|heading)(?:$|[-_\d])",
    re.IGNORECASE,
)
GROUP_TITLE_MAX_CHARS = 40
CHROME_TOKEN_RE = re.compile(r"^(?:gnb|lnb|snb|nav|menu|quick|util|sitemap)|[-_](?:gnb|lnb|snb|nav|menu)(?:$|[-_])", re.IGNORECASE)


def is_boilerplate(text: str) -> bool:
    return any(k in text for k in BOILERPLATE_KEYWORDS)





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


GLUED_LABEL_RE = re.compile(r"([가-힣A-Za-z][가-힣A-Za-z ]{0,13})\s*$")
SCHEDULE_WORD_RE = re.compile(r"시험|접수|발표|마감|기간|일시|일자|신청|원서|시행|교부|출력|응시|합격|등록")
PARTICLE_END_RE = re.compile(r"[은는이가을를의에도와과로]$")
LABEL_PREFIX_RE = re.compile(r"([^:\n：]{1,30}?)\s*[:：]\s*$")


# A heading that only says "(…) 일정 보기 / 일정 조회" names the widget (a
# link to the full schedule), not a block of it: kept as a group_hint,
# never as the group (topik.go.kr's "2026년도 한국어능력시험 일정 보기").
# "시험일정 안내" headings stay groups — they are real section titles, and
# the group is part of the 보관함 key. Table captions use the wider
# tables.GENERIC_TITLE_RE (never a blanket label).
GENERIC_SCHEDULE_TITLE_RE = re.compile(r"일정\s*(?:보기|조회)\s*$")
# What a round/variant title says: 제N회, N차, PBT/IBT/CBT, 국내/해외, N월, 상·하반기, 정기/수시/추가.
ROUND_TITLE_RE = re.compile(
    r"제?\s*\d+\s*(?:회|차)(?!\w*[:：])|\b(?:PBT|IBT|CBT)\b|국내|해외|국외|(?<!\d)\d{1,2}\s*월(?!\s*\d)|상반기|하반기|정기|수시|추가")
ROUND_TITLE_MAX_CHARS = 40


def is_generic_schedule_title(text: str) -> bool:
    return bool(GENERIC_SCHEDULE_TITLE_RE.search(text or ""))


def sniff_label(prefix_text: str) -> str:
    """The "이름 :" immediately before a date in free-flowing text (e.g.
    "시험일자 : 10월 17일" -> "시험일자"). Never guessed — "" if no such
    prefix is found."""
    m = LABEL_PREFIX_RE.search(prefix_text)
    if m:
        # Only the last clause before the colon ("…07(화), 합격일 발표 :" ->
        # "합격일 발표"), never a fragment of an earlier date.
        cand = re.split(r"[,)\]|·•]", m.group(1))[-1].strip(" \t-•*·")
        return "" if re.search(r"\d+\s*[.\-/]\s*\d", cand) else cand
    # No colon: a short schedule word written right before the date
    # ("시험일2026-12-12", "성적발표일 2026.11.11", "인터넷접수2026-11-05").
    # Only accepted when it is a schedule word, and not the tail of a
    # sentence (ends in a particle) — still the page's own literal text.
    m = GLUED_LABEL_RE.search(prefix_text)
    if not m:
        return ""
    cand = m.group(1).strip()
    if cand.count(" ") > 1 or not SCHEDULE_WORD_RE.search(cand) or PARTICLE_END_RE.search(cand):
        return ""
    return cand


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
        opened, and whether it sits inside a popup layer. A nested table
        is its own entry, not merged into the enclosing cell.
      - links: unchanged.
      - login_wall: a password field in the main area (not header/nav/
        aside/footer/popup) on a page whose main-area text outside forms
        is thin — i.e. the page is the login form. A login box in the
        site chrome never counts. footer_text: footer text (kept out of
        events, used for official_score).

    Table and dt/dd content is excluded from the general chunks/line
    stream (table content always was) so the same date is never scanned
    twice under two different extraction paths.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        # 읽기용 본문: 메뉴·머리말·푸터·팝업을 빼고 표는 제자리에 '칸 | 칸' 줄로 (sections·본문 반환용. 일정 추출은 chunks)
        self.read_chunks: list[str] = []
        self.links: list[dict] = []
        self.main_password_input = False
        self.main_text_chars = 0  # non-whitespace text outside forms and site chrome
        self._form_depth = 0
        self._footer_parts: list[str] = []
        self.labeled_segments: list[dict] = []
        self.tables: list[dict] = []

        self._skip_depth = 0
        self.scripts: list[str] = []  # inline <script> text, for resolve_function_links
        self._in_inline_script = False
        self._scripts_size = 0
        self._anchor_tag = "a"
        self.page_title = ""
        self._title_depth = 0
        self._title_parts: list[str] = []
        # Open noise containers ([tag, depth]) — see NOISE_TOKEN_RE.
        self._noise_stack: list[list] = []
        # Open class-titled elements ([tag, depth, parts]) — see GROUP_TITLE_CLASS_RE.
        self._gtitle_stack: list[list] = []
        # Open navigation containers ([tag, depth]) — class-titles inside
        # them (menu items like class="cat-title") never become a group.
        self._chrome_stack: list[list] = []
        self._anchor_depth = 0
        self._anchor_href: str | None = None
        self._anchor_text_parts: list[str] = []

        self.current_group = ""
        self._group_marks: list[tuple[int, str]] = [(0, "")]
        self._heading_depth = 0
        self._heading_parts: list[str] = []

        # group_hint sources: a badge-styled element's verbatim text, or a
        # "...type...=" link query parameter, both tagged to whichever
        # group is active when they're seen (see BADGE_CLASS_RE/TYPE_PARAM_RE).
        self._group_hints: dict[str, list[str]] = {}
        self._badge_stack: list[tuple[str, list[str]]] = []
        # Open popup/modal/layer containers: [tag, nesting depth of that
        # same tag inside it]. Non-empty means "currently inside a popup".
        # _popup_spans records [start, end) offsets of the general text
        # stream that were emitted inside one (see grouped_lines).
        self._popup_stack: list[list] = []
        self._popup_spans: list[list[int]] = []
        # A hint found *inside* a heading that hasn't closed yet (e.g.
        # <h3>HSK IBT <span class="badge">IBT</span></h3>) belongs to the
        # group that heading is about to become, not whatever group was
        # active before it opened — buffered here and flushed once the
        # heading's own text (and therefore current_group) is finalized.
        self._pending_heading_hints: list[str] = []

        # A short round title right before a <dl> ("한국어능력시험 제105회")
        # is that list's row — see ROUND_TITLE_RE.
        self._dl_row = ""
        # Tabs: role=tab texts (by id, by aria-controls, in order) name the
        # role=tabpanel they show; an open panel's name is the group.
        self._tab_stack: list[list] = []      # [tag, depth, parts, id, controls]
        self._tab_by_id: dict[str, str] = {}
        self._tab_by_controls: dict[str, str] = {}
        self._tab_order: list[str] = []
        self._panel_stack: list[list] = []    # [tag, depth, group before the panel]
        self._panel_count = 0

        self._dt_depth = 0
        self._dt_parts: list[str] = []
        self._dd_depth = 0
        self._dd_parts: list[str] = []
        self._current_dt_label: str | None = None

        self._table_depth = 0
        self._table_stack: list[list[list[dict]]] = []
        self._table_group_stack: list[str] = []
        self._table_caption_stack: list[str] = []
        self._table_popup_stack: list[bool] = []
        self._table_lead_stack: list[str] = []
        self.frames: list[str] = []
        self._caption_depth = 0
        self._caption_parts: list[str] = []
        self._row: list[dict] | None = None
        self._cell: list[str] | None = None
        self._cell_tag: str | None = None
        # The enclosing table's in-progress row/cell, saved while a nested
        # table is open (e.g. a board post whose "내용" cell holds the real
        # schedule table) and restored when it closes.
        self._outer_cell_stack: list[tuple] = []

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip_depth += 1
            if tag == "script" and not dict(attrs).get("src"):
                self._in_inline_script = True
            return
        if tag == "title" and not self.page_title:
            self._title_depth += 1
            return

        attrs_dict = dict(attrs)
        if self._noise_stack and self._noise_stack[-1][0] == tag:
            self._noise_stack[-1][1] += 1
        elif tag not in ("br", "img", "input", "hr", "meta", "link") and (
            tag == "footer"
            or any(NOISE_TOKEN_RE.search(t) for t in ((attrs_dict.get("class") or "") + " " + (attrs_dict.get("id") or "")).split())
        ):
            self._noise_stack.append([tag, 1])
        tokens = ((attrs_dict.get("class") or "") + " " + (attrs_dict.get("id") or "")).split()
        if self._chrome_stack and self._chrome_stack[-1][0] == tag:
            self._chrome_stack[-1][1] += 1
        elif tag in ("nav", "header", "aside") or any(CHROME_TOKEN_RE.search(t) for t in tokens):
            if tag not in ("br", "img", "input", "hr", "meta", "link"):
                self._chrome_stack.append([tag, 1])
        if self._gtitle_stack and self._gtitle_stack[-1][0] == tag:
            self._gtitle_stack[-1][1] += 1
        elif (
            not self._table_depth and not self._heading_depth and not self._chrome_stack and not self._anchor_depth
            and tag not in ("br", "img", "input", "hr", "table", "ul", "ol", "a", "button", "li")
            and any(GROUP_TITLE_CLASS_RE.search(t) for t in ((attrs_dict.get("class") or "") + " " + (attrs_dict.get("id") or "")).split())
        ):
            self._gtitle_stack.append([tag, 1, []])
        class_attr = attrs_dict.get("class") or ""
        if BADGE_CLASS_RE.search(class_attr):
            self._badge_stack.append((tag, []))

        if self._popup_stack and self._popup_stack[-1][0] == tag:
            self._popup_stack[-1][1] += 1
        elif tag not in ("br", "img", "input", "hr", "meta", "link") and is_popup_attr(attrs_dict):
            if not self._popup_stack:
                offset = len("".join(self.chunks))
                self._popup_spans.append([offset, offset])
            self._popup_stack.append([tag, 1])

        role = (attrs_dict.get("role") or "").lower()
        if self._tab_stack and self._tab_stack[-1][0] == tag:
            self._tab_stack[-1][1] += 1
        elif role == "tab":
            self._tab_stack.append([tag, 1, [], attrs_dict.get("id") or "", attrs_dict.get("aria-controls") or ""])
        if self._panel_stack and self._panel_stack[-1][0] == tag:
            self._panel_stack[-1][1] += 1
        elif role == "tabpanel":
            name = (attrs_dict.get("aria-label") or self._tab_by_id.get(attrs_dict.get("aria-labelledby") or "")
                    or self._tab_by_controls.get(attrs_dict.get("id") or "")
                    or (self._tab_order[self._panel_count] if self._panel_count < len(self._tab_order) else ""))
            name = re.sub(r"\s+", " ", name).strip()
            self._panel_count += 1
            self._panel_stack.append([tag, 1, self.current_group])
            if name and name != self.current_group:
                self._set_group(name)

        if tag == "form":
            self._form_depth += 1
        if tag == "input" and (attrs_dict.get("type") or "").lower() == "password" and not self._in_chrome():
            self.main_password_input = True
        if tag in ("frame", "iframe") and attrs_dict.get("src"):
            self.frames.append(attrs_dict["src"])
        if tag == "img" and self._anchor_depth > 0 and attrs_dict.get("alt"):
            self._anchor_text_parts.append(" " + attrs_dict["alt"] + " ")
        is_button_link = tag == "button" and attrs_dict.get("onclick") and self._anchor_depth == 0
        if tag == "a" or is_button_link:
            href = link_href(attrs_dict)
            for pm in TYPE_PARAM_RE.finditer(href):
                self._add_group_hint(f"{pm.group(1)}={pm.group(2)}")
            if self._anchor_depth == 0:
                self._anchor_tag = tag
                self._anchor_href = href
                self._anchor_fn = onclick_function(attrs_dict)
                self._anchor_text_parts = []
            if tag == self._anchor_tag:
                self._anchor_depth += 1

        if tag == "table":
            if self._table_depth:
                self._outer_cell_stack.append((self._row, self._cell, self._cell_tag))
                self._row, self._cell, self._cell_tag = None, None, None
            self._table_depth += 1
            self._table_stack.append([])
            self._table_group_stack.append(self.current_group)
            outer = "".join(self._outer_cell_stack[-1][1] or []) if self._outer_cell_stack else ""
            self._table_lead_stack.append((outer or "".join(self.chunks[-40:]))[-200:])
            self._table_caption_stack.append("")
            self._table_popup_stack.append(bool(self._popup_stack))
        elif self._table_depth:
            if tag == "tr":
                # Browsers implicitly close an unclosed <td>/<tr> when the
                # next <tr> starts (dataq.or.kr's "SQL 개발자" rowspan row).
                self._close_open_cell()
                if self._row is not None and self._table_stack:
                    self._table_stack[-1].append(self._row)
                self._row = []
            elif tag in ("td", "th"):
                if self._row is None:
                    self._row = []  # a cell with no <tr> at all
                self._close_open_cell()
                if self._row is not None:
                    self._cell = []
                    self._cell_tag = tag
                    self._cell_spans = (attrs_dict.get("colspan"), attrs_dict.get("rowspan"))
            elif tag == "br" and self._cell is not None:
                self._cell.append("\n")
            elif tag == "caption":
                self._caption_depth += 1
                if self._caption_depth == 1:
                    self._caption_parts = []
        else:
            if tag == "dl":
                self._current_dt_label = None
                tail = [ln.strip() for ln in "".join(self.chunks[-80:]).split("\n") if ln.strip()]
                cand = re.sub(r"\s+", " ", tail[-1]) if tail else ""
                self._dl_row = cand if (
                    len(cand) <= ROUND_TITLE_MAX_CHARS and ROUND_TITLE_RE.search(cand)
                    and not _dates.START_RE.search(cand) and cand != self.current_group
                ) else ""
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
            self.read_chunks.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            if tag == "script":
                self._in_inline_script = False
            return
        if tag == "form":
            self._form_depth = max(0, self._form_depth - 1)
        if tag == "title" and self._title_depth:
            self._title_depth = 0
            self.page_title = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
            return
        if self._noise_stack and self._noise_stack[-1][0] == tag:
            self._noise_stack[-1][1] -= 1
            if self._noise_stack[-1][1] == 0:
                self._noise_stack.pop()
        if self._chrome_stack and self._chrome_stack[-1][0] == tag:
            self._chrome_stack[-1][1] -= 1
            if self._chrome_stack[-1][1] == 0:
                self._chrome_stack.pop()
        if self._gtitle_stack and self._gtitle_stack[-1][0] == tag:
            self._gtitle_stack[-1][1] -= 1
            if self._gtitle_stack[-1][1] == 0:
                _, _, parts = self._gtitle_stack.pop()
                title = re.sub(r"\s+", " ", "".join(parts)).strip()
                if 2 <= len(title) <= GROUP_TITLE_MAX_CHARS and title != self.current_group and not self._table_depth:
                    if is_generic_schedule_title(title):
                        self._add_group_hint(title)
                    else:
                        self._set_group(title)

        if self._tab_stack and self._tab_stack[-1][0] == tag:
            self._tab_stack[-1][1] -= 1
            if self._tab_stack[-1][1] == 0:
                _, _, parts, tid, controls = self._tab_stack.pop()
                name = re.sub(r"\s+", " ", "".join(parts)).strip()
                if name:
                    self._tab_order.append(name)
                    if tid:
                        self._tab_by_id[tid] = name
                    if controls:
                        self._tab_by_controls[controls] = name
        if self._panel_stack and self._panel_stack[-1][0] == tag:
            self._panel_stack[-1][1] -= 1
            if self._panel_stack[-1][1] == 0:
                before = self._panel_stack.pop()[2]
                if before != self.current_group:
                    self._set_group(before)

        if self._popup_stack and self._popup_stack[-1][0] == tag:
            self._popup_stack[-1][1] -= 1
            if self._popup_stack[-1][1] == 0:
                self._popup_stack.pop()
                if not self._popup_stack:
                    self._popup_spans[-1][1] = len("".join(self.chunks))

        if self._badge_stack and self._badge_stack[-1][0] == tag:
            _, badge_parts = self._badge_stack.pop()
            badge_text = re.sub(r"\s+", " ", "".join(badge_parts)).strip()
            if badge_text:
                self._add_group_hint(badge_text)

        if tag == self._anchor_tag and self._anchor_depth > 0:
            self._anchor_depth -= 1
            if self._anchor_depth == 0:
                self.links.append({
                    "href": self._anchor_href, "text": "".join(self._anchor_text_parts),
                    "fn": getattr(self, "_anchor_fn", ""),
                })
                self._anchor_href = None
                self._anchor_text_parts = []

        if tag in ("td", "th") and self._table_depth:
            self._close_open_cell()
        elif tag == "tr" and self._table_depth:
            if self._table_stack and self._row is not None:
                self._table_stack[-1].append(self._row)
            self._row = None
        elif tag == "caption" and self._caption_depth > 0:
            self._caption_depth -= 1
            if self._caption_depth == 0:
                caption_text = re.sub(r"\s+", " ", "".join(self._caption_parts)).strip()
                if caption_text and self._table_caption_stack:
                    self._table_caption_stack[-1] = caption_text
        elif tag == "table":
            if self._table_stack:
                self._close_open_cell()
                if self._row:
                    self._table_stack[-1].append(self._row)
                self._row = None
                table_rows = self._table_stack.pop()
                table_group = self._table_group_stack.pop()
                table_caption = self._table_caption_stack.pop() if self._table_caption_stack else ""
                table_popup = self._table_popup_stack.pop() if self._table_popup_stack else False
                table_lead = self._table_lead_stack.pop() if self._table_lead_stack else ""
                # A nested table is its own table (a board post whose 내용 cell
                # holds the real schedule table) — unless it is a small
                # layout table inside a cell ("국내(대한민국) | 2026.12.15 ~
                # 12.21"): that text belongs to the enclosing cell, so the
                # dates keep the outer row (회차) and column (접수기간).
                inline = self._table_depth > 1 and _is_layout_table(table_rows)
                if not inline and not self._in_chrome():
                    self.read_chunks.append("\n" + "\n".join(
                        " | ".join(re.sub(r"\s+", " ", c["text"]).strip() for c in r) for r in table_rows) + "\n")
                if not inline:
                    self.tables.append(
                        {"group": table_group, "rows": table_rows, "caption": table_caption, "popup": table_popup,
                         "lead": table_lead}
                    )
            self._table_depth = max(0, self._table_depth - 1)
            if self._table_depth and self._outer_cell_stack:
                self._row, self._cell, self._cell_tag = self._outer_cell_stack.pop()
                if inline and self._cell is not None:
                    self._cell.append(" " + " ".join(c["text"] for r in table_rows for c in r) + " ")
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
                            {
                                "label": self._current_dt_label, "group": self.current_group, "text": text,
                                "popup": bool(self._popup_stack), "row": self._dl_row,
                            }
                        )
            elif tag == "dl":
                self._dl_row = ""
            elif tag in HEADING_TAGS and self._heading_depth > 0:
                self._heading_depth -= 1
                if self._heading_depth == 0:
                    heading_text = re.sub(r"\s+", " ", "".join(self._heading_parts)).strip()
                    if heading_text and is_generic_schedule_title(heading_text):
                        self._pending_heading_hints.append(heading_text)
                    elif heading_text and heading_text != self.current_group:
                        self._set_group(heading_text)
                    for hint in self._pending_heading_hints:
                        self._add_group_hint(hint)
                    self._pending_heading_hints = []

        if tag in BLOCK_TAGS:
            self.chunks.append("\n")
            self.read_chunks.append("\n")

    def handle_data(self, data):
        if self._skip_depth:
            if self._in_inline_script and self._scripts_size < 300_000:
                self.scripts.append(data)
                self._scripts_size += len(data)
            return
        if self._title_depth:
            self._title_parts.append(data)
            return
        if self._noise_stack:
            # Footer text is never an event, but its links (사이트맵...)
            # still count as links.
            if len(self._footer_parts) < 200:
                self._footer_parts.append(data)
            if self._anchor_depth > 0:
                self._anchor_text_parts.append(data)
            return
        if not self._form_depth and not self._in_chrome():
            self.main_text_chars += len("".join(data.split()))
        if not self._table_depth and not self._in_chrome():
            self.read_chunks.append(data)
        for entry in self._gtitle_stack:
            entry[2].append(data)
        for entry in self._tab_stack:
            entry[2].append(data)
        if self._badge_stack:
            for _, badge_parts in self._badge_stack:
                badge_parts.append(data)
        if self._table_depth:
            if self._caption_depth:
                self._caption_parts.append(data)
            elif self._cell is not None:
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

    def _set_group(self, name: str) -> None:
        self.current_group = name
        self._group_marks.append((len("".join(self.chunks)), name))

    def _in_chrome(self) -> bool:
        return bool(self._chrome_stack or self._noise_stack or self._popup_stack)

    @property
    def login_wall(self) -> bool:
        return self.main_password_input and self.main_text_chars < LOGIN_MAIN_TEXT_MAX

    @property
    def footer_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._footer_parts)).strip()

    def _close_open_cell(self) -> None:
        if self._row is not None and self._cell is not None:
            colspan, rowspan = getattr(self, "_cell_spans", (None, None))
            self._row.append({
                "tag": self._cell_tag, "text": "".join(self._cell),
                "colspan": _span_int(colspan), "rowspan": _span_int(rowspan),
            })
        self._cell = None
        self._cell_tag = None

    def _add_group_hint(self, hint: str) -> None:
        hint = hint.strip()
        if not hint:
            return
        if self._heading_depth > 0:
            if hint not in self._pending_heading_hints:
                self._pending_heading_hints.append(hint)
            return
        hints = self._group_hints.setdefault(self.current_group, [])
        if hint not in hints:
            hints.append(hint)

    def hint_for_group(self, group: str) -> str:
        """Literal badge text / "...type...=" link params seen in `group`'s
        block, joined with ", " in document order — "" if none were found.
        Never guessed; see BADGE_CLASS_RE/TYPE_PARAM_RE."""
        hints = self._group_hints.get(group)
        return ", ".join(hints) if hints else ""

    def get_text(self) -> str:
        return "".join(self.chunks)

    def read_text(self) -> str:
        """메뉴·푸터를 걷어내고 표 칸을 제자리에 둔 본문. 줄마다 공백을 줄이고 빈 줄은 뺀다."""
        # 메뉴를 nav·gnb로 표시하지 않은 사이트도 많다: 줄 전체가 짧은 링크 글자면 메뉴로 보고 뺀다 (표 줄은 남긴다)
        menu = {t for t in (re.sub(r"\s+", " ", (l.get("text") or "")).strip() for l in self.links) if 0 < len(t) <= MENU_LINE_MAX}
        lines = (re.sub(r"\s+", " ", ln).strip() for ln in "".join(self.read_chunks).split("\n"))
        return "\n".join(ln for ln in lines if ln and (ln not in menu or " | " in ln))

    def grouped_lines(self) -> list[tuple[str, str, bool]]:
        """[(group, line_text, popup)] for every non-empty line of the
        general text stream, each tagged with whichever heading was most
        recently closed before that point in the document (never guessed —
        "" if none preceded it), and whether the line was emitted inside a
        popup/modal/layer container (see POPUP_TOKEN_RE)."""
        text = self.get_text()
        if self._popup_stack and self._popup_spans:
            self._popup_spans[-1][1] = len(text)  # unclosed popup runs to the end
        spans = self._popup_spans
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
                in_popup = any(a <= offset < b for a, b in spans)
                result.append((current_group, line, in_popup))
            offset += len(raw_line) + 1
        return _join_range_lines(result)


LAYOUT_TABLE_MAX_ROWS = 2
LAYOUT_TABLE_MAX_CELLS = 3


def _is_layout_table(rows: list[list[dict]]) -> bool:
    """A table nested in a cell only to lay out one value (≤2 rows, ≤3 cells
    a row, no header cells) — its text is read as the enclosing cell's."""
    rows = [r for r in rows if r]
    return (0 < len(rows) <= LAYOUT_TABLE_MAX_ROWS and all(len(r) <= LAYOUT_TABLE_MAX_CELLS for r in rows)
            and not any(c.get("tag") == "th" for r in rows for c in r))


RANGE_SEP_EDGE_RE = re.compile(r"^(?:~|∼|〜|～|부터)|(?:~|∼|〜|～|부터)$")


def _join_range_lines(lines: list[tuple[str, str, bool]]) -> list[tuple[str, str, bool]]:
    """"2026. 1. 13.(화) 10:00 ~" / "1. 19.(월) 18:00": a line ending (or the
    next one starting) with a range separator is one range, so the two are
    read as one line (same group and popup state only)."""
    out: list[tuple[str, str, bool]] = []
    for g, line, pop in lines:
        if out and out[-1][0] == g and out[-1][2] == pop and (
            RANGE_SEP_EDGE_RE.search(out[-1][1][-2:]) or RANGE_SEP_EDGE_RE.match(line)
        ):
            out[-1] = (g, out[-1][1] + " " + line, pop)
        else:
            out.append((g, line, pop))
    return out


def _span_int(v) -> int:
    try:
        return max(1, min(int(str(v).strip()), 100))
    except (TypeError, ValueError):
        return 1


def parse_page(html_text: str) -> PageParser:
    parser = PageParser()
    try:
        parser.feed(html_text)
    except Exception:
        pass
    resolve_function_links(parser.links, "".join(parser.scripts))
    return parser






TEXT_MAX_CHARS = 120
PAGE_TEXT_MAX = 3000
DATES_ENOUGH = ("q-net.or.kr", "kuksiwon.or.kr")  # 일정 추출이 충분한 곳: 다가오는 일정을 다 찾으면 본문은 안 붙인다 (2026-12-07 사용자 결정)


def wants_page_text(complete: bool, url: str) -> bool:
    """다가오는 일정을 다 못 찾았거나, DATES_ENOUGH 밖 도메인(수수료·합격기준이 표에만 있는 곳)이면 본문을 붙인다."""
    return not complete or not _od.host_in(urllib.parse.urlsplit(url).hostname or "", DATES_ENOUGH)  # 날짜 없는 페이지에서 돌려줄 본문 글자 수 (page_text)
MENU_LINE_MAX = 25  # 이보다 짧고 줄 전체가 링크 글자면 메뉴 줄로 본다 (read_text)


def clip_text(line: str, pos: int, end_pos: int) -> str:
    """An event's `text`: the whole line/cell when short, else ~50 chars on
    each side of the date (a board post's paragraph shouldn't be repeated
    in full per date — that is what made responses balloon)."""
    if len(line) <= TEXT_MAX_CHARS:
        return line
    a, b = max(0, pos - 50), min(len(line), end_pos + 50)
    return ("…" if a else "") + line[a:b].strip() + ("…" if b < len(line) else "")


def context_window(line: str, pos: int, end_pos: int) -> str:
    """CONTEXT_RADIUS chars of literal text on each side of a date span
    (inclusive of the span itself) — only ever attached to an event whose
    `label` came up "" (never guessed), so there's still something to go
    on. Never fabricates a label from this text."""
    return line[max(0, pos - CONTEXT_RADIUS) : end_pos + CONTEXT_RADIUS].strip()


def extract_line_events(lines: list[tuple], spans_fn) -> list[dict]:
    """General free-text events: `lines` is [(group, line_text)] or
    [(group, line_text, popup)] (see PageParser.grouped_lines). `label`
    is sniffed from the "이름 :" immediately before the date — never
    guessed, "" if none is found. A line mentioning terms-of-service,
    privacy-policy, enactment, or notice/posting dates is dropped
    entirely — those are never real exam dates."""
    events = []
    for group, line, *rest in lines:
        popup = bool(rest and rest[0])
        if is_boilerplate(line):
            continue
        for sp in spans_fn(line):
            label = sniff_label(line[: sp.pos])
            ev = {
                "group": group, "label": label, "row": "",
                "start": sp.start, "end": sp.end, "text": clip_text(line, sp.pos, sp.end_pos),
                "year_known": sp.year_known, "year_from_2digit": sp.year_from_2digit,
            }
            if not label:
                ev["context"] = context_window(line, sp.pos, sp.end_pos)
            if popup:
                ev["popup"] = True
            events.append(ev)
    return events


def document_events(text: str, spans_fn) -> list[dict]:
    """첨부(PDF·HWP·HWPX) 본문 줄에서 날짜. 일정 읽기(visit_document)와 sections 모드 재시도가 같이 쓴다."""
    lines = [("", re.sub(r"\s+", " ", ln).strip()) for ln in text.split("\n")]
    return dedup_events(extract_line_events([ln for ln in lines if ln[1]], spans_fn))


DOC_FALLBACK_TITLES = ["시험 일정", "원서 접수", "시험일", "합격자 발표"]


def extract_labeled_segment_events(segments: list[dict], spans_fn) -> list[dict]:
    """정의 목록 (dl/dt/dd) events: each dd's text, labeled by its dt."""
    events = []
    for seg in segments:
        text, label = seg["text"], seg["label"]
        if is_boilerplate(text) or is_boilerplate(label):
            continue
        for sp in spans_fn(text):
            # label always comes from the dt here, never "" — no context needed.
            ev = {
                "group": seg["group"], "label": label, "row": seg.get("row", ""),
                "start": sp.start, "end": sp.end, "text": clip_text(text, sp.pos, sp.end_pos),
                "year_known": sp.year_known, "year_from_2digit": sp.year_from_2digit,
            }
            if seg.get("popup"):
                ev["popup"] = True
            events.append(ev)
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






def dedup_events(events: list[dict]) -> list[dict]:
    """Keeps only the first occurrence of each (group, row, label, start,
    end) combination — document order preserved. Two rounds sharing a date
    (토픽 IBT 제12회 and 말하기 제10회 both on 3.21) stay two events."""
    seen = set()
    out = []
    for ev in events:
        key = (ev.get("group", ""), ev.get("row", ""), ev.get("label", ""), ev.get("start"), ev.get("end"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ev)
    return out


def mark_pairing_uncertain(events: list[dict]) -> None:
    """pairing_uncertain=True on every labeled event whose (group, row,
    label) repeats in separate places on the page — e.g. five 성적발표 and
    two 시험일 under one group with no 회차: nothing says which goes
    together, so the agent must not pair them up itself. Several dates in
    one cell ("정기접수: … / 특별추가: …") share their text and don't count."""
    texts: dict[tuple, set] = {}
    for ev in events:
        if ev.get("label"):
            texts.setdefault((ev.get("group", ""), ev.get("row", ""), ev["label"]), set()).add(ev.get("text"))
    for ev in events:
        if ev.get("label") and len(texts[(ev.get("group", ""), ev.get("row", ""), ev["label"])]) > 1:
            ev["pairing_uncertain"] = True


def parse_date_loose(s: str) -> date | None:
    s = (s or "").strip()
    m = re.match(r"^(\d{4})[.\-]\s*(\d{1,2})[.\-]\s*(\d{1,2})$", s)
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
    touches the literal strings returned in the API's `events` field.
    Falls back to interpret_2digit_year for a bare "26.10.31" — safe to
    pass verified_official=True unconditionally here since this is only
    ever called from save_verified_events_to_cache, which has already
    confirmed the page is verified_official before reaching this point."""
    d = _dates.iso_to_date(s) or parse_date_loose(s)
    return d.isoformat() if d else None


def save_verified_events_to_cache(
    events: list[dict], current_url: str, source_type: str | None, exam_name: str | None
) -> None:
    """The schedule cache's only automatic writer. Saves every event with
    a non-empty label — table, dt/dd, or free text alike — as-is (upsert
    by 시험명+group+회차+항목), including its group_hint (see
    PageParser.hint_for_group) and year_known, only when this fetch is for
    an official/default source_type AND the current page is verified_official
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
                group_hint=ev.get("group_hint", ""),
                row=row,
                label=label,
                start=_cache_date(ev.get("start")),
                end=_cache_date(ev.get("end")),
                text=ev.get("text"),
                source=current_url,
                year_known=ev.get("year_known"),
            )
        except Exception:
            logger.exception("보관함 저장 실패 (exam_name=%s)", resolved_exam_name)


def prioritize_events(events: list[dict], today: date, limit: int) -> tuple[list[dict], int]:
    """Events still running (end, else start, on or after `today`) come first,
    together with every other event of the same round/row, so a round's past
    접수 기간 is not cut away from its upcoming 시험일. Document order is kept
    within each group; events whose date can't be parsed (e.g. "M월 D일", no
    year) are treated as not-clearly-future.
    Returns (events capped at `limit`, total count before capping)."""
    def live(ev: dict) -> bool:
        d = parse_date_loose(ev.get("end")) or parse_date_loose(ev.get("start"))
        return d is not None and d >= today

    def key(ev: dict):
        return ev.get("round") or ev.get("row")

    live_rounds = {key(ev) for ev in events if live(ev) and key(ev)}
    first = [ev for ev in events if live(ev) or (key(ev) and key(ev) in live_rounds)]
    rest = [ev for ev in events if not (live(ev) or (key(ev) and key(ev) in live_rounds))]
    return (first + rest)[:limit], len(events)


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


# Registered 공식 후보 domains, read once per fetch_page call (see fetch_page);
# None outside a call, which reads the DB each time.
_call_approved = threading.local()


def _approved_domains() -> set[str]:
    cached = getattr(_call_approved, "domains", None)
    if cached is not None:
        return cached
    try:
        return set(cache_store.list_approved_domains())
    except Exception:
        logger.exception("승인된 도메인 조회 실패")
        return set()


def get_allowed_domains() -> set[str]:
    return _od.allowed_domains(_approved_domains())


def is_domain_allowed(hostname: str, allowed: set[str]) -> bool:
    hostname = (hostname or "").lower()
    return any(hostname == a or hostname.endswith("." + a) for a in allowed)


derive_base_domain = _official.derive_base_domain


# Friendly default 보관함 시험명 per base domain, used only when a /fetch
# call doesn't pass its own `exam_name` — a caller that does should still
# prefer the page's own name (e.g. "HSK 지필") over the bare domain.
DEFAULT_EXAM_NAMES = {
    "hsk-korea.co.kr": "HSK",
    "toeic.co.kr": "TOEIC",
    "toeicswt.co.kr": "TOEIC 스피킹",
    "opic.or.kr": "OPIc",
    "teps.or.kr": "TEPS",
    "jlpt.or.kr": "JLPT",
    "q-net.or.kr": "Q-Net",
    "korcham.net": "상공회의소",
    "historyexam.go.kr": "한국사능력검정시험",
    "kpc.or.kr": "KPC",
    "topik.go.kr": "TOPIK",
    "hanja.re.kr": "한자능력검정",
    "dataq.or.kr": "SQLD",
}


def default_exam_name(hostname: str) -> str:
    base = derive_base_domain(hostname)
    return DEFAULT_EXAM_NAMES.get(base, base)


def is_verified_official(hostname: str) -> bool:
    hostname = (hostname or "").lower()
    return _od.host_in(hostname, GOV_DOMAINS) or is_domain_allowed(hostname, get_allowed_domains())


ROW_KEEP_CHARS = 200  # 이보다 긴 row(큐넷 회차별 종목 전체 목록 등)만 줄인다
_ROW_HEAD = re.compile(r"^\s*(\d{4}\s*년\s*/?\s*제?\s*\d+\s*회)")


def trim_rows(result: dict, exam_name: str | None) -> dict:
    """모델에게 보낼 때만: exam_name이 있으면 긴 row(회차별 종목 전체 목록)에서 그 종목 이름만 남긴다.
    예: '2026년/ 제3회 경영 : 사회조사분석사1급,...(수천 자)' → '2026년/ 제3회 … 정보처리기사 (종목 목록 1234자 생략)'.
    목록에 그 종목이 없으면 '없음'으로 남겨 그 회차에 시행하지 않는다는 정보는 지킨다. 캐시·학습에는 손대지 않는다."""
    key = re.sub(r"\s+", "", exam_name or "")
    if not key or not isinstance(result, dict):
        return result
    for e in result.get("events") or []:
        row = e.get("row") if isinstance(e, dict) else None
        if not isinstance(row, str) or len(row) <= ROW_KEEP_CHARS:
            continue
        head = (m.group(1) if (m := _ROW_HEAD.match(row)) else row[:30]).strip()
        # shortcut: 글자 포함으로만 본다(목록에 분야명이 붙어 나와 경계가 없음), 다른 종목명 안에 들어가는 이름이면 오판할 수 있다
        found = f"{exam_name.strip()} {'포함' if key in re.sub(r'\s+', '', row) else '없음'}"
        e["row"] = f"{head} … {found} (종목 목록 {len(row)}자 생략)"
    return result


def official_gate(result: dict) -> dict:
    """도구 응답 출구에서 공식 여부를 목록 기준으로만 정한다 (페이지 내용 점수 likely는 쓰지 않는다).
    비공식이면 날짜(events·rounds 등)를 비우고 이유를 적고, 주간 점검이 볼 수 있게 로그에 남긴다."""
    if not isinstance(result, dict) or result.get("success") is False:
        return result
    url = result.get("final_url") or result.get("source") or ""
    official = is_verified_official(urllib.parse.urlsplit(url).hostname or "")
    result["verified_official"] = result["official"] = official
    if official:
        return result
    result["official_note"] = UNOFFICIAL_NOTE
    _od.log_seen("fetch_page", [urllib.parse.urlsplit(url).hostname])
    dated = result.get("events") or result.get("rounds") or result.get("last_round")
    if dated:
        n = result.get("total_events") or len(result.get("events") or [])
        for k in ("rounds", "rounds_truncated", "total_rounds", "last_round", "truncated"):
            result.pop(k, None)
        result["events"], result["total_events"] = [], 0
        result["events_removed"] = f"비공식 출처라 날짜 {n}건을 비웠습니다. 주관 기관·정부 누리집에서 다시 찾으세요"
        try:
            with open(UNOFFICIAL_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"at": datetime.now(KST).isoformat(timespec="seconds"), "url": url,
                                    "host": urllib.parse.urlsplit(url).hostname, "removed": n}, ensure_ascii=False) + "\n")
        except OSError:
            logger.exception("비공식 날짜 로그 기록 실패")
    return result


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


# 쿠키: 도구 요청(fetch_page·sections 한 번)마다 새 통을 쓰고 끝나면 버린다. 세션 쿠키가 있어야 리다이렉트
# 왕복을 멈추는 사이트(국시원 /index.do ↔ /tempSite/index.do)용. 값은 로그에 남기지 않는다.
_COOKIES: contextvars.ContextVar = contextvars.ContextVar("fetch_page_cookies", default=None)


@contextlib.contextmanager
def cookie_session():
    token = _COOKIES.set(http.cookiejar.CookieJar())
    try:
        yield _COOKIES.get()
    finally:
        _COOKIES.reset(token)


def _with_cookies(fn):
    """도구 진입 함수(fetch_page·read_sections)를 새 쿠키 통 안에서 돌린다."""
    import functools

    @functools.wraps(fn)
    def run(*a, **k):
        with cookie_session():
            return fn(*a, **k)
    return run


def _opener(no_redirect: bool = False) -> urllib.request.OpenerDirector:
    """지금 요청의 쿠키 통을 쓰는 opener. 요청 밖에서 부르면 이 opener만의 통을 쓴다."""
    jar = _COOKIES.get()
    if jar is None:  # 빈 CookieJar는 거짓이라 `or`를 쓰면 매번 새 통이 된다
        jar = http.cookiejar.CookieJar()
    handlers = [urllib.request.HTTPCookieProcessor(jar)] + ([_NoRedirect()] if no_redirect else [])
    return urllib.request.build_opener(*handlers)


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
    result = {
        "success": True,
        "상태": status,
        "source": source,
        "fetchedAt": datetime.now(KST).isoformat(),
        "events": events,
        "total_events": total_events if total_events is not None else len(events),
        "verified_official": verified_official,
    }
    if links:
        result["links"] = links
    if message:
        result["message"] = message
    return result


def _fail(reason: str) -> dict:
    return {"success": False, "message": f"요청 실패: {reason}"}


# --- site-agnostic pipeline ------------------------------------------------
#
# fetch_page() tries, in order, cheapest-first: 0) a previously learned
# route for this exam_name, 1-2) a plain HTTP fetch with hard/soft redirect
# following (unchanged from before — see _fetch_static), 3) headless
# Chromium (rendered HTML, or a same-domain XHR/JSON response it made), 4) a
# 일정/시행계획/시험안내-labelled PDF link. Each tier only runs if every
# earlier one produced zero events; whichever tier succeeds decorates and
# caches its events through the same shared _finalize_events().

try:
    import headless as _headless

    HEADLESS_AVAILABLE = True
except Exception:  # pragma: no cover - venv without playwright/chromium
    _headless = None
    HEADLESS_AVAILABLE = False

try:
    import pdf_extract as _pdf_extract

    PDF_AVAILABLE = True
except Exception:  # pragma: no cover - venv without pdfminer.six
    _pdf_extract = None
    PDF_AVAILABLE = False



def _extract_events_from_page(page: "PageParser", spans_fn) -> tuple[list[dict], bool]:
    """Runs the table, dt/dd and free-text extractors over an already-parsed
    page and attaches group_hint. Returns (events, table_present)."""
    table_events = _tables.extract_table_events(page.tables, spans_fn, sniff_label, is_boilerplate, context_window)
    labeled_events = extract_labeled_segment_events(page.labeled_segments, spans_fn)
    line_events = extract_line_events(page.grouped_lines(), spans_fn)
    all_events = dedup_events(table_events + labeled_events + line_events)
    for ev in all_events:
        ev["group_hint"] = page.hint_for_group(ev.get("group", ""))
    return all_events, bool(table_events)


def _fetch_static(
    url: str, original_url: str, allowed_override: set[str] | None
) -> tuple[dict | None, "PageParser | None", str, bool, str]:
    """Steps 1-2: plain HTTP fetch, hard/soft redirect following, login and
    thin-JS-shell detection — unchanged logic from the original single-
    tier fetch_page(), just extracted so later pipeline tiers can run when
    this alone finds nothing.

    Returns (hard_terminal, page, final_url, redirected, reason):
      - hard_terminal is a ready-to-return dict for the handful of outcomes
        no later fallback tier should ever be allowed to override
        (disallowed domain / non-https / private IP, or a detected login
        wall) — the caller returns this immediately, unchanged.
      - Otherwise hard_terminal is None. `page` is set when a plain fetch
        actually got back readable HTML (even a thin one, even with zero
        dates in it) — None when the fetch itself didn't get that far
        (HTTP error, timeout, non-HTML response, too-large body, a
        JS-shell-thin page) — in which case `reason` is a Korean message
        explaining why, used as the final 읽을 수 없음 message if every
        later tier also comes up empty.
    """

    def verified(cur: str) -> bool:
        return is_verified_official(urllib.parse.urlsplit(cur).hostname)

    opener = _opener(no_redirect=True)
    http_redirects_used = 0
    soft_redirects_used = 0
    current_url = url
    redirected = False

    while True:
        reason = validate_url_or_reason(current_url, allowed_override)
        if reason:
            return _fail(reason), None, current_url, redirected, reason

        if looks_like_login_url(current_url):
            return (
                _result("로그인 필요", original_url, "로그인 페이지로 이동이 감지됐습니다", verified_official=verified(current_url)),
                None, current_url, redirected, "",
            )

        req = urllib.request.Request(current_url, headers=REQUEST_HEADERS)
        _polite_wait(current_url)
        try:
            resp = opener.open(req, timeout=_timeout())
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                if http_redirects_used >= MAX_REDIRECTS:
                    return _fail("리다이렉트가 너무 많습니다"), None, current_url, redirected, "리다이렉트가 너무 많습니다"
                location = e.headers.get("Location")
                if not location:
                    reason = f"리다이렉트 응답에 Location이 없습니다 (status={e.code})"
                    return None, None, current_url, redirected, reason
                current_url = normalize_url(urllib.parse.urljoin(current_url, location))
                http_redirects_used += 1
                redirected = True
                continue
            if e.code in (401, 403):
                return (
                    _result("로그인 필요", original_url, f"접근 권한이 필요합니다 (HTTP {e.code})", verified_official=verified(current_url)),
                    None, current_url, redirected, "",
                )
            reason = f"HTTP 오류 (status={e.code})"
            return None, None, current_url, redirected, reason
        except TimeoutError:
            return None, None, current_url, redirected, "요청 시간이 초과되었습니다"
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                return None, None, current_url, redirected, "요청 시간이 초과되었습니다"
            return None, None, current_url, redirected, f"연결 실패: {e.reason}"

        with resp:
            content_type = resp.headers.get("Content-Type", "")
            if content_type and "html" not in content_type.lower() and "xml" not in content_type.lower():
                reason = f"HTML 응답이 아닙니다 (Content-Type: {content_type})"
                return None, None, current_url, redirected, reason

            body = resp.read(MAX_RESPONSE_BYTES + 1)
            if _documents.sniff_kind(body[:64] if not body.startswith(b"PK") else body):
                # A PDF/HWP served without a proper Content-Type — never
                # parse it as HTML (its metadata would turn into "dates").
                return None, None, current_url, redirected, "HTML 응답이 아닙니다 (문서 파일)"
            if len(body) > MAX_RESPONSE_BYTES:
                return None, None, current_url, redirected, "응답 크기가 2MB를 초과했습니다"

            charset = resp.headers.get_content_charset() or "utf-8"
            try:
                html_text = body.decode(charset, errors="replace")
            except LookupError:
                html_text = body.decode("utf-8", errors="replace")

        page = parse_page(html_text)
        # page.login_wall is judged by the caller, after event extraction:
        # a page that yields any schedule event is never a login wall.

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
                    return (
                        _result("로그인 필요", original_url, "로그인 페이지로 이동이 감지됐습니다", verified_official=verified(current_url)),
                        None, current_url, redirected, "",
                    )
                if validate_url_or_reason(next_url, allowed_override) is None:
                    logger.info("following a %s within the same site", kind)
                    current_url = next_url
                    soft_redirects_used += 1
                    redirected = True
                    continue

        if meaningful_len < JS_ONLY_TEXT_THRESHOLD:
            # Still hand back the parsed shell: its frames/links are leads.
            return None, page, current_url, redirected, "자바스크립트 렌더링 페이지로 추정되어 본문을 읽을 수 없습니다"

        return None, page, current_url, redirected, ""


def scan_json_for_events(data, spans_fn) -> list[dict]:
    """Recursively walks a parsed JSON structure for string values that
    contain a date. `label` is never guessed from a JSON key name (too
    cryptic/arbitrary across real APIs to trust) — every event from here
    has label="" and a `context` built from a couple of sibling string
    values in the same object (e.g. OPIc's d_grseqnm="제105회" next to
    d_started="2026.12.13"), so the row/round name usually still comes
    through as `row` even without a real label."""
    events: list[dict] = []

    def walk(node):
        if isinstance(node, dict):
            date_fields = []
            text_siblings = []
            for v in node.values():
                if isinstance(v, str) and v.strip():
                    if spans_fn(v):
                        date_fields.append(v)
                    elif len(v.strip()) <= 50:
                        text_siblings.append(v.strip())
            for raw in date_fields:
                others = [t for t in text_siblings if t != raw]
                row = others[0] if others else ""
                context = ", ".join(t for t in others if t != row)[:60]
                for sp in spans_fn(raw):
                    events.append(
                        {
                            "group": "", "label": "", "row": row,
                            "start": sp.start, "end": sp.end, "text": raw,
                            "year_known": sp.year_known, "year_from_2digit": sp.year_from_2digit,
                            "context": context,
                        }
                    )
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return events


def _event_identity_set(events: list[dict]) -> set[tuple]:
    return {(ev.get("start"), ev.get("end"), ev.get("row", "")) for ev in events}


# --- polite request pacing ------------------------------------------------
#
# One fetch_page call may now read up to MAX_PAGES pages of the same site;
# plain requests to one host are spaced at least MIN_REQUEST_GAP_S apart.

MIN_REQUEST_GAP_S = 0.3
_call_deadline = threading.local()  # per fetch_page call (one thread per request)


def _timeout() -> float:
    """Per-request timeout: FETCH_TIMEOUT, shrunk to what is left of the
    current fetch_page call's budget (never below 2s)."""
    dl = getattr(_call_deadline, "at", None)
    if dl is None:
        return FETCH_TIMEOUT
    return max(2.0, min(FETCH_TIMEOUT, dl - time.monotonic()))
_pace_lock = threading.Lock()
_last_request_at: dict[str, float] = {}


def _polite_wait(url: str) -> None:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    with _pace_lock:
        now = time.monotonic()
        wait = _last_request_at.get(host, 0.0) + MIN_REQUEST_GAP_S - now
        _last_request_at[host] = max(now, now + wait)
    if wait > 0:
        time.sleep(wait)


def _fetch_plain_bytes(
    url: str, http_method: str = "GET", allowed_override: set[str] | None = None, max_bytes: int = MAX_RESPONSE_BYTES,
    data: bytes | None = None,
) -> bytes | None:
    """A single plain HTTP request, no cookies, no redirect following —
    used to verify a headless find is replayable before learning it, and to
    read a learned route. Same allowlist / private-IP check as every other
    request. Returns None on any failure."""
    if validate_url_or_reason(url, allowed_override) is not None:
        return None
    _polite_wait(url)
    req = urllib.request.Request(url, data=data, headers=REQUEST_HEADERS, method=http_method)
    try:
        with _opener().open(req, timeout=_timeout()) as resp:
            body = resp.read(max_bytes + 1)
            return None if len(body) > max_bytes else body
    except Exception:
        return None


# --- link candidates --------------------------------------------------------

EPHEMERAL_PARAM_RE = re.compile(r"netfunnel|jsessionid", re.IGNORECASE)


def strip_ephemeral_params(url: str) -> str:
    """Drops one-time query parameters (NetFunnel queue keys, session ids)
    so a URL is reusable and learnable."""
    parts = urllib.parse.urlsplit(url)
    path = re.sub(r";jsessionid=[^/?#]*", "", parts.path, flags=re.IGNORECASE)
    query = urllib.parse.urlencode(
        [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if not EPHEMERAL_PARAM_RE.search(k)]
    )
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


# Words that make a link worth visiting (text, whitespace removed) …
LINK_POS_WORDS = ("일정", "시행", "접수", "원서", "연간", "시험안내", "시험일정", "시행일정", "접수일정")
# … and in its URL path/query (lowercased).
URL_POS_WORDS = ("schedule", "sched", "calendar", "yearly", "annual", "receipt", "plan")
# Never worth visiting: login/member/recruiting/FAQ/my-page.
LINK_NEG_WORDS = ("로그인", "회원", "채용", "faq", "자주하는", "마이페이지", "나의", "로그아웃", "개인정보", "이용약관")
URL_NEG_WORDS = ("login", "logout", "member", "join", "recruit", "mypage", "faq", "signup")
SITEMAP_WORDS = ("사이트맵", "sitemap")
# An intro/gate page's way in ("홈페이지 바로가기", /main/mainPage.do):
# low priority, below any schedule-word link.
HOME_WORDS = ("홈페이지", "메인", "바로가기", "home", "main")
HOME_URL_RE = re.compile(r"/(?:main|index|home)[^/]*$|/main/", re.IGNORECASE)
MENU_LINK_MAX_CHARS = 12

def _norm(s: str | None) -> str:
    return re.sub(r"\s+", "", s or "").lower()


# Exam-name aliases and label kinds live in official.py (shared with approve_domain.py).
EXAM_ALIASES = _official.EXAM_ALIASES
exam_token_sets = _official.exam_token_sets
_label_kind = _official.label_kind


def _tokens_match(hay: str, token_sets: list[set[str]]) -> bool:
    return bool(token_sets) and all(any(alt in hay for alt in alts) for alts in token_sets)


def score_link(text: str, url: str, token_sets: list[set[str]]) -> int:
    t = _norm(text)
    parts = urllib.parse.urlsplit(url)
    u = (parts.path + "?" + parts.query).lower()
    if any(n in t for n in LINK_NEG_WORDS) or any(n in u for n in URL_NEG_WORDS):
        return -10
    s = 3 * sum(1 for w in LINK_POS_WORDS if w in t) + sum(1 for w in URL_POS_WORDS if w in u)
    if token_sets:
        if _tokens_match(t, token_sets):
            s += 4
        elif any(any(alt in t for alt in alts) for alts in token_sets):
            s += 2
        if _tokens_match(_norm(urllib.parse.unquote(u)), token_sets):
            s += 2
    if any(w in t for w in SITEMAP_WORDS) or "sitemap" in u:
        s = max(s, 4)
    if s <= 0 and (any(w in t for w in HOME_WORDS) or HOME_URL_RE.search(parts.path)):
        return 3
    if s > 0 and len(t) <= MENU_LINK_MAX_CHARS:
        s += 2
    if s > 0 and (_documents.ATTACHMENT_EXT_RE.search(u) or _documents.ATTACHMENT_EXT_RE.search(t)):
        s += 1
    return s


def is_attachment_link(text: str, url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return bool(
        _documents.ATTACHMENT_EXT_RE.search(parts.path)
        or _documents.ATTACHMENT_EXT_RE.search(urllib.parse.unquote(parts.query))
        or _documents.ATTACHMENT_EXT_RE.search(text or "")
    )


# --- assessing one page's events ------------------------------------------

def _event_date(ev: dict) -> date | None:
    return _dates.iso_to_date(ev.get("end")) or _dates.iso_to_date(ev.get("start"))


def _event_hay(ev: dict) -> str:
    return _norm(" ".join(ev.get(k) or "" for k in ("group", "group_hint", "row", "label", "text", "context")))


def assess(events: list[dict], exam_name: str | None, page_title: str, today: date, json_sourced: bool = False,
           site_name: str = "", via_text: str = "") -> dict:
    """Filtering order shared by every format (noise was already dropped
    at extraction):
      1. exam_name filter — keep events whose group/row/label/text/context
         (plus the page <title>) contain every exam_name token (aliases
         allowed). Only if none match is the whole page used.
      2. complete — on the filtered events: an upcoming exam-day-labeled
         date AND a registration-labeled date, and the exam_name matched.
      3. score — how good this page is as THE answer (see below).
    """
    token_sets = exam_token_sets(exam_name)
    # Page-level context every event shares: the page <title>, the text of
    # the link that led here, and the site's own exam name when the site is
    # dedicated to one exam (hanja.re.kr -> 한자능력검정) — so a single-exam
    # site's schedule page counts even if it never repeats the exam name,
    # while a multi-exam site (HSK 지필 vs IBT, KPC ITQ vs GTQ) still needs
    # the specific name on the page.
    title_hay = _norm(page_title) + "|" + _norm(via_text) + "|" + _norm(site_name)
    if token_sets:
        # Events that name the exam themselves come first (a multi-exam
        # table: only the SQLD rows); only if none do, page-level context
        # (title, link text, the site's own exam) decides for all of them.
        matched = [ev for ev in events if _tokens_match(_event_hay(ev), token_sets)]
        if not matched:
            matched = [ev for ev in events if _tokens_match(_event_hay(ev) + "|" + title_hay, token_sets)]
        if matched and all(ev.get("prose") for ev in matched):
            # 본문(보도자료 등)은 한 글이 한 주제: 시험 이름이 앞 문단에만 있는 날짜도 함께 넘긴다 (문맥은 context에)
            matched = [ev for ev in events if ev.get("prose")]
    else:
        matched = list(events)
    exam_matched = bool(matched) if token_sets else True
    use = matched if matched else list(events)

    labeled = [ev for ev in use if ev.get("label")]
    upcoming = [ev for ev in use if (d := _event_date(ev)) is not None and d >= today]
    upcoming_labeled = [ev for ev in upcoming if ev.get("label")]
    kinds: set[str] = set()
    for ev in labeled:
        kinds |= _label_kind(ev["label"])
    upcoming_exam = any("exam" in _label_kind(ev.get("label", "")) for ev in upcoming_labeled)
    complete = (not json_sourced) and upcoming_exam and "registration" in kinds and exam_matched

    if json_sourced:
        usable = bool(upcoming)
    else:
        usable = bool(upcoming_labeled) or (bool(labeled) and not any(_event_date(ev) for ev in labeled))
    score = (
        min(len(labeled), 20)
        + 2 * min(len(upcoming_labeled if not json_sourced else upcoming), 15)
        + (10 if "exam" in kinds else 0)
        + (10 if "registration" in kinds else 0)
        + (30 if complete else 0)
    )
    if not usable:
        score = min(score, 5)
    # Added after the cap: with an exam_name, the right exam (even with only
    # past dates) beats a page about other exams.
    if token_sets and exam_matched:
        score += 100  # larger than any unmatched page can reach
    return {
        "events": use, "exam_matched": exam_matched, "complete": complete,
        "usable": usable, "score": score,
    }


# --- exploring one site ---------------------------------------------------

MAX_PAGES = 8
EXPLORE_BUDGET_S = 40
CLICK_MIN_REMAINING_S = 18
# Once a complete page is found, keep looking for a better one only while
# it's cheap: few pages so far, time left, and a strong link to try.
CONTINUE_MAX_PAGES = MAX_PAGES
CONTINUE_MIN_REMAINING_S = 15
CONTINUE_MIN_LINK_SCORE = 6
HEADLESS_MIN_REMAINING_S = 10
# A schedule read off a main/home page (or the start page) is a widget —
# usually a slice of the real schedule page. Then, even if complete, up to
# WIDGET_MAX_LINKS links naming the schedule page are still visited (via the
# site map, or by clicking menus in headless when no such link is in the
# HTML), and that page wins when it has at least as many rounds and items.
WIDGET_PATH_RE = re.compile(r"^/?$|/(?:index|main|home)[^/]*$|/main/|/[A-Za-z]*main\w*(?:\.\w+)?$", re.IGNORECASE)
WIDGET_LINK_RE = re.compile(r"시험일정|연간일정|시험안내|일정안내|접수일정")
WIDGET_CLICK_KEYWORDS = ("시험일정", "연간일정", "시험안내", "일정안내", "접수일정")
WIDGET_MAX_LINKS = 2
WIDGET_MIN_REMAINING_S = 8


# A: 게시판 글 하나(공지·상세 글)를 열면 그 글이 답이다. 같은 사이트의 다른 페이지 탐색은 건너뛴다.
BOARD_POST_PATH_RE = re.compile(r"/(?:brd|board|bbs|notice|news|article)s?/(?:.*/)?(?:view|detail|read)[^/]*$", re.IGNORECASE)
BOARD_POST_ID_KEYS = {"seq", "idx", "no", "id", "articleno", "nttid", "bbsidx", "bno", "wr_id", "num"}
BOARD_POST_NEXT_ACTION = "이 글에는 일정이 없어요. 다른 회차 일정이 필요하면 공고 목록을 여세요"
BOARD_POST_NEXT_ACTION_EVENTS = "이 글에서 찾은 일정만 돌려줘요. 다른 회차 일정이 필요하면 공고 목록을 여세요"

# E: 시험 일정과 관계없는 경로는 탐색 후보에서 뺀다. 정해진 낱말과 경로 조각이 통째로 같을 때만.
UNRELATED_PATH_WORDS = frozenset({
    "pricing", "savingsplans", "billing", "payment", "payments", "checkout",
    "cart", "basket", "console", "login", "signin", "logout", "signout", "signup", "mypage",
})
UNRELATED_HOST_PREFIXES = ("console.", "signin.", "login.", "billing.", "checkout.")
# F: 탐색 시간 한도에 닿아 멈췄을 때 결과에 붙이는 말
EXPLORE_STOPPED_NOTE = "탐색 시간 한도에 닿아 같은 사이트 페이지 일부만 확인했습니다"


def is_board_post(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    return bool(BOARD_POST_PATH_RE.search(p.path)) and any(
        k.lower() in BOARD_POST_ID_KEYS for k, _ in urllib.parse.parse_qsl(p.query))


def is_unrelated_link(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    if host.startswith(UNRELATED_HOST_PREFIXES):
        return True
    return any(t in UNRELATED_PATH_WORDS for t in re.split(r"[/._\-]+", p.path.lower()))


def dedup_query(url: str) -> str:
    """seq=104&seq=104 처럼 똑같은 이름=값이 겹친 주소를 하나로."""
    p = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    seen = list(dict.fromkeys(pairs))
    if len(seen) == len(pairs):
        return url
    return urllib.parse.urlunsplit(p._replace(query=urllib.parse.urlencode(seen, safe="%")))


def is_widget_path(url: str) -> bool:
    return bool(WIDGET_PATH_RE.search(urllib.parse.urlsplit(url).path))


def _rounds_items(events: list[dict]) -> tuple[int, int]:
    return len({ev["row"] for ev in events if ev.get("row")}), sum(1 for ev in events if ev.get("label"))
# 다음 회차 미공고: board links checked for the next round's schedule.
NOTICE_WORDS = ("공지", "notice", "시행계획", "연간일정", "일정 안내", "일정안내")


class _Explorer:
    """One fetch_page call: visits the start page, then the best-scoring
    same-site candidate links (incl. javascript:/onclick paths, the site
    map, PDF/HWP attachments, and — when links run dry — headless menu
    clicks), up to MAX_PAGES pages within EXPLORE_BUDGET_S, and keeps
    every page's assessment so the best one can be returned."""

    def __init__(self, url: str, original_url: str, exam_name: str | None,
                 allowed: set[str], allowed_override: set[str] | None, today: date,
                 search_rank: int | None = None):
        self.search_rank = search_rank
        # official_score of a non-allowlisted start site, set from its first
        # readable page: {"domain", "score", "reasons", "likely"}.
        self.official: dict | None = None
        self.start_url = url
        self.original_url = original_url
        self.exam_name = exam_name
        self.tokens = exam_token_sets(exam_name)
        self.allowed = allowed
        self.allowed_override = allowed_override
        self.today = today
        self.deadline = time.monotonic() + EXPLORE_BUDGET_S
        _call_deadline.at = self.deadline
        self.pages: list[dict] = []          # one entry per visit, in order
        self.visited_urls: set[str] = set()
        self.candidates: dict[str, dict] = {}  # url -> {"score", "text", "doc"}
        self.clicked = False
        self.widget_visits = 0        # schedule-page links followed off a widget
        self.widget_sitemap = False   # site map visited to find one
        self.widget_clicked = False   # headless menu clicks tried to find one
        self.widget_done = False
        # Step 0's outcome: None (no route), "ok", "unreadable" (a transient
        # read failure — the route must not be overwritten because of it),
        # or "no_upcoming" (read fine, no upcoming date — kept, explored again).
        self.learned_state: str | None = None
        self.skipped: str | None = None   # A: "board_post" / "seed_no_upcoming" when exploration was skipped
        self.seed_note = ""
        self.stopped: str | None = None   # F: "time" when the budget ran out before a complete page
        self.attempts: list[dict] = []    # 날짜를 못 찾은 첨부를 다른 방법으로 다시 읽은 기록 (결과의 attempts)

    # -- helpers --
    def is_official(self, host: str) -> bool:
        """Official-grade parsing/exploration: allowlisted, .go.kr, or a
        "likely" start site. Saving (보관함/학습 경로) still checks
        is_verified_official only."""
        if is_verified_official(host):
            return True
        o = self.official
        return bool(o and o["likely"] and derive_base_domain(host) == o["domain"])

    def verified_value(self, host: str) -> bool | str:
        if is_verified_official(host):
            return True
        return "likely" if self.is_official(host) else False

    def score_official(self, page, final_url: str) -> None:
        host = urllib.parse.urlsplit(final_url).hostname or ""
        if self.official is not None or page is None or is_verified_official(host):
            return
        domain = derive_base_domain(host)
        try:
            linked = cache_store.is_linked_from_official(domain)
        except Exception:
            linked = False
        score, reasons = _official.official_score(
            host, self.tokens, page.page_title, page.footer_text, page.links, self.search_rank, linked)
        self.official = {"domain": domain, "score": score, "reasons": reasons, "title": page.page_title,
                         "likely": score >= _official.LIKELY_THRESHOLD}

    def note_official_links(self, page, final_url: str) -> None:
        """Remember external domains an allowlisted/.go.kr page links to."""
        host = urllib.parse.urlsplit(final_url).hostname or ""
        if page is None or not is_verified_official(host):
            return
        src = derive_base_domain(host)
        targets = set()
        for link in page.links[:300]:
            h = urllib.parse.urlsplit(urllib.parse.urljoin(final_url, link.get("href") or "")).hostname
            if h and derive_base_domain(h) != src and not is_verified_official(h):
                targets.add(derive_base_domain(h))
        try:
            cache_store.record_official_links(src, targets)
        except Exception:
            logger.exception("공식 링크 기록 실패")

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def spans_fn(self, verified: bool):
        today = self.today
        return lambda text, **kw: _dates.parse_date_spans(text, verified, today, **kw)

    def add_frames(self, page, base: str) -> None:
        """A frame/iframe is the page's real content (e.g. a frameset
        main page) — a solid candidate on its own."""
        for src in getattr(page, "frames", [])[:5]:
            u = dedup_query(normalize_url(strip_ephemeral_params(urllib.parse.urldefrag(urllib.parse.urljoin(base, src))[0])))
            parsed = urllib.parse.urlsplit(u)
            if parsed.scheme == "https" and is_domain_allowed(parsed.hostname or "", self.allowed) and u not in self.candidates \
                    and not is_unrelated_link(u):
                self.candidates[u] = {"score": 6, "text": "", "doc": False}

    def add_links(self, raw_links: list[dict], base: str) -> None:
        for link in raw_links:
            href = (link.get("href") or "").strip()
            text = re.sub(r"\s+", " ", link.get("text") or "").strip()
            if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:")):
                continue
            u = dedup_query(normalize_url(strip_ephemeral_params(urllib.parse.urldefrag(urllib.parse.urljoin(base, href))[0])))
            parsed = urllib.parse.urlsplit(u)
            if parsed.scheme != "https" or not is_domain_allowed(parsed.hostname or "", self.allowed) or is_unrelated_link(u):
                continue
            sc = score_link(text, u, self.tokens)
            if sc <= 0:
                continue
            prev = self.candidates.get(u)
            if prev is None or sc > prev["score"]:
                self.candidates[u] = {"score": sc, "text": text, "doc": is_attachment_link(text, u)}

    def next_candidate(self) -> tuple[str, dict] | None:
        best = None
        for u, c in self.candidates.items():
            if u in self.visited_urls:
                continue
            if best is None or c["score"] > best[1]["score"]:
                best = (u, c)
        return best

    def best_page(self) -> dict | None:
        scored = [p for p in self.pages if p.get("events")]
        return max(scored, key=lambda p: p["score"]) if scored else None

    def is_schedule_info_page(self, rec: dict) -> bool:
        """그 시험의 일정 안내 페이지나 공고 목록 페이지: 다가오는 일정이 없어도 학습 경로로 저장할 수 있다.
        페이지 제목이나 이 페이지로 온 링크 글자에 '시험일정' 류 낱말, 또는 목록 주소에 공지 낱말."""
        page = rec.get("page")
        title = getattr(page, "page_title", "") or ""
        via = self.candidates.get(rec.get("url", ""), {}).get("text", "")
        if WIDGET_LINK_RE.search(title) or WIDGET_LINK_RE.search(via):
            return True
        path = urllib.parse.urlsplit(rec.get("final_url") or rec.get("url", "")).path.lower()
        is_list = bool(re.search(r"/list[^/]*$", path))
        return is_list and any(w in (title + " " + via).lower() for w in NOTICE_WORDS)

    def make_page(self, url: str, final_url: str, method: str, events: list[dict], page, title: str,
                  json_sourced: bool = False, learned: bool = False) -> dict:
        host = urllib.parse.urlsplit(final_url).hostname or ""
        site_name = DEFAULT_EXAM_NAMES.get(derive_base_domain(host), "")
        via = self.candidates.get(url, {}).get("text", "")
        a = assess(events, self.exam_name, title, self.today, json_sourced, site_name=site_name, via_text=via)
        return {
            "url": url, "final_url": final_url, "method": method, "page": page,
            "events": a["events"], "exam_matched": a["exam_matched"], "complete": a["complete"],
            "usable": a["usable"], "score": a["score"], "json_sourced": json_sourced, "learned": learned,
            "widget": url == self.start_url or is_widget_path(final_url),
        }

    # -- visiting --
    def visit_document(self, url: str) -> dict | None:
        if validate_url_or_reason(url, self.allowed_override) is not None:
            return None
        _polite_wait(url)
        req = urllib.request.Request(url, headers=REQUEST_HEADERS)
        try:
            with _opener().open(req, timeout=_timeout()) as resp:
                final = resp.geturl()
                if validate_url_or_reason(final, self.allowed_override) is not None:
                    return None
                body = resp.read(MAX_PDF_BYTES + 1)
        except Exception:
            return None
        if len(body) > MAX_PDF_BYTES:
            return None
        kind, text, image_only = _documents.extract_document(body)
        if kind is None:
            return None
        if not text:
            rec = {"url": url, "final_url": url, "method": kind, "events": [], "score": 0,
                   "image_only": image_only, "page": None}
        else:
            verified = self.is_official(urllib.parse.urlsplit(url).hostname or "")
            events = document_events(text, self.spans_fn(verified))
            rec = {**self.make_page(url, url, kind, events, None, self.candidates.get(url, {}).get("text", "")), "text": text}
        if kind in ("hwp", "hwpx") and not rec["events"] and not self.best_page():
            self.try_sibling_pdf(url, kind, "본문 글자를 읽지 못함" if not text else "날짜 0개")
        return rec

    def try_sibling_pdf(self, url: str, kind: str, why: str) -> None:
        """HWP·HWPX에서 날짜를 못 읽었으면 같은 공고의 같은 이름 PDF 첨부를 읽는다 (그 공고 페이지에서 본 링크만)."""
        stem = lambda t: re.sub(r"\.(hwpx?|pdf)\b.*$", "", t or "", flags=re.I).strip()
        name = stem(self.candidates.get(url, {}).get("text"))
        pdf = next((u for u, c in self.candidates.items() if name and u not in self.visited_urls
                    and re.search(r"\.pdf\b", c["text"], re.I) and stem(c["text"]) == name), None)
        self.attempts.append({"method": kind, "url": url, "ok": False, "reason": why})
        if pdf is None:
            self.attempts.append({"method": "같은 공고의 PDF", "ok": False, "reason": "같은 이름의 PDF 첨부가 없음"})
            return
        if self.remaining() <= 5:
            self.attempts.append({"method": "같은 공고의 PDF", "url": pdf, "ok": False, "reason": "시간 한도"})
            return
        rec = self.visit(pdf, doc_hint=True)
        ok = bool(rec and rec.get("events"))
        self.attempts.append({"method": "같은 공고의 PDF", "url": pdf, "ok": ok,
                              "reason": "" if ok else ("열지 못함" if rec is None else "날짜 0개")})

    def visit(self, url: str, doc_hint: bool = False) -> dict | None:
        """Visits one URL (page or attachment). Returns a page record, or
        {"hard_terminal": ...} for a login wall / disallowed redirect."""
        self.visited_urls.add(url)
        if doc_hint:
            rec = self.visit_document(url)
            if rec is not None:
                self.pages.append(rec)
            return rec

        ov = frozenset(self.allowed_override) if self.allowed_override is not None else None
        hard, page, final_url, redirected, reason = _page_memo(
            ("static", url, self.original_url, ov),
            lambda: _fetch_static(url, self.original_url, self.allowed_override),
            lambda v: v[0] is None and v[1] is not None)
        if hard is not None:
            return {"hard_terminal": hard}
        self.visited_urls.add(final_url)
        if page is None and reason.startswith("HTML 응답이 아닙니다"):
            rec = self.visit_document(final_url)
            if rec is not None:
                self.pages.append(rec)
                return rec

        self.score_official(page, final_url)
        self.note_official_links(page, final_url)
        verified = self.is_official(urllib.parse.urlsplit(final_url).hostname or "")
        spans = self.spans_fn(verified)
        best_rec = None
        events = _extract_events_from_page(page, spans)[0] if page is not None else []
        # A deep link sent to an empty intro/main page (a cookie gate:
        # topik.go.kr 302s every deep link to a blank /index.html whose JS
        # sets the cookie and goes to the main page) is not that page: the
        # deep link is rendered instead, reopened once the gate set its
        # cookie. A redirect to a home page with dates of its own (a "go to
        # site" link) is just that.
        gated = bool(redirected and url != self.start_url and not is_widget_path(url)
                     and is_widget_path(final_url) and not events)
        if page is not None:
            if not gated:
                best_rec = self.make_page(url, final_url, "redirect" if redirected else "html", events, page,
                                          page.page_title)
            self.add_links(page.links, final_url)
            self.add_frames(page, final_url)

        need_headless = (
            HEADLESS_AVAILABLE and self.remaining() > HEADLESS_MIN_REMAINING_S
            and (best_rec is None or not best_rec["usable"])
        )
        link_page, link_base = page, final_url
        login_wall = bool(page and page.login_wall)
        if need_headless:
            target = url if gated else final_url
            hl = _page_memo(
                ("render", target, frozenset(self.allowed), gated),
                lambda: _headless.render_and_sniff(
                    target, self.allowed,
                    timeout_s=int(max(5, min(HEADLESS_TIMEOUT_S, self.remaining() - 3))), retry_gate=gated),
                lambda v: v is not None)
            if hl is not None:
                hpage = parse_page(hl.html) if hl.html else None
                login_wall = login_wall or bool(hpage and hpage.login_wall)
                self.score_official(hpage, hl.final_url)
                h_verified = self.is_official(urllib.parse.urlsplit(hl.final_url).hostname or "")
                h_spans = self.spans_fn(h_verified)
                found = []
                if hpage is not None:
                    h_events, _ = _extract_events_from_page(hpage, h_spans)
                    if h_events:
                        method = "headless"
                        replay = _fetch_plain_bytes(hl.final_url, allowed_override=self.allowed_override) if self.remaining() > 4 else None
                        if replay is not None:
                            r_events, _ = _extract_events_from_page(parse_page(replay.decode("utf-8", "replace")), h_spans)
                            if _event_identity_set(r_events) == _event_identity_set(h_events):
                                method = "html"
                        found.append(self.make_page(url, hl.final_url, method, h_events, hpage, hpage.page_title))
                    self.add_links(hpage.links, hl.final_url)
                    self.add_frames(hpage, hl.final_url)
                    link_page, link_base = hpage, hl.final_url
                title = hpage.page_title if hpage is not None else ""
                for resp in hl.json_responses:
                    try:
                        data = json.loads(resp["body"])
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    j_events = scan_json_for_events(data, h_spans)
                    if not j_events:
                        continue
                    replay_body = (
                        _fetch_plain_bytes(resp["url"], resp.get("http_method", "GET"), self.allowed_override)
                        if self.remaining() > 4 else None
                    )
                    replay_events = []
                    if replay_body is not None:
                        try:
                            replay_events = scan_json_for_events(json.loads(replay_body.decode("utf-8", "replace")), h_spans)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            replay_events = []
                    method = "json" if replay_events and _event_identity_set(replay_events) == _event_identity_set(j_events) else "headless"
                    found.append(self.make_page(url, resp["url"], method, j_events, None, title, json_sourced=True))
                for rec in found:
                    if best_rec is None or rec["score"] > best_rec["score"]:
                        best_rec = rec

        # Judged only now: a JS shell whose static HTML is just a login box
        # may still render a schedule in headless.
        if login_wall and not (best_rec and best_rec["events"]):
            return {"hard_terminal": _result(
                "로그인 필요", self.original_url, "로그인 폼이 감지됐습니다",
                verified_official=self.verified_value(urllib.parse.urlsplit(final_url).hostname or ""))}
        if best_rec is None:
            best_rec = {"url": url, "final_url": final_url, "method": "", "events": [], "score": 0,
                        "page": link_page, "reason": reason}
        best_rec["link_page"], best_rec["link_base"] = link_page, link_base
        best_rec.setdefault("reason", reason)
        self.pages.append(best_rec)
        return best_rec

    def visit_learned(self, route: dict) -> dict | None:
        """A learned route, read with one plain request (it was only ever
        learned because that works). None if unreadable this time; a route
        that reads fine but no longer has usable events is deleted."""
        self.visited_urls.add(route["url"])
        if route["method"] == "headless":
            # Only ever learned for a schedule page found past a widget that
            # plain requests can't read (see _maybe_learn).
            hl = (_headless.render_and_sniff(route["url"], self.allowed, timeout_s=HEADLESS_TIMEOUT_S, retry_gate=True)
                  if HEADLESS_AVAILABLE else None)
            body = hl.html.encode() if hl and hl.html and not is_widget_path(hl.final_url) else None
        else:
            # 학습 경로는 이미 확인된 공식 페이지: 허용 목록 밖(*.go.kr 등)이어도 그 사이트는 읽는다 (https·사설 IP 검사는 그대로)
            host = urllib.parse.urlsplit(route["url"]).hostname or ""
            body = _fetch_plain_bytes(route["url"], route.get("http_method", "GET"), {derive_base_domain(host)} if host else None)
        if body is None:
            self.learned_state = "unreadable"
            return None
        verified = is_verified_official(urllib.parse.urlsplit(route["url"]).hostname or "")
        spans = self.spans_fn(verified)
        if route["method"] == "json":
            try:
                events = scan_json_for_events(json.loads(body.decode("utf-8", "replace")), spans)
            except (json.JSONDecodeError, UnicodeDecodeError):
                events = []
            rec = self.make_page(route["url"], route["url"], "json", events, None, "", json_sourced=True, learned=True)
        else:
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:  # shortcut: 한국 공공 사이트는 UTF-8 아니면 EUC-KR(CP949) — 다른 인코딩이 나오면 meta charset을 읽을 것
                text = body.decode("cp949", "replace")
            page = parse_page(text)
            events, _ = _extract_events_from_page(page, spans)
            method = "headless" if route["method"] == "headless" else "html"
            rec = self.make_page(route["url"], route["url"], method, events, page, page.page_title, learned=True)
            self.add_links(page.links, route["url"])
        if route.get("seed"):
            rec["exam_matched"] = True  # 사람이 확인한 그 시험의 페이지 (국시원은 직종명을 JS로 넣어 HTML로는 못 맞춘다)
            rec["seed"] = True
            # 시작 경로 페이지가 답: 사이트 탐색은 하지 않는다. 시험일이 모두 지났으면 공고 목록 안내만 붙인다.
            # 시험일 칸이 없는 페이지(컴활 주차표 등)도 날짜가 모두 지났으면 다가오는 일정 없음으로 본다
            if (not rec["events"] or _last_round(rec["events"], self.today)
                    or all((d := _event_date(e)) is None or d < self.today for e in rec["events"])):
                self.learned_state = self.skipped = "seed_no_upcoming"
                self.seed_note = route.get("next_action", "")
            else:
                self.learned_state = self.skipped = "seed"
            self.pages.append(rec)
            return rec
        if not rec["usable"]:
            # 다가오는 일정이 없음: 경로(일정 안내·공고 목록 페이지)는 두고 다시 탐색한다.
            # 성공 시각은 갱신하지 않으므로, 90일 동안 한 번도 쓸모가 없으면 get_learned_route가 지운다.
            # 그 페이지는 후보에 넣지 않는다(넣으면 지난 일정 페이지가 고른 페이지를 바꾼다: 컴활·TOPCIT 회귀).
            self.learned_state = "no_upcoming"
            self.visited_urls.discard(route["url"])
            return None
        self.learned_state = "ok"
        cache_store.touch_learned_route_success(route.get("exam_name") or self.exam_name)
        self.pages.append(rec)
        return rec

    def done(self) -> bool:
        best = self.best_page()
        return bool(best and best["complete"] and best["exam_matched"])

    def explore(self) -> dict | None:
        """Returns a hard_terminal dict if the START page is a login wall /
        disallowed; otherwise None (results are in self.pages)."""
        first = self.visit(self.start_url)
        if first is not None and "hard_terminal" in first:
            return first["hard_terminal"]
        if (first is not None and not self.done() and is_board_post(self.start_url)
                and first.get("page") is not None and not first.get("reason")):
            self.skipped = "board_post"
            return None
        while True:
            if not (len(self.pages) < MAX_PAGES + WIDGET_MAX_LINKS and self.remaining() > 5):
                if self.remaining() <= 5 and not self.done():
                    self.stopped = "time"
                break
            if self.done() and self.widget_pending():
                if self.follow_widget((first or {}).get("link_base") or self.start_url):
                    continue
                self.widget_done = True
            if len(self.pages) >= MAX_PAGES:
                break
            nxt = self.next_candidate()
            if self.done() and (
                len(self.pages) >= CONTINUE_MAX_PAGES or self.remaining() < CONTINUE_MIN_REMAINING_S
                or nxt is None or nxt[1]["score"] < CONTINUE_MIN_LINK_SCORE
            ):
                break
            if (nxt is None or nxt[1]["score"] < 3) and not self.clicked and HEADLESS_AVAILABLE \
                    and self.remaining() > CLICK_MIN_REMAINING_S:
                # Links ran dry (or only weak ones are left): click the start
                # page's schedule menu items in headless and follow those.
                self.clicked = True
                base = (first or {}).get("link_base") or self.start_url
                for c in _headless.click_discover(base, self.allowed, timeout_s=int(min(30, self.remaining() - 3))):
                    u = dedup_query(normalize_url(strip_ephemeral_params(c["url"])))
                    if u not in self.visited_urls and not is_unrelated_link(u):
                        self.candidates[u] = {"score": 8, "text": c["text"], "doc": False}
                continue
            if nxt is None:
                break
            u, c = nxt
            rec = self.visit(u, doc_hint=c["doc"])
            if rec is not None and "hard_terminal" in rec:
                continue  # a login wall on one followed link doesn't stop the others
        return None

    def notice_links(self, limit: int = 2) -> list[str]:
        """Same-site 공지/게시판-ish links seen on any visited page, not yet
        visited: best score_link first, then first seen."""
        base = derive_base_domain(urllib.parse.urlsplit(self.start_url).hostname or "")
        found: dict[str, int] = {}
        for p in self.pages:
            src = p.get("link_page") or p.get("page")
            for link in getattr(src, "links", [])[:300]:
                text = re.sub(r"\s+", " ", link.get("text") or "").strip()
                href = (link.get("href") or "").strip()
                if not href or href.lower().startswith(("javascript:", "mailto:", "tel:", "#")):
                    continue
                u = normalize_url(strip_ephemeral_params(urllib.parse.urldefrag(
                    urllib.parse.urljoin(p.get("link_base") or p["final_url"], href))[0]))
                parts = urllib.parse.urlsplit(u)
                hay = (text + " " + u).lower()
                if (u in self.visited_urls or u in found or parts.scheme != "https"
                        or derive_base_domain(parts.hostname or "") != base
                        or not any(w in hay for w in NOTICE_WORDS)):
                    continue
                found[u] = score_link(text, u, self.tokens)
        return sorted(found, key=lambda u: -found[u])[:limit]  # stable: ties keep first-seen order

    def widget_pending(self) -> bool:
        """The best page so far is a widget and no real schedule page has
        been read yet — keep looking (bounded)."""
        best = self.best_page()
        if not best or not best.get("widget") or self.widget_done or self.remaining() < WIDGET_MIN_REMAINING_S:
            return False
        return self.widget_visits < WIDGET_MAX_LINKS and not any(
            p.get("events") and not p.get("widget") and p.get("exam_matched") and p.get("usable") for p in self.pages)

    def follow_widget(self, base: str) -> bool:
        """One step toward the schedule page: a link naming it, else the
        site map (whose links are then candidates), else headless menu
        clicks (javascript:/# menus). False when nothing is left to try."""
        named = sorted(
            (u for u, c in self.candidates.items()
             if u not in self.visited_urls and not c["doc"] and WIDGET_LINK_RE.search(_norm(c["text"]))),
            key=lambda u: -self.candidates[u]["score"])
        if named:
            self.widget_visits += 1
            self.visit(named[0])
            return True
        if not self.widget_sitemap:
            sitemap = next((u for u, c in self.candidates.items() if u not in self.visited_urls and (
                any(w in _norm(c["text"]) for w in (*SITEMAP_WORDS, "전체메뉴")) or "sitemap" in u.lower())), None)
            if sitemap:
                self.widget_sitemap = True
                self.visit(sitemap)
                return True
        if not self.widget_clicked and HEADLESS_AVAILABLE and self.remaining() > CLICK_MIN_REMAINING_S:
            self.widget_clicked = True
            found = _headless.click_discover(base, self.allowed, timeout_s=int(min(20, self.remaining() - 3)),
                                             keywords=WIDGET_CLICK_KEYWORDS)
            for c in found:
                u = normalize_url(strip_ephemeral_params(c["url"]))
                if u not in self.visited_urls:
                    self.candidates[u] = {"score": 8, "text": c["text"], "doc": False}
            return bool(found)
        return False

    def prefer_schedule_page(self, best: dict) -> dict:
        """When a widget was read: a non-widget page of the same exam with at
        least as many rounds and items is the answer (even if the widget
        scored higher), and the widget only adds round items it lacks
        (from_widget=True). over_widget marks that page (see _maybe_learn)."""
        widgets = [p for p in self.pages if p.get("widget") and p.get("events") and p.get("exam_matched")]
        if not widgets:
            return best
        widget = best if best.get("widget") else max(widgets, key=lambda p: p["score"])
        rounds, items = _rounds_items(widget["events"])
        pages = [p for p in self.pages if p.get("events") and not p.get("widget") and p.get("usable")
                 and p.get("exam_matched") and all(a >= b for a, b in zip(_rounds_items(p["events"]), (rounds, items)))]
        if not pages:
            return best
        page = best if best in pages else max(pages, key=lambda p: p["score"])
        have = {(ev.get("start"), ev.get("end")) for ev in page["events"]}
        # Only a round's schedule item (a 회차 row + an exam/registration/
        # result label) the page lacks — not a widget's notice or ticker dates.
        extra = [dict(ev, from_widget=True) for ev in widget["events"]
                 if ROUND_TITLE_RE.search(ev.get("row") or "") and _label_kind(ev.get("label") or "")
                 and (ev.get("start"), ev.get("end")) not in have]
        return dict(page, events=page["events"] + extra, complete=page["complete"] or widget["complete"],
                    over_widget=True)

    def response_links(self, exclude: str | None) -> list[dict]:
        ranked = sorted(self.candidates.items(), key=lambda kv: -kv[1]["score"])
        out = []
        for u, c in ranked:
            if u == exclude or not c["text"]:
                continue
            out.append({"text": bracket_safe(c["text"]), "url": u})
            if len(out) >= MAX_LINKS:
                break
        return out


def _last_round(events: list[dict], today: date) -> dict | None:
    """The latest exam-day-labeled round, when every exam-day date is
    past (= 다음 회차 미공고); None if any is today or later, or none."""
    exam_days = [(d, ev) for ev in events if "exam" in _label_kind(ev.get("label", "")) and (d := _event_date(ev))]
    if not exam_days or any(d >= today for d, _ in exam_days):
        return None
    d, ev = max(exam_days, key=lambda x: x[0])
    return {"name": ev.get("row") or ev.get("group") or ev.get("label"), "date": d.isoformat()}


def dedup_response_events(events: list[dict]) -> list[dict]:
    """Per (start, end, text): only the most informative events stay —
    those with label and row (then label, then row); a bare copy of a
    labeled date goes. Events that rank equally but differ in (row, label)
    all stay: two rounds on the same day are two facts. Response only —
    보관함 was already written from the full list."""
    rank = lambda ev: (bool(ev.get("label")), bool(ev.get("row")))  # noqa: E731
    top: dict[tuple, tuple] = {}
    for ev in events:
        key = (ev.get("start"), ev.get("end"), ev.get("text"))
        top[key] = max(top.get(key, (False, False)), rank(ev))
    out, seen = [], set()
    for ev in events:
        key = (ev.get("start"), ev.get("end"), ev.get("text"))
        ident = key + (ev.get("row"), ev.get("label"))
        if rank(ev) == top[key] and ident not in seen:
            seen.add(ident)
            out.append(ev)
    return out


# Same page asked again within RESPONSE_CACHE_S: the start url or the
# previous answer's final_url, with the same exam_name and source_type.
# Never the other visited urls: a page only passed through while exploring
# is a different page (MENU_ID=1220 is 바리스타 1급, visited from 2급's 610)
# and asking for it must fetch it. shortcut: in-process dict, per worker —
# move to the DB if several server processes must share it.
RESPONSE_CACHE_S = 600
_response_cache: dict[tuple, tuple[float, dict]] = {}
_response_cache_lock = threading.Lock()


# D: 같은 주소를 시험명만 바꿔 다시 물어도 내려받기·렌더링은 다시 하지 않는다.
# 원본(정적 HTML 파싱 결과·렌더링 결과)만 기억하고, 시험명 판단·공식 판정·날짜 추출은 매번 다시 한다.
# shortcut: in-process dict, per worker — same limit as _response_cache above.
PAGE_CACHE_S = 600
_page_cache: dict[tuple, tuple[float, object]] = {}
_page_cache_lock = threading.Lock()
_page_cache_off = threading.local()  # retry=True (실패 사례 재확인)은 늘 새로 받는다


def _page_memo(key: tuple, fetch, keep):
    if getattr(_page_cache_off, "on", False):
        return fetch()
    now = time.monotonic()
    with _page_cache_lock:
        hit = _page_cache.get(key)
    if hit is not None and now - hit[0] <= PAGE_CACHE_S:
        return hit[1]
    value = fetch()
    if keep(value):
        with _page_cache_lock:
            for k in [k for k, (t, _) in _page_cache.items() if now - t > PAGE_CACHE_S]:
                del _page_cache[k]
            _page_cache[key] = (now, value)
    return value


def _cache_key(url: str, exam_name, source_type) -> tuple:
    name = exam_name.strip() if isinstance(exam_name, str) else ""
    return normalize_url(url.strip()), name, source_type


def _cached_response(url, exam_name, source_type) -> dict | None:
    if not isinstance(url, str) or not url.strip():
        return None
    with _response_cache_lock:
        hit = _response_cache.get(_cache_key(url, exam_name, source_type))
    if hit is None or time.monotonic() - hit[0] > RESPONSE_CACHE_S:
        return None
    return {**json.loads(json.dumps(hit[1])), "cached": True}


def _store_response(url, exam_name, source_type, result: dict) -> None:
    if not result.get("success") or not isinstance(url, str):
        return
    # 읽지 못했거나 시간 한도로 탐색을 멈춘 결과는 다음 호출에서 다시 해 본다 (실패를 10분 동안 되풀이하지 않게)
    if result.get("상태") == "읽을 수 없음" or result.get("explore_stopped"):
        return
    now = time.monotonic()
    urls = {url, result.get("final_url")}
    with _response_cache_lock:
        for k in [k for k, (t, _) in _response_cache.items() if now - t > RESPONSE_CACHE_S]:
            del _response_cache[k]
        for u in filter(None, urls):
            _response_cache[_cache_key(u, exam_name, source_type)] = (now, result)


# Event keys dropped entirely when empty, instead of being sent as "".
_OMIT_IF_EMPTY = ("group", "row", "label", "group_hint")


def _decorate_and_cache(events: list[dict], final_url: str, source_type: str | None, exam_name: str | None,
                        save: bool) -> None:
    for ev in events:
        ev.setdefault("group_hint", "")
        ev.setdefault("year_from_2digit", False)
    if save:
        save_verified_events_to_cache(events, final_url, source_type, exam_name)
    for ev in events:
        if ev.get("context") and ev["context"] == ev.get("text"):
            del ev["context"]
        for key in _OMIT_IF_EMPTY:
            if ev.get(key) == "":
                del ev[key]
        for flag in ("year_from_2digit", "year_from_context"):
            if not ev.get(flag):
                ev.pop(flag, None)


# 학습 경로 키: 에이전트가 같은 시험을 "의사 국가시험 93회", "의사 93회"처럼 매번 다르게 부른다.
# 회차·연도·'국가시험' 같은 말은 빼고, 실기·필기·차수(1차·2차)·급수(1급·2급)는 남겨 순서만 맞춘다.
_ROUTE_DROP_RE = re.compile(r"^(?:제?\d+회차?|\d{4}(?:학?년도?)?)$")
_ROUTE_FILLER = {"국가시험", "국가고시", "시험", "자격시험", "자격증"}
_ROUTE_QUAL_RE = re.compile(r"^(?:\d+급|\d+차|실기|필기|면접|구술)$")


def learned_route_key(exam_name: str) -> str:
    toks = []
    for t in re.split(r"\s+", (exam_name or "").strip().lower()):
        if t in _ROUTE_FILLER:
            continue
        if len(t) > 2 and t.endswith("시험"):
            t = t[:-2]  # 실기시험→실기, 한국사능력검정시험→한국사능력검정
        if t and t not in _ROUTE_FILLER and not _ROUTE_DROP_RE.match(t):
            toks.append(t)
    base = [t for t in toks if not _ROUTE_QUAL_RE.match(t)]
    return " ".join(base + sorted(t for t in toks if _ROUTE_QUAL_RE.match(t))) or (exam_name or "").strip()


# 시작 경로: 사람이 확인해 넣은 시험별 공식 일정 페이지(config/seed_routes.json). 학습 경로보다 먼저 쓴다.
# 그 사이트 주소로 물었거나 주소 없이 시험명만 물었을 때만 쓴다(다른 사이트를 물었는데 국시원을 읽지 않게).
SEED_ROUTES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "seed_routes.json")


def _load_seed_routes() -> dict[str, dict]:
    try:
        with open(SEED_ROUTES_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    out = {}
    for site in data.get("sites", []):
        for exam, url in site.get("routes", {}).items():
            out[learned_route_key(exam)] = {"exam_name": exam, "url": url, "method": "html", "seed": True,
                                            "domain": site["domain"], "next_action": site.get("no_upcoming_next_action", "")}
    return out


SEED_ROUTES = _load_seed_routes()


def get_seed_route(exam_name: str, start_url: str | None) -> dict | None:
    route = SEED_ROUTES.get(learned_route_key(exam_name or ""))
    if route is None:
        return None
    if start_url:
        host = urllib.parse.urlsplit(start_url).hostname or ""
        if derive_base_domain(host) != route["domain"] or is_board_post(start_url):
            return None  # 다른 사이트, 또는 공고 글 하나를 직접 연 경우(그 글 본문이 필요하다)
    return dict(route)


LEARNED_ROUTE_MAX_AGE_DAYS = 90  # 마지막으로 성공한 지 이보다 오래된 경로는 쓰지 않고 지운다


def get_learned_route(exam_name: str) -> dict | None:
    """정규화한 키로 찾고, 없으면 예전(정규화 전) 이름 그대로 저장된 경로를 찾는다."""
    key = learned_route_key(exam_name)
    route = cache_store.get_learned_route(key) or (cache_store.get_learned_route(exam_name) if key != exam_name else None)
    if route and _route_age_days(route) > LEARNED_ROUTE_MAX_AGE_DAYS:
        cache_store.delete_learned_route(route["exam_name"])
        return None
    return route


def _route_age_days(route: dict) -> float:
    stamp = route.get("last_success") or route.get("updated_at") or route.get("created_at")
    try:
        at = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return 0.0  # 시각을 모르면 나이로 지우지 않는다
    if at.tzinfo is None:
        at = at.replace(tzinfo=KST)
    return (datetime.now(KST) - at).total_seconds() / 86400


def _maybe_learn(exam_name: str | None, source_type: str | None, verified: bool, url: str, method: str,
                 complete: bool, learned_state: str | None = None, allow_headless: bool = False) -> None:
    """Only plain-HTTP-replayable results are learned: html, json, and a
    redirect result (learned as its final URL, read as html). A complete
    page replaces the route — unless the existing route was only
    unreadable this time (a transient failure is schedule-watch's to count,
    not a reason to swap in whatever else was found); an incomplete-but-
    usable one is saved only when no route exists yet."""
    if not exam_name or source_type == "user" or not verified:  # 검색으로 찾은 출처도 공식(인정·likely)이면 배운다
        return
    # 개별 공고 글(게시판 글 하나)과 첫 화면 위젯은 시험 일정의 자리가 아니라 배우지 않는다
    if is_board_post(url) or is_widget_path(url):
        return
    if method == "redirect":
        method = "html"
    # headless: only a schedule page that beat a main-page widget (re-read
    # with a render, cookie gate retried) — never a widget.
    if method not in ("html", "json") and not (allow_headless and method == "headless"):
        return
    existing = get_learned_route(exam_name)
    if existing and (not complete or learned_state == "unreadable"):
        return
    hostname = urllib.parse.urlsplit(url).hostname or ""
    cache_store.save_learned_route(learned_route_key(exam_name), url, method, hostname)


# --- 본문 섹션 모드 (sections) ------------------------------------------------
#
# 일정 추출과 별개: 한 페이지(HTML·PDF·HWP/HWPX)의 본문에서 '응시자격'·'서류심사'·'검정과목' 같은 제목을 찾아
# 그 뒤 본문을 돌려준다. 시행계획 공고 PDF의 자격 요건을 읽을 때 쓴다. 같은 사이트 안에서만, https·사설 IP 차단은 그대로.

MAX_SECTIONS, SECTION_CHARS, SECTIONS_TOTAL = 5, 1500, 8000
MIN_SECTION_DENSITY = 15  # 제목 뒤 줄 평균 길이가 이보다 짧으면 메뉴로 보고 버린다


def _keyword_re(kw: str) -> re.Pattern:
    """제목 글자 사이 공백을 허용한다 ('자 격 요 건' = '자격요건')."""
    return re.compile(r"\s*".join(map(re.escape, re.sub(r"\s+", "", kw))))


def _density(text: str, pos: int) -> float:
    """pos 뒤 10줄의 평균 길이. 메뉴(짧은 줄의 나열)에 걸린 제목은 낮고, 40자 넘는 문장 줄이 하나도 없으면 0."""
    lines = [ln.strip() for ln in text[pos:pos + 1200].split("\n")[1:11] if ln.strip()]
    if not lines or max(map(len, lines)) < 40:
        return 0.0
    return sum(map(len, lines)) / len(lines)


def _plain(text: str) -> str:
    """본문에 HTML이 글자로 들어 있는 곳(큐넷 종목 상세 등)이 있어 태그·스타일을 지우고 줄을 살린다."""
    if "<" not in text and "&lt;" not in text:
        return text
    t = html.unescape(html.unescape(text))
    t = re.sub(r"<(style|script)\b.*?</\1>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<br\s*/?>|</(p|tr|li|td|th|div|h\d)>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return "\n".join(ln.strip() for ln in t.split("\n") if ln.strip())


def find_sections(text: str, keywords: list[str]) -> tuple[list[dict], list[str]]:
    """제목마다 본문이 가장 긴 곳 최대 2군데(메뉴처럼 짧은 줄만 이어지는 곳은 버림). 분량은 공평하게:
    먼저 제목마다 한 군데씩 SECTIONS_TOTAL을 나눠 주고, 남은 분량으로 두 번째 군데를 준다. (섹션 목록, 못 찾은 제목)."""
    text = re.sub(r"[ \t\xa0\u3000]+", " ", _plain(text).replace("\r", "\n"))
    picks: dict[str, list[int]] = {}
    missing = []
    for kw in keywords:
        hits = [m for m in _keyword_re(kw).finditer(text) if _density(text, m.start()) >= MIN_SECTION_DENSITY]
        chosen: list[int] = []
        for m in sorted(hits, key=lambda m: -_density(text, m.start())):
            start = text.rfind("\n", 0, m.start()) + 1  # 제목 줄 처음부터
            if all(abs(start - q) >= SECTION_CHARS for q in chosen):
                chosen.append(start)
            if len(chosen) == 2:
                break
        if chosen:
            picks[kw] = chosen
        else:
            missing.append(kw)
    sizes = {kw: [0] * len(ps) for kw, ps in picks.items()}
    first = min(SECTION_CHARS, SECTIONS_TOTAL // max(1, len(picks)))
    for kw in picks:
        sizes[kw][0] = first
    seconds = [kw for kw, ps in picks.items() if len(ps) > 1]
    room = SECTIONS_TOTAL - first * len(picks)
    for kw in seconds:
        sizes[kw][1] = min(SECTION_CHARS, room // len(seconds))
    out = []
    for kw, ps in picks.items():
        for start, size in sorted(zip(ps, sizes[kw])):
            if size < 200:  # 남은 분량이 너무 적으면 두 번째 군데는 뺀다
                continue
            end = min(len(text), start + size)
            out.append({"keyword": kw, "text": text[start:end].strip(), "truncated": end < len(text)})
    return out, missing


PARAGRAPH_MIN, PARAGRAPH_MAX, PARAGRAPHS_PER_KEYWORD = 30, 600, 3
TABLE_MAX = 1500  # 표 대체 한 번에 돌려줄 글자 수


def find_paragraphs(text: str, keywords: list[str]) -> tuple[list[dict], list[str]]:
    """제목으로 못 찾은 낱말: 그 낱말이 든 문장 줄(PARAGRAPH_MIN자 이상, 메뉴 줄은 제외)을 낱말마다 최대 3개 돌려준다."""
    lines = [ln.strip() for ln in re.sub(r"[ \t\xa0\u3000]+", " ", _plain(text).replace("\r", "\n")).split("\n")]
    out, missing = [], []
    for kw in keywords:
        pat = _keyword_re(kw)
        hits = list(dict.fromkeys(ln for ln in lines if len(ln) >= PARAGRAPH_MIN and pat.search(ln)))[:PARAGRAPHS_PER_KEYWORD]
        if not hits:
            missing.append(kw)
        out += [{"keyword": kw, "match": "문단", "text": h[:PARAGRAPH_MAX], "truncated": len(h) > PARAGRAPH_MAX} for h in hits]
    return out, missing


@_with_cookies
def find_table_rows(tables: list[dict], keywords: list[str]) -> tuple[list[dict], list[str]]:
    """제목·문단에서 못 찾은 낱말이 표 머리칸에 있으면 그 표를 "머리칸: 값" 줄로 돌려준다 (페이지 순서, TABLE_MAX자 안)."""
    out, missing = [], []
    for kw in keywords:
        pat, hit = _keyword_re(kw), None
        for t in tables:
            grid = _tables.expand_grid(t["rows"])
            head = next((r for r in grid if _tables._is_header_row(r)), None)
            if head and any(pat.search(_tables._clean(c["text"])) for c in head):
                hit = (head, [r for r in grid if r is not head and not _tables._is_header_row(r)])
                break
        if not hit:
            missing.append(kw)
            continue
        names = [_tables._clean(c["text"]) for c in hit[0]]
        lines = [" · ".join(f"{n}: {_tables._clean(c['text'])}" for n, c in zip(names, r) if _tables._clean(c["text"]))
                 for r in hit[1]]
        text = "\n".join(ln for ln in lines if ln)
        out.append({"keyword": kw, "match": "표", "text": text[:TABLE_MAX], "truncated": len(text) > TABLE_MAX})
    return out, missing


def attach_links(secs: list[dict], links: list[dict], base_url: str) -> None:
    """문단이 목록의 링크 글자(줄 하나)와 같으면 그 링크 주소를 붙인다. 같은 사이트(base domain) 링크만.
    붙인 주소는 에이전트가 다시 fetch_page로 열 때 공식 판정·비공식 날짜 제거를 똑같이 거친다."""
    base = derive_base_domain(urllib.parse.urlsplit(base_url).hostname or "")
    for sec in secs:
        if sec.get("match") != "문단" or "url" in sec:
            continue
        for ln in links:
            lines = [re.sub(r"\s+", " ", x).strip() for x in (ln.get("text") or "").split("\n")]
            if sec["text"] not in lines:
                continue
            u = urllib.parse.urljoin(base_url, ln.get("href") or "")
            parts = urllib.parse.urlsplit(u)
            if parts.scheme in ("http", "https") and derive_base_domain(parts.hostname or "") == base:
                sec["url"] = normalize_url(u)
                sec["url_official"] = is_verified_official(parts.hostname or "")
                break


def read_sections(url: str, keywords: list) -> dict:
    """url 한 페이지에서 keywords 제목의 본문. HTML은 정적 → (제목이 없거나 너무 짧으면) 헤드리스 순."""
    # 모델이 [{"title": "변경", "keywords": [...]}] 처럼 객체로 보내기도 한다 → 제목(title, 없으면 keyword·name)만 쓴다
    keywords = [k.get("title") or k.get("keyword") or k.get("name") if isinstance(k, dict) else k for k in keywords or []]
    kws = list(dict.fromkeys(k.strip() for k in keywords if isinstance(k, str) and k.strip()))[:MAX_SECTIONS]
    if not url:
        return _fail("sections를 쓸 때는 url이 필요합니다 (공고문·안내 페이지 주소)")
    if not kws:
        return _fail(f"sections에 찾을 제목을 1~{MAX_SECTIONS}개 넣으세요 (예: 응시자격, 서류심사, 검정과목)")
    host = urllib.parse.urlsplit(url).hostname or ""
    override = {derive_base_domain(host)} if host else set()
    if (why := validate_url_or_reason(url, override)) is not None:
        return _fail(why)
    if (qnet_q := qnet_notice_query(url)) is not None:  # 큐넷 공지는 POST로만 열려서 정적·헤드리스 읽기로는 본문이 없다
        return _qnet_sections(url, qnet_q, kws, override)
    _polite_wait(url)
    try:
        with _opener().open(urllib.request.Request(url, headers=REQUEST_HEADERS), timeout=_timeout()) as resp:
            final = resp.geturl()
            if (why := validate_url_or_reason(final, override)) is not None:
                return _fail(why)
            body = resp.read(MAX_PDF_BYTES + 1)
            charset = resp.headers.get_content_charset() or "utf-8"
    except Exception as e:
        return {**_result("읽을 수 없음", url, f"페이지를 열지 못했습니다 ({type(e).__name__})"), "sections": [], "missing": kws}
    if len(body) > MAX_PDF_BYTES:
        return {**_result("읽을 수 없음", final, "문서가 10MB를 넘어 읽지 않았습니다"), "sections": [], "missing": kws}
    kind, text, image_only = _documents.extract_document(body)
    method = kind
    if kind is None:
        try:
            html = body.decode(charset, errors="replace")
        except LookupError:
            html = body.decode("utf-8", errors="replace")
        page = parse_page(html)
        text, method = page.read_text() or page.get_text(), "static"
        if HEADLESS_AVAILABLE and (len(text) < 300 or find_sections(text, kws)[1]):  # 못 찾은 제목이 있으면 화면을 그려서 다시
            hl = _headless.render_and_sniff(final, override, timeout_s=20)
            if hl and hl.html and not hl.final_url.startswith("chrome-error"):
                p2 = parse_page(hl.html)
                t2 = p2.read_text() or p2.get_text()
                if len(find_sections(t2, kws)[1]) < len(find_sections(text, kws)[1]):  # 더 많은 제목을 찾았을 때만
                    text, method = t2, "headless"
    if not text:
        why = "이미지로만 된 문서라 글자를 읽을 수 없습니다" if image_only else "본문 글자를 읽지 못했습니다"
        res = {**_result("읽을 수 없음", final, why), "method": method, "sections": [], "missing": kws}
        if kind is not None:
            res["attempts"] = [{"method": kind, "ok": False, "reason": why}]
        return res
    secs, missing = find_sections(text, kws)
    if missing:  # 제목이 없는 문서(보도자료 등): 그 낱말이 든 문단을 대신 돌려준다
        paras, missing = find_paragraphs(text, missing)
        if kind is None:  # 게시판 목록: 글 제목 문단에 그 글 주소를 붙인다 (국시원 공고 목록 → seq=4028)
            attach_links(paras, page.links, final)
        secs += paras
    if missing and kind is None:  # 문단도 없으면: 낱말이 표 머리칸에 있는 표 (연도별 합격 현황 등)
        rows, missing = find_table_rows(page.tables, missing)
        secs += rows
    msg = "" if secs and not missing else (f"본문에서 찾지 못한 제목: {', '.join(missing)}. 제목을 다른 말로 바꿔 다시 부르거나, "
                                            "그 내용이 없는 문서일 수 있다고 안내하세요" if missing else "")
    events, attempts = [], []
    if missing and kind is not None:  # 첨부에서 제목을 못 찾았으면: 같은 본문에서 날짜를 한 번 더 (일정 읽기와 같은 방법)
        today = datetime.now(KST).date()
        events = document_events(text, lambda t, **kw: _dates.parse_date_spans(t, is_verified_official(host), today, **kw))
        attempts = [{"method": f"{kind} 제목별 본문", "ok": False, "reason": f"못 찾은 제목: {', '.join(missing)}"},
                    {"method": f"{kind} 날짜 읽기", "ok": bool(events), "reason": "" if events else "날짜 0개"}]
        if events:
            msg += f" 같은 문서에서 날짜 {len(events)}개를 읽어 events에 넣었습니다 (표에서 읽어 이름표가 없을 수 있음)"
    shown, total = prioritize_events(events, datetime.now(KST).date(), MAX_EVENTS) if events else ([], 0)
    res = _result("읽음" if secs or events else "읽을 수 없음", final, msg.strip(), events=shown, total_events=total,
                  verified_official=is_verified_official(host))
    res = {**res, "method": method, "sections": secs, "missing": missing, "text_length": len(text)}
    if attempts:
        res["attempts"] = attempts
    return res


# --- Q-Net 공지사항 (man004.do) ------------------------------------------------
# The one site-specific reader: the notice rows only arrive by XHR
# (getNoticeList → id=man00401s01) and a notice opens only by POST
# (goNext → man00402 + ARTL_SEQ), so exploring links can't reach either.
# A notice's address is returned as the man00402 URL with ARTL_SEQ in the
# query; fetch_page turns that back into the POST.
QNET_HOST_RE = re.compile(r"^(?:www\.)?q-net\.or\.kr$", re.IGNORECASE)
QNET_ROW_RE = re.compile(r"<tr\b.*?</tr>", re.IGNORECASE | re.DOTALL)
QNET_FILE_RE = re.compile(r"fileDownMan004\(\s*'([^']+)'\s*,\s*'([^']*)'\s*,\s*'(\d+)'\s*\)")
QNET_TEXT_MAX = 8000


def qnet_notice_query(url: str) -> dict | None:
    """The query of a Q-Net 공지사항 list (man00401) or detail (man00402) URL, else None."""
    parts = urllib.parse.urlsplit(url)
    if not QNET_HOST_RE.match(parts.hostname or "") or parts.path != "/man004.do":
        return None
    q = dict(urllib.parse.parse_qsl(parts.query))
    return q if q.get("id") in ("man00401", "man00402") else None


def _strip_tags(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _notice_text(fragment: str) -> str:
    """Body HTML → lines. Inline tags go without a space: the editor splits words into spans ("2026</span><span>년")."""
    t = re.sub(r"<!--.*?-->|<(style|script|title)\b.*?</\1>", "", fragment, flags=re.DOTALL | re.IGNORECASE)
    t = re.sub(r"<br\s*/?>|</(?:p|tr|li|td|th|div|h\d)>", "\n", t, flags=re.IGNORECASE)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return "\n".join(ln for ln in (" ".join(x.split()) for x in t.split("\n")) if ln)


def parse_qnet_notice_list(fragment: str, detail_base: str) -> list[dict]:
    """Rows of the man00401s01 fragment: [{title, date, dept, pinned, url}]."""
    out = []
    for row in QNET_ROW_RE.findall(fragment):
        seq = re.search(r"goNext\(\s*'(\d+)'", row)
        if not seq:
            continue
        title = re.search(r'title="([^"]+)"', row)
        a = re.search(r"<a\b[^>]*>(.*?)</a>", row, re.DOTALL)
        date_m = re.search(r'class="date">\s*([\d.]+)', row)
        dept = re.search(r'class="tbodyWriter"[^>]*>(.*?)</td>', row, re.DOTALL)
        out.append({
            "title": html.unescape(title.group(1)).strip() if title else _strip_tags(a.group(1) if a else ""),
            "date": date_m.group(1).strip(".").replace(".", "-") if date_m else "",
            "dept": _strip_tags(dept.group(1)) if dept else "",
            "pinned": "typeNoti" in row.split(">", 1)[0],
            "url": f"{detail_base}&ARTL_SEQ={seq.group(1)}",
        })
    return out


def parse_qnet_notice_view(page_html: str, file_base: str) -> dict | None:
    """A man00402 detail page: {title, date, text, attachments:[{name, url}]}; None without a notice body."""
    start = page_html.find('class="board_area"')
    if start < 0:
        return None
    end = page_html.find('class="prevNnext"', start)
    board = page_html[start:end if end > 0 else None]
    title = re.search(r"<dt>.*?<p>(.*?)</p>", board, re.DOTALL)
    date_m = re.search(r"최종수정일</em>\s*<em[^>]*>\s*([\d.]+)", board)
    body = re.search(r'class="view_txt"[^>]*>(.*?)<div class="btnArea"', board, re.DOTALL)
    text = _notice_text(body.group(1)) if body else ""
    files = [{"name": name, "url": file_base + "&" + urllib.parse.urlencode(
        {"filePath": path, "fileName": name, "fileSeq": seq, "href": "0"})}
        for path, name, seq in QNET_FILE_RE.findall(board)]
    return {"title": _strip_tags(title.group(1)) if title else "",
            "date": date_m.group(1).strip(".").replace(".", "-") if date_m else "",
            "text": text[:QNET_TEXT_MAX], "truncated": len(text) > QNET_TEXT_MAX, "attachments": files}


def read_qnet_notice(url: str, q: dict, allowed_override: set[str] | None) -> dict:
    parts = urllib.parse.urlsplit(url)
    base = f"https://{parts.hostname}/man004.do?"
    site = urllib.parse.urlencode({"gSite": q.get("gSite", "L"), "gId": q.get("gId", "")})
    verified = is_verified_official(parts.hostname or "")
    seq = q.get("ARTL_SEQ", "")
    if q["id"] == "man00402" and seq.isdigit():
        form = urllib.parse.urlencode({"page": q.get("page", "1"), "BOARD_ID": "Q001", "ARTL_SEQ": seq,
                                       "schType": "A", "schText": "", "notiType": "10"}).encode()
        body = _fetch_plain_bytes(f"{base}id=man00402&{site}", "POST", allowed_override, data=form)
        file_base = f"{base}id=man00402s01&{site}&fileCode=R001&BOARD_ID=Q001&ARTL_SEQ={seq}"
        view = parse_qnet_notice_view(body.decode("utf-8", errors="replace"), file_base) if body else None
        if not view or not view["text"]:
            return {**_result("읽을 수 없음", url, "Q-Net 공지 본문을 읽지 못했습니다", verified_official=verified),
                    "method": "qnet_notice"}
        msg = ("Q-Net 공지 본문입니다. 첨부파일(PDF·HWP) 내용은 attachments[].url을 fetch_page에 넘기면 "
               "읽힙니다 (응시자격 등 제목별 본문은 sections 사용)") if view["attachments"] else ""
        return {**_result("읽음", url, msg, verified_official=verified), "method": "qnet_notice", "notice": view}
    page = q.get("page", "1") if q.get("page", "1").isdigit() else "1"
    body = _fetch_plain_bytes(f"{base}id=man00401s01&{site}&page={page}&schText=&schType=A&notiType=10",
                              "GET", allowed_override)
    notices = parse_qnet_notice_list(body.decode("utf-8", errors="replace"), f"{base}id=man00402&{site}") if body else []
    if not notices:
        return {**_result("읽을 수 없음", url, "Q-Net 공지사항 목록을 읽지 못했습니다", verified_official=verified),
                "method": "qnet_notice"}
    return {**_result("읽음", url, "Q-Net 공지사항 목록입니다 (최신순, date는 최종수정일). 공지 본문·첨부파일은 "
                      "notices[].url을 그대로 fetch_page에 넘기면 읽힙니다", verified_official=verified),
            "method": "qnet_notice", "notices": notices}


def _qnet_sections(url: str, q: dict, kws: list[str], override: set[str]) -> dict:
    """sections 모드의 큐넷 공지: 상세(ARTL_SEQ)면 공지 본문에서 제목별 본문을 찾고 notice도 함께, 목록이면 sections 없이 notices."""
    res = read_qnet_notice(url, q, override)
    if "notice" not in res:  # 목록(또는 본문을 못 읽음): sections는 무시
        return {**res, "sections": [], "missing": kws} if q["id"] == "man00402" and q.get("ARTL_SEQ", "").isdigit() else res
    text = res["notice"]["text"]
    secs, missing = find_sections(text, kws)
    out = {**res, "sections": secs, "missing": missing, "text_length": len(text)}
    if missing:
        out["message"] = (f"공지 본문에서 찾지 못한 제목: {', '.join(missing)}. notice.text에 공지 본문 전체가 있으니 "
                          "거기서 확인하거나, 첨부파일(attachments[].url)을 sections와 함께 다시 부르세요")
    return out


@_with_cookies
def fetch_page(url, source_type: str | None = None, exam_name: str | None = None,
               search_rank: int | None = None, retry: bool = False) -> dict:
    """retry=True: a 실패 사례 re-check (run_sites.py / weekly_report.py) —
    a failure isn't counted again; a full success still resolves it."""
    if not url:  # 주소 없이 시험명만: 예전에 찾은 출처(학습된 경로)를 읽는다. 없으면 검색하라고 알린다
        route = (get_seed_route(exam_name, None) or get_learned_route(exam_name)) if exam_name else None
        if not route:
            return {"success": False, "status": "no_route",
                    "message": f"'{exam_name or ''}'에 저장된 출처가 없습니다. naver_search로 공식 페이지를 찾은 뒤 fetch_page(source_type=search)로 읽으세요"}
        url = route["url"]
        source_type = "official" if is_verified_official(urllib.parse.urlsplit(url).hostname or "") else "search"
    if not retry and (hit := _cached_response(url, exam_name, source_type)) is not None:
        return hit
    _call_approved.domains = _approved_domains()
    _page_cache_off.on = retry
    try:
        result = _fetch_page(url, source_type, exam_name, search_rank)
        _record_outcome(url, exam_name, result, retry)
        _store_response(url, exam_name, source_type, result)
        return json.loads(json.dumps(result))  # the cache keeps its own copy
    finally:
        _call_deadline.at = None
        _call_approved.domains = None
        _page_cache_off.on = False


def _track_candidate_success(ex: "_Explorer", final_host: str, exam_name: str | None, events: list[dict]) -> None:
    """공식 후보 bookkeeping: a likely (non-denylisted) domain, or one
    already registered, gets a success day and its dates (for the daily
    cross-source check in approve_domain.py --auto)."""
    domain = derive_base_domain(final_host)
    try:
        if ex.verified_value(final_host) == "likely":
            o = ex.official
            if _official.is_denied(final_host, o["title"]):
                return
            score, reasons, title = o["score"], o["reasons"], o["title"]
        else:
            row = cache_store.get_official_candidate(domain)
            if not row or not row["approved_at"] or row["revoked_at"]:
                return
            score, reasons, title = row["score"], [r for r in row["reasons"].split("; ") if r], row["title"]
        dated = [{**e, "start": _cache_date(e.get("start")), "end": _cache_date(e.get("end"))} for e in events]
        cache_store.record_official_success(domain, exam_name or "", score, reasons, title, dated)
    except Exception:
        logger.exception("공식 후보 기록 실패")


# Read, right exam, nothing upcoming: a normal state, not a 실패 사례.
NORMAL_STATUSES = ("다음 회차 미공고", "다가오는 일정 없음")


def _failure_cause(result: dict) -> str | None:
    status = result.get("상태")
    if status in ("읽을 수 없음", "로그인 필요"):
        return f"{status}: {result.get('message', '')}".rstrip(": ")
    if status == "읽음":
        if result.get("exam_matched") is False:
            return "exam_matched=false"
        if result.get("status") in NORMAL_STATUSES:
            return None  # the site is fine; there's just no upcoming date yet
        if result.get("complete") is False:
            return "complete=false"
    return None


def _record_outcome(url, exam_name, result: dict, retry: bool = False) -> None:
    """실패 사례 bookkeeping (and clearing it on a later full success).
    Pre-request failures (success=false) aren't recorded. A retry stamps
    last_retry instead of counting the failure again."""
    if not isinstance(url, str):
        return
    name = exam_name.strip() if isinstance(exam_name, str) else ""
    try:
        if retry:
            cache_store.mark_fetch_retry(name, url)
        if not result.get("success"):
            return
        cause = _failure_cause(result)
        if cause:
            if not retry:
                cache_store.record_fetch_failure(name, url, result.get("final_url") or url, cause)
            if cause != "complete=false":  # an incomplete-but-read page isn't the site failing
                cache_store.record_official_failure(derive_base_domain(urllib.parse.urlsplit(url).hostname or ""))
        else:
            cache_store.resolve_fetch_failure(name, url)
    except Exception:
        logger.exception("실패 사례 기록 실패")


def _fetch_page(url, source_type: str | None = None, exam_name: str | None = None,
                search_rank: int | None = None) -> dict:
    if not isinstance(url, str) or not url.strip():
        return _fail("url 값이 올바르지 않습니다")
    if source_type is not None and source_type not in ("official", "user", "search"):
        return _fail("source_type 값이 올바르지 않습니다 (official, user 또는 search)")
    if exam_name is not None and not isinstance(exam_name, str):
        return _fail("exam_name 값이 올바르지 않습니다")
    if search_rank is not None and (isinstance(search_rank, bool) or not isinstance(search_rank, int)):
        return _fail("search_rank 값이 올바르지 않습니다")
    exam_name = exam_name.strip() if isinstance(exam_name, str) and exam_name.strip() else None

    start_url = normalize_url(url)
    today = datetime.now(KST).date()

    # source_type="user"/"search", or any start site not on the allowlist:
    # skip the configured allowlist but stay on the one site the caller
    # asked for (https, private-IP block and login detection always apply).
    # Such a site is scored (official_score) and may become "likely".
    initial_host = urllib.parse.urlsplit(start_url).hostname or ""
    if source_type in ("user", "search") or not is_domain_allowed(initial_host, get_allowed_domains()):
        allowed_override: set[str] | None = {derive_base_domain(initial_host)} if initial_host else set()
    else:
        allowed_override = None
    allowed = allowed_override if allowed_override is not None else get_allowed_domains()
    official_call = source_type in (None, "official")

    pre = validate_url_or_reason(start_url, allowed_override)
    if pre:
        return _fail(pre)
    if (qnet_q := qnet_notice_query(start_url)) is not None:
        return read_qnet_notice(start_url, qnet_q, allowed_override)

    ex = _Explorer(start_url, url, exam_name, allowed, allowed_override, today, search_rank)

    def add_official(result: dict) -> dict:
        if ex.official is not None:
            result["official_score"] = ex.official["score"]
            result["official_signals"] = ex.official["reasons"]
        return result

    # Step 0: a learned route is simply the first page visited; if it is
    # already complete for this exam, nothing else is fetched.
    direct = False
    if exam_name and source_type != "user":
        route = get_seed_route(exam_name, start_url) or get_learned_route(exam_name)
        if route and (is_widget_path(start_url) or normalize_url(route["url"]) == start_url):
            ex.visit_learned(route)  # 첫 화면(또는 경로 주소 자체)으로 불렀다: 시작·학습 경로
        elif route and not is_board_post(start_url):
            # 첨부나 다른 페이지를 직접 열었다(G16: 의사 실기 공고 PDF): 링크 탐색 없이 그 한 장만 읽는다.
            # 일반 페이지에서 날짜가 0개일 때만 시작·학습 경로로 넘어간다 (첨부는 그 파일 결과 그대로)
            direct = True
            first = ex.visit(start_url)
            if first is not None and "hard_terminal" in first:
                return add_official(first["hard_terminal"])
            if not ex.best_page() and (first or {}).get("method") not in ("pdf", "hwp", "hwpx"):
                ex.visit_learned(route)
                ok = bool(ex.best_page())
                ex.attempts += [{"method": "요청한 페이지", "url": start_url, "ok": False, "reason": "날짜 0개"},
                                {"method": "시작 경로", "url": route["url"], "ok": ok, "reason": "" if ok else "날짜 0개"}]
    if getattr(ex, "skipped", None) in ("seed", "seed_no_upcoming"):
        pass  # 시작 경로 페이지에 다가오는 일정이 없음: 사이트 탐색 없이 그 페이지 일정과 공고 목록 안내를 돌려준다
    elif not ex.done() and not direct:
        hard = ex.explore()
        if hard is not None and not ex.best_page():
            return add_official(hard)

    def record_status(complete: bool, final_url: str | None) -> None:
        host = urllib.parse.urlsplit(final_url or start_url).hostname or ""
        if not official_call or not is_verified_official(host):
            return
        try:
            cache_store.set_exam_status(exam_name or default_exam_name(host), complete, url, final_url)
        except Exception:
            logger.exception("시험 complete 상태 저장 실패")

    def explore_notes(result: dict) -> dict:
        if getattr(ex, "skipped", None) == "seed_no_upcoming":
            result["explore_skipped"] = ex.skipped
            result["next_action"] = ex.seed_note  # 다른 안내(검색 등)는 붙이지 않는다
        elif getattr(ex, "skipped", None) == "seed":
            result["explore_skipped"] = "seed"
        elif getattr(ex, "skipped", None):
            result["explore_skipped"] = ex.skipped
            note = BOARD_POST_NEXT_ACTION_EVENTS if any(p.get("events") for p in ex.pages) else BOARD_POST_NEXT_ACTION
            result["next_action"] = note + (f" / {result['next_action']}" if result.get("next_action") else "")
        if getattr(ex, "stopped", None):
            result["explore_stopped"] = ex.stopped
            result["message"] = f"{result['message']} ({EXPLORE_STOPPED_NOTE})" if result.get("message") else EXPLORE_STOPPED_NOTE
        return result

    def visited_list() -> list[dict]:
        return [{"url": p.get("final_url") or p["url"], "score": p.get("score", 0)} for p in ex.pages[:MAX_PAGES + 2]]

    visited = visited_list()
    best = ex.best_page()
    if best is None:
        start_rec = ex.pages[0] if ex.pages else {}
        if any(p.get("image_only") for p in ex.pages):
            message = "일정이 이미지로만 제공되어 읽을 수 없습니다 (PDF에 텍스트가 없음)"
        else:
            message = start_rec.get("reason") or "일정을 찾지 못했습니다"
        fail_verified = ex.verified_value(urllib.parse.urlsplit(start_rec.get("final_url") or start_url).hostname or "")
        # 페이지는 읽었는데 일정(날짜)만 없을 때: '못 열었다'로 읽히지 않게 읽음 + 일정 0건 + 본문 읽는 방법
        read_ok = start_rec.get("page") is not None and not start_rec.get("reason") and not start_rec.get("image_only")
        result = _result("읽음" if read_ok else "읽을 수 없음", url, message, links=ex.response_links(None), verified_official=fail_verified)
        if read_ok:
            result["next_action"] = "이 페이지 본문은 sections로 다시 읽으세요. 예: 물은 내용의 낱말"
        if (doc := next((p for p in ex.pages if p.get("text")), None)) is not None:
            # 첨부를 읽었는데 날짜가 0개: 같은 본문을 sections 방법(제목별 본문)으로 한 번 더
            secs, miss = find_sections(doc["text"], DOC_FALLBACK_TITLES)
            if miss:
                secs += find_paragraphs(doc["text"], miss)[0]
            ex.attempts += [{"method": doc["method"], "url": doc["final_url"], "ok": False, "reason": "날짜 0개"},
                            {"method": f"{doc['method']} 제목별 본문", "ok": bool(secs), "reason": "" if secs else "일정 제목이 없음"}]
            if secs:
                result.update({"상태": "읽음", "sections": secs,
                               "message": "첨부에서 날짜를 찾지 못해 일정 제목이 있는 본문을 대신 돌려줍니다"})
        if getattr(ex, "attempts", None):
            result["attempts"] = ex.attempts
        result["complete"] = False
        result["visited"] = visited
        record_status(False, start_rec.get("final_url") or start_url)
        return explore_notes(add_official(result))

    best = ex.prefer_schedule_page(best)
    final_url = best["final_url"]
    final_host = urllib.parse.urlsplit(final_url).hostname or ""
    verified = is_verified_official(final_host)
    if best["exam_matched"]:
        _track_candidate_success(ex, final_host, exam_name, best["events"])
    complete = bool(best["complete"])
    events = best["events"]
    mark_pairing_uncertain(events)

    # Saved to 보관함 only when the events are this exam's (or no exam_name
    # was given) — a page about a different exam never lands under this name.
    _decorate_and_cache(events, final_url, source_type, exam_name, save=best["exam_matched"])
    if best["exam_matched"] and not best.get("seed") and (best["usable"] or complete or ex.is_schedule_info_page(best)):
        learnable = verified or (ex.verified_value(final_host) == "likely"
                                 and not _official.is_denied(final_host, (ex.official or {}).get("title", "")))
        _maybe_learn(exam_name, source_type, learnable, final_url, best["method"], complete, ex.learned_state,
                     allow_headless=bool(best.get("over_widget")))
    record_status(complete, final_url)

    # 다음 회차 미공고: every exam day of this exam is past. Check up to 2
    # 공지/게시판 links for the next round while the crawl budget lasts.
    last_round = _last_round(events, today) if best["exam_matched"] and not complete else None
    notice_url, next_events = None, []
    if last_round:
        for u in ([] if getattr(ex, "skipped", None) else ex.notice_links()):
            if ex.remaining() <= 5:
                break
            notice_url = notice_url or u
            rec = ex.visit(u)
            if rec and "hard_terminal" not in rec and rec.get("exam_matched"):
                found = [ev for ev in rec["events"] if (d := _event_date(ev)) and d >= today]
                if found:
                    _decorate_and_cache(found, rec["final_url"], source_type, exam_name, save=False)
                    next_events += found
                    notice_url = rec["final_url"]
        visited = visited_list()

    shown = dedup_response_events(events + next_events)
    capped_events, total_events = prioritize_events(shown, today, MAX_EVENTS)
    result = _result(
        "읽음", url, "",
        events=capped_events, total_events=total_events,
        verified_official=ex.verified_value(final_host),
    )
    if total_events > len(capped_events):
        result["truncated"] = True
    if rounds := _tables.group_rounds(shown, today):
        result["rounds"] = rounds[:MAX_ROUNDS]
        if len(rounds) > MAX_ROUNDS:
            result["rounds_truncated"] = True
            result["total_rounds"] = len(rounds)
    add_official(result)
    result["method"] = best["method"]
    result["source_kind"] = "widget" if best.get("widget") else "page"
    if last_round and not next_events:
        result["status"] = "다음 회차 미공고"
        result["last_round"] = last_round
        if notice_url:
            result["notice_url"] = notice_url
    else:
        result["complete"] = complete
        if next_events:
            result["notice_url"] = notice_url
        elif not complete and best["exam_matched"] and (dated := [d for ev in events if (d := _event_date(ev))]) \
                and not any(d >= today for d in dated):
            result["status"] = "다가오는 일정 없음"  # right exam, but no date today or later (연도 없는 날짜는 판단하지 않음)
    if wants_page_text(complete, final_url or url):  # 요청한 페이지 본문(메뉴·푸터 빼고 표 포함)을 앞부분만 함께 준다
        # (비공식 출처면 official_gate가 날짜를 비우므로, 수수료·합격기준·자격 구분 같은 본문은 이것뿐이다)
        req = next((p for p in ex.pages if p.get("url") in (url, start_url) and p.get("page") is not None), best)
        if req.get("page") is not None and hasattr(req["page"], "read_text") and (txt := req["page"].read_text()):
            result["page_text"] = txt[:PAGE_TEXT_MAX]
            if len(txt) > PAGE_TEXT_MAX:
                result["page_text_truncated"] = True
            result["page_text_url"] = req.get("final_url") or req.get("url")
    if exam_name:
        result["exam_matched"] = best["exam_matched"]
    if final_url != url and final_url != start_url:
        result["final_url"] = final_url
    if best.get("learned"):
        result["learned_from"] = url
    result["visited"] = visited
    if getattr(ex, "attempts", None):
        result["attempts"] = ex.attempts
    if not best["exam_matched"]:
        result["message"] = f"'{exam_name}'에 해당하는 일정을 찾지 못해 페이지 전체 일정을 반환합니다"
    elif result.get("status") == "다음 회차 미공고":
        # 이 사이트(일정 페이지·공지 게시판)에서 못 찾았을 뿐, 공고가 없다는 뜻은 아니다: 다른 공식 발표를 찾게 한다
        result["message"] = (f"마지막 회차({last_round['name']}, {last_round['date']})가 지났고, "
                             "이 사이트에서는 다음 회차 일정을 찾지 못했습니다 (공고가 없다는 뜻은 아님)")
        nxt = int(last_round["date"][:4]) + 1
        result["next_action"] = (f"'아직 공고되지 않았다'고 답하기 전에 naver_search(kind=web)를 한 번 호출해 queries에 "
                                 f"'{exam_name or ''} {nxt}년도 시험 일정', '{exam_name or ''} {nxt} 일정 발표 보도자료'를 넣고, "
                                 "시행기관·정부 부처의 공식 발표(보도자료·공고)가 있으면 fetch_page(source_type=search)로 읽어 답할 것. "
                                 "그래도 없을 때만 다음 회차가 아직 공고되지 않았다고 말할 것.")
    elif next_events:
        result["message"] = "지난 회차 일정과 함께, 공지 게시판에서 찾은 다음 회차 일정을 반환합니다"
    elif not complete:
        result["message"] = "다가오는 시험일과 접수 일정이 함께 있는 페이지를 찾지 못해, 찾은 것 중 가장 나은 결과를 반환합니다"
    return explore_notes(result)


# --- HTTP server --------------------------------------------------------


class FetchHandler(BaseHTTPRequestHandler):
    server_version = "FetchPageTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        # /fetch/text: the same JSON labeled text/plain, for Dify. Dify's API tool
        # turns an application/json reply into a JSON message *and* a text message,
        # and its agent strategy plugin (langgenius/agent function_calling) shows
        # both — the model saw "{...}tool response: {...}.". Text is shown once.
        as_text = self.path == "/fetch/text"
        self.send_header("Content-Type", f"{'text/plain' if as_text else 'application/json'}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path not in ("/fetch", "/fetch/text"):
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
        if data.get("sections"):  # 본문 섹션 모드: 일정 추출 대신 제목별 본문
            secs = data.get("sections")  # 배열이 정석이지만 모델이 '응시자격, 서류심사' 문자열로 보내도 받는다
            self._send_json(200, official_gate(read_sections(data.get("url"), secs if isinstance(secs, list) else re.split(r"[,，、]", str(secs)))))
            return
        self._send_json(
            200, trim_rows(official_gate(fetch_page(data.get("url"), source_type=data.get("source_type"), exam_name=data.get("exam_name"),
                                          search_rank=data.get("search_rank"), retry=data.get("retry") is True)),
                      # Dify(/fetch/text)에게만 줄인다. /fetch를 부르는 schedule-watch는 row 원문을 캐시 키로 맞춰 본다
                      data.get("exam_name") if self.path == "/fetch/text" else None)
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
