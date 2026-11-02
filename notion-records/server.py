#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /save_record and POST /list_record.

Two record types live in Notion:
  - "일정" (schedule): rows in the RECORDS_DB_ID database.
  - "노트" (note): pages nested under NOTES_ROOT_PAGE_ID, located by an
    arbitrary page_path (or a direct page_url).

Run with `--serve`; listens on PORT (default 8000). Intended to be
registered as a Dify custom tool via openapi.yaml in this directory.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
MAX_TEXT_LENGTH = 3000
RICH_TEXT_CHUNK_SIZE = 2000
MAX_NOTE_LIST = 20

SCHEDULE_PROP_TITLE = "제목"
SCHEDULE_PROP_DATE = "날짜"
SCHEDULE_PROP_CATEGORY = "구분"
SCHEDULE_PROP_MEMO = "메모"
SCHEDULE_PROP_SOURCE = "출처링크"
SCHEDULE_PROP_CACHE_KEY = "보관함 키"
DATE_CHANGE_REQUIRED_SOURCE = "사용자 직접 입력(공식 확인 안 됨)"

CACHE_PROP_EXAM = "시험명"
CACHE_PROP_ROW = "회차"
CACHE_PROP_LABEL = "항목"
CACHE_PROP_DATE = "날짜"
CACHE_PROP_TEXT = "원문"
CACHE_PROP_SOURCE = "출처"
CACHE_PROP_LAST_CHECKED = "마지막 확인일"
CACHE_PROP_STATUS = "상태"
CACHE_STATUS_OK = "정상"
CACHE_STATUS_CHANGED = "변경됨"
CACHE_STATUS_FAILED = "확인 실패"

CHANGELOG_PROP_TITLE = "제목"
CHANGELOG_PROP_ROW = "회차"
CHANGELOG_PROP_LABEL = "항목"
CHANGELOG_PROP_OLD_DATE = "이전날짜"
CHANGELOG_PROP_NEW_DATE = "새날짜"
CHANGELOG_PROP_OCCURRED = "발생일시"
CHANGELOG_PROP_READ = "읽음"

KST = ZoneInfo("Asia/Seoul")
WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PAGE_ID_TRAIL_RE = re.compile(r"([0-9a-fA-F]{32})$")

HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
TODO_RE = re.compile(r"^[-*]\s+\[([ xX])\]\s+(.*)$")
BULLET_RE = re.compile(r"^[-*]\s+(.*)$")
NUMBERED_RE = re.compile(r"^\d+\.\s+(.*)$")
QUOTE_RE = re.compile(r"^>\s?(.*)$")
DIVIDER_RE = re.compile(r"^-{3,}$")
TABLE_ROW_RE = re.compile(r"^\|(.+)\|$")
TABLE_SEP_RE = re.compile(r"^\|?[\s:|-]+\|?$")
CODE_FENCE_RE = re.compile(r"^```(\w*)\s*$")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")

DEFAULT_ANNOTATIONS = {
    "bold": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
    "code": False,
    "color": "default",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("notion_records")


class ConfigError(Exception):
    pass


# --- environment -----------------------------------------------------------


def get_notion_token() -> str:
    token = os.environ.get("NOTION_TOKEN")
    if not token:
        raise ConfigError("NOTION_TOKEN environment variable is not set")
    return token


def get_records_db_id() -> str:
    db_id = os.environ.get("RECORDS_DB_ID")
    if not db_id:
        raise ConfigError("RECORDS_DB_ID environment variable is not set")
    return db_id


def get_notes_root_page_id() -> str:
    root_page_id = os.environ.get("NOTES_ROOT_PAGE_ID")
    if not root_page_id:
        raise ConfigError("NOTES_ROOT_PAGE_ID environment variable is not set")
    return root_page_id


def get_schedule_cache_db_id() -> str:
    db_id = os.environ.get("SCHEDULE_CACHE_DB_ID")
    if not db_id:
        raise ConfigError("SCHEDULE_CACHE_DB_ID environment variable is not set")
    return db_id


def get_change_log_db_id() -> str:
    db_id = os.environ.get("CHANGE_LOG_PAGE_ID")
    if not db_id:
        raise ConfigError("CHANGE_LOG_PAGE_ID environment variable is not set")
    return db_id


# --- low-level Notion client -------------------------------------------------


def notion_request(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{NOTION_API_BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        logger.warning("notion API request failed with status %s", e.code)
        if e.code in (401, 403, 404):
            raise PermissionError("no access to the configured Notion resource") from e
        raise RuntimeError(f"Notion API 오류 (status={e.code})") from e
    except urllib.error.URLError as e:
        raise RuntimeError("Notion API에 연결할 수 없습니다") from e


def paginate(token: str, method: str, path: str, payload: dict | None = None) -> list[dict]:
    results: list[dict] = []
    cursor = None
    while True:
        if method == "GET":
            sep = "&" if "?" in path else "?"
            full_path = f"{path}{sep}page_size=100"
            if cursor:
                full_path += f"&start_cursor={urllib.parse.quote(cursor)}"
            page = notion_request(token, "GET", full_path)
        else:
            body = dict(payload or {})
            body["page_size"] = 100
            if cursor:
                body["start_cursor"] = cursor
            page = notion_request(token, method, path, body)
        results.extend(page.get("results", []))
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
    return results


def normalize_id(value: str | None) -> str:
    return (value or "").replace("-", "").lower()


def fallback_page_url(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"


def extract_page_id_from_url(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    path = url.split("?", 1)[0].rstrip("/")
    segment = path.rsplit("/", 1)[-1]
    m = PAGE_ID_TRAIL_RE.search(segment)
    if not m:
        return None
    hexid = m.group(1).lower()
    return f"{hexid[0:8]}-{hexid[8:12]}-{hexid[12:16]}-{hexid[16:20]}-{hexid[20:32]}"


def extract_title(page: dict) -> str:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in prop.get("title", []))
    return ""


# --- response helpers --------------------------------------------------------


def save_fail(reason: str) -> dict:
    return {"success": False, "message": f"저장 실패: {reason}"}


def list_fail(reason: str) -> dict:
    return {"success": False, "message": f"조회 실패: {reason}"}


# --- text / markdown helpers --------------------------------------------------


def chunk_text(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def rich_text_from(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": c}} for c in chunk_text(text, RICH_TEXT_CHUNK_SIZE)]


def parse_inline_rich_text(text: str) -> list[dict]:
    raw_segments: list[tuple[str, bool]] = []
    pos = 0
    for m in BOLD_RE.finditer(text):
        if m.start() > pos:
            raw_segments.append((text[pos : m.start()], False))
        raw_segments.append((m.group(1), True))
        pos = m.end()
    if pos < len(text) or not raw_segments:
        raw_segments.append((text[pos:], False))

    result = []
    for content, bold in raw_segments:
        for chunk in chunk_text(content, RICH_TEXT_CHUNK_SIZE):
            ann = dict(DEFAULT_ANNOTATIONS)
            ann["bold"] = bold
            result.append({"type": "text", "text": {"content": chunk}, "annotations": ann})
    return result or [{"type": "text", "text": {"content": ""}, "annotations": dict(DEFAULT_ANNOTATIONS)}]


def paragraph_block(text: str) -> dict:
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": parse_inline_rich_text(text)}}


def heading_block(text: str, level: int) -> dict:
    key = f"heading_{level}"
    return {"object": "block", "type": key, key: {"rich_text": parse_inline_rich_text(text)}}


def bulleted_block(text: str) -> dict:
    return {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": parse_inline_rich_text(text)},
    }


def numbered_block(text: str) -> dict:
    return {
        "object": "block",
        "type": "numbered_list_item",
        "numbered_list_item": {"rich_text": parse_inline_rich_text(text)},
    }


def todo_block(text: str, checked: bool) -> dict:
    return {
        "object": "block",
        "type": "to_do",
        "to_do": {"rich_text": parse_inline_rich_text(text), "checked": checked},
    }


def quote_block(text: str) -> dict:
    return {"object": "block", "type": "quote", "quote": {"rich_text": parse_inline_rich_text(text)}}


def code_block(content: str, language: str) -> dict:
    return {
        "object": "block",
        "type": "code",
        "code": {"rich_text": [{"type": "text", "text": {"content": content}}], "language": language or "plain text"},
    }


def parse_table_row(line: str) -> list[str]:
    inner = line.strip().strip("|")
    return [c.strip() for c in inner.split("|")]


def table_block(rows: list[list[str]]) -> dict:
    width = max(len(r) for r in rows)
    table_rows = []
    for r in rows:
        cells = r + [""] * (width - len(r))
        table_rows.append(
            {
                "object": "block",
                "type": "table_row",
                "table_row": {"cells": [parse_inline_rich_text(c) for c in cells]},
            }
        )
    return {
        "object": "block",
        "type": "table",
        "table": {
            "table_width": width,
            "has_column_header": True,
            "has_row_header": False,
            "children": table_rows,
        },
    }


def markdown_to_blocks(md: str) -> list[dict]:
    lines = md.split("\n")
    blocks: list[dict] = []
    i, n = 0, len(lines)
    while i < n:
        stripped = lines[i].strip()

        if not stripped:
            i += 1
            continue

        fence_m = CODE_FENCE_RE.match(stripped)
        if fence_m:
            lang = fence_m.group(1) or "plain text"
            i += 1
            code_lines = []
            while i < n and not CODE_FENCE_RE.match(lines[i].strip()):
                code_lines.append(lines[i])
                i += 1
            i += 1
            blocks.append(code_block("\n".join(code_lines), lang))
            continue

        if DIVIDER_RE.match(stripped):
            blocks.append({"object": "block", "type": "divider", "divider": {}})
            i += 1
            continue

        todo_m = TODO_RE.match(stripped)
        if todo_m:
            blocks.append(todo_block(todo_m.group(2), todo_m.group(1).lower() == "x"))
            i += 1
            continue

        heading_m = HEADING_RE.match(stripped)
        if heading_m:
            blocks.append(heading_block(heading_m.group(2), len(heading_m.group(1))))
            i += 1
            continue

        bullet_m = BULLET_RE.match(stripped)
        if bullet_m:
            blocks.append(bulleted_block(bullet_m.group(1)))
            i += 1
            continue

        numbered_m = NUMBERED_RE.match(stripped)
        if numbered_m:
            blocks.append(numbered_block(numbered_m.group(1)))
            i += 1
            continue

        quote_m = QUOTE_RE.match(stripped)
        if quote_m:
            blocks.append(quote_block(quote_m.group(1)))
            i += 1
            continue

        if TABLE_ROW_RE.match(stripped) and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1].strip()):
            rows = [parse_table_row(stripped)]
            i += 2
            while i < n and TABLE_ROW_RE.match(lines[i].strip()):
                rows.append(parse_table_row(lines[i].strip()))
                i += 1
            blocks.append(table_block(rows))
            continue

        blocks.append(paragraph_block(stripped))
        i += 1

    return blocks


def original_toggle_block(original_text: str) -> dict:
    return {
        "object": "block",
        "type": "toggle",
        "toggle": {
            "rich_text": [{"type": "text", "text": {"content": "원문"}}],
            "children": [
                {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": c}}]}}
                for c in chunk_text(original_text, RICH_TEXT_CHUNK_SIZE)
            ],
        },
    }


def build_note_blocks(content: str, original: str | None) -> list[dict]:
    blocks = markdown_to_blocks(content)
    if original:
        blocks.append(original_toggle_block(original))
    return blocks


# --- date helpers --------------------------------------------------------


def strip_wrapping(s: str, quotes: bool = False, angle_brackets: bool = False) -> str:
    """Trims surrounding whitespace, then (optionally) one matching pair of
    quote characters or angle brackets some agents wrap values in."""
    s = s.strip()
    if quotes and len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    if angle_brackets and len(s) >= 2 and s[0] == "<" and s[-1] == ">":
        s = s[1:-1].strip()
    return s


def validate_date_str(s) -> bool:
    return isinstance(s, str) and bool(DATE_RE.match(s))


LOOSE_DATE_RE = re.compile(r"^(\d{4})[.\-](\d{1,2})[.\-](\d{1,2})$")


def normalize_loose_date(s: str) -> str | None:
    """Accepts fetch_page's raw date formats (e.g. "2026.10.31" as well as
    "2026-10-31") and normalizes to "YYYY-MM-DD" for a Notion date
    property. Returns None for anything else (e.g. "11월 7일", no year —
    never guessed), so the caller can skip setting the date rather than
    failing the whole save."""
    m = LOOSE_DATE_RE.match(strip_wrapping(s, quotes=True))
    if not m:
        return None
    y, mo, d = (int(g) for g in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def normalize_date_input(date_value) -> tuple[str, str | None]:
    if not isinstance(date_value, str):
        logger.info("date validation failed: type=%s repr=%r", type(date_value).__name__, date_value)
        raise ValueError("날짜 형식이 올바르지 않습니다 (YYYY-MM-DD 또는 YYYY-MM-DD~YYYY-MM-DD)")

    def split_clean(s: str) -> tuple[str, str]:
        a, b = s.split("~", 1)
        return strip_wrapping(a, quotes=True), strip_wrapping(b, quotes=True)

    # Two range-splitting attempts, since wrapping quotes could be around
    # each date individually ('"2027-02-21"~"2027-02-25"') or around the
    # whole range ('"2027-02-21~2027-02-25"') — splitting the raw value
    # first handles the former; splitting the once-unwrapped value handles
    # the latter.
    whole_cleaned = strip_wrapping(date_value, quotes=True)
    candidates = []
    if "~" in date_value:
        candidates.append(split_clean(date_value))
    if "~" in whole_cleaned:
        candidates.append(split_clean(whole_cleaned))

    for start, end in candidates:
        if validate_date_str(start) and validate_date_str(end):
            if end < start:
                raise ValueError("종료 날짜가 시작 날짜보다 빠릅니다")
            return start, end

    if "~" not in whole_cleaned and validate_date_str(whole_cleaned):
        return whole_cleaned, None

    logger.info("date validation failed: type=str repr=%r cleaned=%r", date_value, whole_cleaned)
    raise ValueError("날짜 형식이 올바르지 않습니다 (YYYY-MM-DD 또는 YYYY-MM-DD~YYYY-MM-DD)")


# --- schedule (일정) ---------------------------------------------------------


def fetch_schedule_schema(token: str, db_id: str) -> dict:
    return notion_request(token, "GET", f"/databases/{db_id}")


def get_schedule_select_options(schema: dict) -> list[str]:
    prop = schema.get("properties", {}).get(SCHEDULE_PROP_CATEGORY, {})
    if prop.get("type") != "select":
        raise ConfigError(f"'{SCHEDULE_PROP_CATEGORY}' property is not a select type")
    return [o["name"] for o in prop.get("select", {}).get("options", [])]


def build_schedule_properties(
    title: str, start: str, end: str | None, category: str, memo: str | None, source: str | None,
    cache_key: str | None = None,
) -> dict:
    props = {
        SCHEDULE_PROP_TITLE: {"title": [{"type": "text", "text": {"content": title}}]},
        SCHEDULE_PROP_DATE: {"date": {"start": start, **({"end": end} if end else {})}},
        SCHEDULE_PROP_CATEGORY: {"select": {"name": category}},
    }
    if memo:
        props[SCHEDULE_PROP_MEMO] = {"rich_text": rich_text_from(memo)}
    if source:
        props[SCHEDULE_PROP_SOURCE] = {"url": source}
    if cache_key:
        props[SCHEDULE_PROP_CACHE_KEY] = {"rich_text": rich_text_from(cache_key)}
    return props


def find_existing_schedule_row(
    token: str, db_id: str, title: str, start: str, end: str | None, cache_key: str | None
) -> dict | None:
    """Duplicate check for a new 일정 row: if cache_key is given, an exact
    match on 보관함 키 is authoritative. Otherwise, same title + same date
    (start and end) counts as "already saved"."""
    if cache_key:
        payload = {"filter": {"property": SCHEDULE_PROP_CACHE_KEY, "rich_text": {"equals": cache_key}}, "page_size": 1}
        result = notion_request(token, "POST", f"/databases/{db_id}/query", payload)
        results = result.get("results", [])
        return results[0] if results else None

    payload = {"filter": {"property": SCHEDULE_PROP_TITLE, "title": {"equals": title}}}
    for page in paginate(token, "POST", f"/databases/{db_id}/query", payload):
        date_prop = page.get("properties", {}).get(SCHEDULE_PROP_DATE, {}).get("date") or {}
        if date_prop.get("start") == start and date_prop.get("end") == end:
            return page
    return None


def save_schedule_create(token: str, db_id: str, title, date_value, category, memo, source, cache_key=None) -> dict:
    if not isinstance(title, str) or not title.strip():
        return save_fail("title 값이 올바르지 않습니다")
    try:
        start, end = normalize_date_input(date_value)
    except ValueError as e:
        return save_fail(str(e))
    if not isinstance(category, str) or not category.strip():
        return save_fail("category 값이 올바르지 않습니다")
    if memo is not None and not isinstance(memo, str):
        return save_fail("memo 값이 올바르지 않습니다")
    if source is not None and not isinstance(source, str):
        return save_fail("source 값이 올바르지 않습니다")
    if source is not None:
        source = strip_wrapping(source, angle_brackets=True)
    if cache_key is not None and not isinstance(cache_key, str):
        return save_fail("cache_key 값이 올바르지 않습니다")

    try:
        schema = fetch_schedule_schema(token, db_id)
        allowed = get_schedule_select_options(schema)
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))
    except ConfigError as e:
        logger.error("schema error: %s", e)
        return save_fail("서버 설정 오류")

    if category not in allowed:
        return save_fail(f"허용되지 않는 구분 (가능한 값: {', '.join(allowed)})")

    try:
        existing = find_existing_schedule_row(token, db_id, title, start, end, cache_key)
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    if existing:
        logger.info("schedule record already exists, not creating a duplicate")
        return {
            "success": False,
            "already_exists": True,
            "message": "저장 실패: 이미 저장된 일정입니다",
            "record_id": existing.get("id"),
            "page_url": existing.get("url", ""),
        }

    props = build_schedule_properties(title, start, end, category, memo, source, cache_key)
    try:
        result = notion_request(token, "POST", "/pages", {"parent": {"database_id": db_id}, "properties": props})
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    logger.info("schedule record created")
    return {"success": True, "page_url": result.get("url", "")}


def update_schedule(
    token: str, db_id: str, record_id, title, memo, memo_mode, date_value, source, cache_key=None
) -> dict:
    if not isinstance(record_id, str) or not record_id.strip():
        return save_fail("record_id 값이 올바르지 않습니다")

    has_title = title is not None
    has_memo = memo is not None
    has_date = date_value is not None
    has_cache_key = cache_key is not None

    if not (has_title or has_memo or has_date or has_cache_key):
        return save_fail("수정할 필드가 없습니다")

    if has_title and (not isinstance(title, str) or not title.strip()):
        return save_fail("title 값이 올바르지 않습니다")
    if has_memo and not isinstance(memo, str):
        return save_fail("memo 값이 올바르지 않습니다")
    if has_cache_key and not isinstance(cache_key, str):
        return save_fail("cache_key 값이 올바르지 않습니다")

    memo_mode = memo_mode or "replace"
    if memo_mode not in ("replace", "append"):
        return save_fail("memo_mode 값이 올바르지 않습니다 (replace 또는 append)")

    start = end = None
    if has_date:
        if isinstance(source, str):
            source = source.strip()
        if source != DATE_CHANGE_REQUIRED_SOURCE:
            return save_fail("날짜 수정 시 출처 변경 필요")
        try:
            start, end = normalize_date_input(date_value)
        except ValueError as e:
            return save_fail(str(e))

    try:
        page = notion_request(token, "GET", f"/pages/{record_id}")
    except PermissionError:
        return save_fail("해당 일정을 찾을 수 없음")
    except RuntimeError as e:
        return save_fail(str(e))

    parent = page.get("parent", {})
    if parent.get("type") != "database_id" or normalize_id(parent.get("database_id")) != normalize_id(db_id):
        return save_fail("해당 일정을 찾을 수 없음")

    props = page.get("properties", {})
    before_memo = "".join(t.get("plain_text", "") for t in props.get(SCHEDULE_PROP_MEMO, {}).get("rich_text", []))
    before = {
        "title": extract_title(page),
        "memo": before_memo,
        "date": props.get(SCHEDULE_PROP_DATE, {}).get("date"),
        "source": props.get(SCHEDULE_PROP_SOURCE, {}).get("url"),
        "cache_key": plain_rich_text(props, SCHEDULE_PROP_CACHE_KEY),
    }

    patch_props: dict = {}
    after = dict(before)

    if has_title:
        patch_props[SCHEDULE_PROP_TITLE] = {"title": [{"type": "text", "text": {"content": title}}]}
        after["title"] = title

    if has_memo:
        combined = f"{before_memo}\n{memo}" if (memo_mode == "append" and before_memo) else memo
        patch_props[SCHEDULE_PROP_MEMO] = {"rich_text": rich_text_from(combined)}
        after["memo"] = combined

    if has_cache_key:
        patch_props[SCHEDULE_PROP_CACHE_KEY] = {"rich_text": rich_text_from(cache_key)}
        after["cache_key"] = cache_key

    if has_date:
        patch_props[SCHEDULE_PROP_DATE] = {"date": {"start": start, **({"end": end} if end else {})}}
        patch_props[SCHEDULE_PROP_SOURCE] = {"url": source}
        after["date"] = {"start": start, **({"end": end} if end else {})}
        after["source"] = source

    try:
        result = notion_request(token, "PATCH", f"/pages/{record_id}", {"properties": patch_props})
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    logger.info("schedule record updated")
    return {"success": True, "record_id": record_id, "page_url": result.get("url", ""), "before": before, "after": after}


def compute_weekday_and_dday(start: str | None, today) -> tuple[str | None, str | None]:
    if not start:
        return None, None
    try:
        event_date = datetime.fromisoformat(start[:10]).date()
    except ValueError:
        return None, None
    weekday = WEEKDAY_KO[event_date.weekday()]
    diff = (event_date - today).days
    if diff > 0:
        d_day = f"D-{diff}"
    elif diff == 0:
        d_day = "D-DAY"
    else:
        d_day = f"D+{abs(diff)}"
    return weekday, d_day


def list_schedule(token: str, db_id: str) -> dict:
    try:
        raw_rows = paginate(
            token,
            "POST",
            f"/databases/{db_id}/query",
            {"sorts": [{"property": SCHEDULE_PROP_DATE, "direction": "ascending"}]},
        )
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))

    today = datetime.now(KST).date()
    rows = []
    for page in raw_rows:
        props = page.get("properties", {})
        date_prop = props.get(SCHEDULE_PROP_DATE, {}).get("date") or {}
        start = date_prop.get("start")
        end = date_prop.get("end")
        weekday, d_day = compute_weekday_and_dday(start, today)
        rows.append(
            {
                "record_id": page.get("id"),
                "date": {"start": start, **({"end": end} if end else {})},
                "weekday": weekday,
                "d_day": d_day,
                "title": extract_title(page),
                "category": (props.get(SCHEDULE_PROP_CATEGORY, {}).get("select") or {}).get("name"),
                "memo": "".join(t.get("plain_text", "") for t in props.get(SCHEDULE_PROP_MEMO, {}).get("rich_text", [])),
                "source": props.get(SCHEDULE_PROP_SOURCE, {}).get("url"),
                "cache_key": plain_rich_text(props, SCHEDULE_PROP_CACHE_KEY),
                "page_url": page.get("url"),
            }
        )

    result = {"success": True, "기준일": today.isoformat(), "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


# --- schedule cache (보관함) -------------------------------------------------


def plain_rich_text(props: dict, prop_name: str) -> str:
    return "".join(t.get("plain_text", "") for t in props.get(prop_name, {}).get("rich_text", []))


def find_cache_entry(token: str, db_id: str, exam_name: str, row: str, label: str) -> dict | None:
    payload = {
        "filter": {
            "and": [
                {"property": CACHE_PROP_EXAM, "title": {"equals": exam_name}},
                {"property": CACHE_PROP_ROW, "rich_text": {"equals": row}},
                {"property": CACHE_PROP_LABEL, "rich_text": {"equals": label}},
            ]
        },
        "page_size": 1,
    }
    result = notion_request(token, "POST", f"/databases/{db_id}/query", payload)
    results = result.get("results", [])
    return results[0] if results else None


def build_cache_properties(
    exam_name: str, row: str, label: str, start: str | None, end: str | None,
    text: str | None, source: str | None, status: str, last_checked: str,
) -> dict:
    props = {
        CACHE_PROP_EXAM: {"title": [{"type": "text", "text": {"content": exam_name}}]},
        CACHE_PROP_ROW: {"rich_text": rich_text_from(row)},
        CACHE_PROP_LABEL: {"rich_text": rich_text_from(label) if label else []},
        CACHE_PROP_STATUS: {"select": {"name": status}},
        CACHE_PROP_LAST_CHECKED: {"date": {"start": last_checked}},
    }
    if start:
        props[CACHE_PROP_DATE] = {"date": {"start": start, **({"end": end} if end else {})}}
    if text is not None:
        props[CACHE_PROP_TEXT] = {"rich_text": rich_text_from(text)}
    if source is not None:
        props[CACHE_PROP_SOURCE] = {"url": source}
    return props


def save_cache_entry(
    token: str, db_id: str, exam_name, row, label, start, end, text, source, status
) -> dict:
    if not isinstance(exam_name, str) or not exam_name.strip():
        return save_fail("exam_name 값이 올바르지 않습니다")
    if not isinstance(row, str) or not row.strip():
        return save_fail("row 값이 올바르지 않습니다")
    if label is not None and not isinstance(label, str):
        return save_fail("label 값이 올바르지 않습니다")
    label = label or ""

    # fetch_page's dates are literal (e.g. "2026.10.31", or "11월 7일" with
    # no year) — normalize what we can for the Notion date property, and
    # silently leave it unset for anything else rather than fail the save
    # (원문/상태 etc. are still worth recording even without a parsed date).
    if start is not None:
        if not isinstance(start, str):
            return save_fail("start 값이 올바르지 않습니다")
        start = normalize_loose_date(start)
    if end is not None:
        if not isinstance(end, str):
            return save_fail("end 값이 올바르지 않습니다")
        end = normalize_loose_date(end)

    if text is not None and not isinstance(text, str):
        return save_fail("text 값이 올바르지 않습니다")
    if source is not None:
        if not isinstance(source, str):
            return save_fail("source 값이 올바르지 않습니다")
        source = strip_wrapping(source, angle_brackets=True)

    status = status or CACHE_STATUS_OK
    if status not in (CACHE_STATUS_OK, CACHE_STATUS_CHANGED, CACHE_STATUS_FAILED):
        return save_fail(
            f"status 값이 올바르지 않습니다 (가능한 값: {CACHE_STATUS_OK}, {CACHE_STATUS_CHANGED}, {CACHE_STATUS_FAILED})"
        )

    today = datetime.now(KST).date().isoformat()
    props = build_cache_properties(exam_name, row, label, start, end, text, source, status, today)

    try:
        existing = find_cache_entry(token, db_id, exam_name, row, label)
        if existing:
            result = notion_request(token, "PATCH", f"/pages/{existing['id']}", {"properties": props})
            action = "updated"
        else:
            result = notion_request(
                token, "POST", "/pages", {"parent": {"database_id": db_id}, "properties": props}
            )
            action = "created"
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    logger.info("cache entry %s", action)
    return {"success": True, "action": action, "page_url": result.get("url", "")}


def list_cache(token: str, db_id: str, exam_name) -> dict:
    if not isinstance(exam_name, str) or not exam_name.strip():
        return list_fail("exam_name 값이 올바르지 않습니다")

    try:
        raw_rows = paginate(
            token,
            "POST",
            f"/databases/{db_id}/query",
            {"filter": {"property": CACHE_PROP_EXAM, "title": {"equals": exam_name}}},
        )
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))

    rows = []
    for page in raw_rows:
        props = page.get("properties", {})
        date_prop = props.get(CACHE_PROP_DATE, {}).get("date") or {}
        rows.append(
            {
                "exam_name": extract_title(page),
                "row": plain_rich_text(props, CACHE_PROP_ROW),
                "label": plain_rich_text(props, CACHE_PROP_LABEL),
                "date": {"start": date_prop.get("start"), **({"end": date_prop.get("end")} if date_prop.get("end") else {})},
                "text": plain_rich_text(props, CACHE_PROP_TEXT),
                "source": props.get(CACHE_PROP_SOURCE, {}).get("url"),
                "last_checked": (props.get(CACHE_PROP_LAST_CHECKED, {}).get("date") or {}).get("start"),
                "status": (props.get(CACHE_PROP_STATUS, {}).get("select") or {}).get("name"),
                "page_url": page.get("url"),
            }
        )

    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def list_change_log(token: str, db_id: str, mark_read: bool) -> dict:
    try:
        raw_rows = paginate(
            token,
            "POST",
            f"/databases/{db_id}/query",
            {
                "filter": {"property": CHANGELOG_PROP_READ, "checkbox": {"equals": False}},
                "sorts": [{"property": CHANGELOG_PROP_OCCURRED, "direction": "descending"}],
            },
        )
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))

    rows = []
    for page in raw_rows:
        props = page.get("properties", {})
        rows.append(
            {
                "title": extract_title(page),
                "row": plain_rich_text(props, CHANGELOG_PROP_ROW),
                "label": plain_rich_text(props, CHANGELOG_PROP_LABEL),
                "old_date": plain_rich_text(props, CHANGELOG_PROP_OLD_DATE),
                "new_date": plain_rich_text(props, CHANGELOG_PROP_NEW_DATE),
                "occurred_at": (props.get(CHANGELOG_PROP_OCCURRED, {}).get("date") or {}).get("start"),
                "page_url": page.get("url"),
            }
        )

    if mark_read:
        for page in raw_rows:
            try:
                notion_request(
                    token, "PATCH", f"/pages/{page['id']}", {"properties": {CHANGELOG_PROP_READ: {"checkbox": True}}}
                )
            except (PermissionError, RuntimeError):
                logger.warning("failed to mark a change-log entry as read")

    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


# --- notes (노트) path resolution -------------------------------------------


def list_child_pages(token: str, parent_block_id: str) -> list[dict]:
    results = paginate(token, "GET", f"/blocks/{parent_block_id}/children")
    return [b for b in results if b.get("type") == "child_page"]


def create_subpage_container(token: str, parent_id: str, title: str) -> str:
    payload = {
        "parent": {"page_id": parent_id},
        "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}},
    }
    result = notion_request(token, "POST", "/pages", payload)
    return result["id"]


def resolve_page_path(token: str, root_page_id: str, path: list[str], create_missing: bool) -> dict:
    current_id = root_page_id
    for level, name in enumerate(path):
        children = list_child_pages(token, current_id)
        matches = [c for c in children if c.get("child_page", {}).get("title") == name]
        if len(matches) == 1:
            current_id = matches[0]["id"]
            continue
        if len(matches) >= 2:
            return {
                "status": "ambiguous",
                "level": level,
                "name": name,
                "candidates": [
                    {"title": m.get("child_page", {}).get("title"), "page_url": fallback_page_url(m["id"])}
                    for m in matches
                ],
            }
        if create_missing:
            current_id = create_subpage_container(token, current_id, name)
            continue
        return {"status": "missing", "level": level, "name": name}
    return {"status": "ok", "page_id": current_id}


def create_note_page(token: str, parent_id: str, title: str, blocks: list[dict]) -> dict:
    payload = {
        "parent": {"page_id": parent_id},
        "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}},
        "children": blocks,
    }
    return notion_request(token, "POST", "/pages", payload)


def append_blocks_and_get_page(token: str, page_id: str, blocks: list[dict]) -> dict:
    notion_request(token, "PATCH", f"/blocks/{page_id}/children", {"children": blocks})
    return notion_request(token, "GET", f"/pages/{page_id}")


def save_note_record(token: str, root_page_id: str, page_path, page_url, mode, title, content, original, create_missing) -> dict:
    if not isinstance(content, str) or not content.strip():
        return save_fail("content 값이 올바르지 않습니다")
    if len(content) > MAX_TEXT_LENGTH:
        return save_fail(f"content가 {MAX_TEXT_LENGTH}자를 초과했습니다")
    if original is not None:
        if not isinstance(original, str):
            return save_fail("original 값이 올바르지 않습니다")
        if len(original) > MAX_TEXT_LENGTH:
            return save_fail(f"original이 {MAX_TEXT_LENGTH}자를 초과했습니다")

    mode = mode or "new"
    if mode not in ("new", "append"):
        return save_fail("mode 값이 올바르지 않습니다 (new 또는 append)")
    if mode == "new" and (not isinstance(title, str) or not title.strip()):
        return save_fail("title 값이 올바르지 않습니다")

    try:
        if page_url:
            target_id = extract_page_id_from_url(page_url)
            if target_id is None:
                return save_fail("page_url 형식이 올바르지 않습니다")
            resolution = {"status": "ok", "page_id": target_id}
        elif page_path is not None:
            if not isinstance(page_path, list) or not all(isinstance(p, str) for p in page_path):
                return save_fail("page_path 형식이 올바르지 않습니다")
            resolution = resolve_page_path(token, root_page_id, page_path, create_missing=bool(create_missing))
        else:
            return save_fail("page_path 또는 page_url이 필요합니다")
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    if resolution["status"] == "ambiguous":
        return {
            "success": False,
            "need_choice": True,
            "level": resolution["level"],
            "name": resolution["name"],
            "candidates": resolution["candidates"],
        }
    if resolution["status"] == "missing":
        return {"success": False, "missing": True, "level": resolution["level"], "name": resolution["name"]}

    target_page_id = resolution["page_id"]
    blocks = build_note_blocks(content, original)

    try:
        if mode == "new":
            result = create_note_page(token, target_page_id, title, blocks)
        else:
            result = append_blocks_and_get_page(token, target_page_id, blocks)
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    logger.info("note record saved (mode=%s)", mode)
    return {"success": True, "page_url": result.get("url", "")}


def list_notes(token: str) -> dict:
    try:
        me = notion_request(token, "GET", "/users/me")
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))
    bot_id = me.get("id")

    try:
        pages = paginate(token, "POST", "/search", {"filter": {"property": "object", "value": "page"}})
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))

    created_by_bot = [
        p
        for p in pages
        if p.get("created_by", {}).get("id") == bot_id and p.get("parent", {}).get("type") != "database_id"
    ]
    created_by_bot.sort(key=lambda p: p.get("created_time", ""), reverse=True)
    top = created_by_bot[:MAX_NOTE_LIST]

    rows = []
    for page in top:
        parent = page.get("parent", {})
        parent_title = None
        try:
            if parent.get("type") == "page_id":
                parent_title = extract_title(notion_request(token, "GET", f"/pages/{parent['page_id']}"))
        except (PermissionError, RuntimeError):
            parent_title = None

        rows.append(
            {
                "title": extract_title(page),
                "parent_page": parent_title,
                "created_time": page.get("created_time"),
                "page_url": page.get("url"),
            }
        )

    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def list_pages(token: str, root_page_id: str, page_path) -> dict:
    path = page_path if page_path is not None else []
    if not isinstance(path, list) or not all(isinstance(p, str) for p in path):
        return list_fail("page_path 형식이 올바르지 않습니다")

    try:
        resolution = resolve_page_path(token, root_page_id, path, create_missing=False)
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))

    if resolution["status"] == "ambiguous":
        return {
            "success": False,
            "need_choice": True,
            "level": resolution["level"],
            "name": resolution["name"],
            "candidates": resolution["candidates"],
        }
    if resolution["status"] == "missing":
        return list_fail(f"'{resolution['name']}' 경로를 찾을 수 없습니다")

    try:
        children = list_child_pages(token, resolution["page_id"])
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))

    rows = [
        {"title": c.get("child_page", {}).get("title"), "page_url": fallback_page_url(c["id"])} for c in children
    ]
    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "하위 페이지 없음"
    return result


# --- top-level dispatch -------------------------------------------------


def save_record(data: dict) -> dict:
    rtype = data.get("type")

    if rtype == "일정":
        try:
            token = get_notion_token()
            db_id = get_records_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return save_fail("서버 설정 오류")

        action = data.get("action", "create")
        if action == "create":
            return save_schedule_create(
                token,
                db_id,
                title=data.get("title"),
                date_value=data.get("date"),
                category=data.get("category"),
                memo=data.get("memo"),
                source=data.get("source"),
                cache_key=data.get("cache_key"),
            )
        if action == "update":
            return update_schedule(
                token,
                db_id,
                record_id=data.get("record_id"),
                title=data.get("title"),
                memo=data.get("memo"),
                memo_mode=data.get("memo_mode", "replace"),
                date_value=data.get("date"),
                source=data.get("source"),
                cache_key=data.get("cache_key"),
            )
        return save_fail("action 값이 올바르지 않습니다 (create 또는 update)")

    if rtype == "노트":
        try:
            token = get_notion_token()
            root_page_id = get_notes_root_page_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return save_fail("서버 설정 오류")
        return save_note_record(
            token,
            root_page_id,
            page_path=data.get("page_path"),
            page_url=data.get("page_url"),
            mode=data.get("mode", "new"),
            title=data.get("title"),
            content=data.get("content"),
            original=data.get("original"),
            create_missing=data.get("create_missing", False),
        )

    if rtype == "보관함":
        try:
            token = get_notion_token()
            db_id = get_schedule_cache_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return save_fail("서버 설정 오류")
        return save_cache_entry(
            token,
            db_id,
            exam_name=data.get("exam_name"),
            row=data.get("row"),
            label=data.get("label"),
            start=data.get("start"),
            end=data.get("end"),
            text=data.get("text"),
            source=data.get("source"),
            status=data.get("status"),
        )

    return save_fail("type 값이 올바르지 않습니다 (일정, 노트 또는 보관함)")


def list_record(data: dict) -> dict:
    rtype = data.get("type")

    try:
        token = get_notion_token()
    except ConfigError as e:
        logger.error("configuration error: %s", e)
        return list_fail("서버 설정 오류")

    if rtype == "일정":
        try:
            db_id = get_records_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_schedule(token, db_id)

    if rtype == "노트":
        return list_notes(token)

    if rtype == "페이지":
        try:
            root_page_id = get_notes_root_page_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_pages(token, root_page_id, data.get("page_path"))

    if rtype == "보관함":
        try:
            db_id = get_schedule_cache_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_cache(token, db_id, data.get("exam_name"))

    if rtype == "변경 알림":
        try:
            db_id = get_change_log_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_change_log(token, db_id, bool(data.get("mark_read", False)))

    return list_fail("type 값이 올바르지 않습니다 (일정, 노트, 페이지, 보관함, 변경 알림)")


# --- HTTP server --------------------------------------------------------


class RecordHandler(BaseHTTPRequestHandler):
    server_version = "NotionRecordsTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}, None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, "요청 본문이 올바른 JSON이 아닙니다"
        if not isinstance(data, dict):
            return None, "요청 본문 형식이 올바르지 않습니다"
        return data, None

    def do_POST(self) -> None:
        if self.path == "/save_record":
            data, err = self._read_json_body()
            if err:
                self._send_json(400, save_fail(err))
                return
            self._send_json(200, save_record(data))
            return

        if self.path == "/list_record":
            data, err = self._read_json_body()
            if err:
                self._send_json(400, list_fail(err))
                return
            self._send_json(200, list_record(data))
            return

        self._send_json(404, {"success": False, "message": "지원하지 않는 경로입니다"})

    def log_message(self, fmt: str, *args) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    parser = argparse.ArgumentParser(description="notion records tool server")
    parser.add_argument("--serve", action="store_true", help="run the HTTP server")
    args = parser.parse_args()

    if not args.serve:
        parser.print_help()
        return

    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), RecordHandler)
    logger.info("notion records tool server listening on port %s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
