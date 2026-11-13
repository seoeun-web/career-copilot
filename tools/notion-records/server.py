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
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

# ../schedule_cache_store.py — the shared local SQLite store for both 보관함
# and 변경 알림. This tool only reads either (list_record type="보관함"/
# "변경 알림", plus marking 변경 알림 rows read); it has no write path to
# either at all (see that module's docstring, fetch-page/server.py, and
# ../schedule-watch/watch.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import schedule_cache_store as cache_store  # noqa: E402
import notes_ext  # noqa: E402

_nt_spec = importlib.util.spec_from_file_location(
    "notion_templates", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "notion-templates", "notion_templates.py"))
notion_templates = importlib.util.module_from_spec(_nt_spec)
_nt_spec.loader.exec_module(notion_templates)

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
# Only the page reader's multi-source DB fallback uses this; everything else stays on NOTION_VERSION
# (2025-09-03 moved /databases/{id}/query to /data_sources/{id}/query, which the schedule code relies on).
NOTION_VERSION_DATA_SOURCES = "2025-09-03"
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

KST = ZoneInfo("Asia/Seoul")
WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PAGE_ID_TRAIL_RE = re.compile(r"([0-9a-fA-F]{32})$")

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


# --- low-level Notion client -------------------------------------------------


def notion_request(token: str, method: str, path: str, payload: dict | None = None, version: str = NOTION_VERSION) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{NOTION_API_BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": version,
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


def bracket_safe(text):
    """[ ] -> 「 」 in titles this tool returns, so a model putting them in
    a markdown link label ("[[토익] 정리](url)") doesn't break the link.
    Only applied to output; see same_title for matching input back."""
    if not isinstance(text, str):
        return text
    return text.replace("[", "「").replace("]", "」")


def same_title(a, b) -> bool:
    """Title equality that treats 「 」 and [ ] as the same, so a title
    returned through bracket_safe still matches when passed back (e.g. as
    a page_path element)."""
    if not isinstance(a, str) or not isinstance(b, str):
        return a == b
    return bracket_safe(a) == bracket_safe(b)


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


# [이름](URL), http/https only; the label may hold one level of [...] ("[[토익] 후기](url)").
MD_LINK_RE = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\((https?://[^\s)]+)\)")


def link_segments(text: str) -> list[tuple[str, str | None]]:
    """Splits text into (content, url-or-None) runs at each [이름](URL)."""
    out, pos = [], 0
    for m in MD_LINK_RE.finditer(text):
        if m.start() > pos:
            out.append((text[pos : m.start()], None))
        out.append((m.group(1), m.group(2)))
        pos = m.end()
    if pos < len(text) or not out:
        out.append((text[pos:], None))
    return out


def rich_text_with_links(text: str, annotations: dict | None = None) -> list[dict]:
    """Like rich_text_from, but each [이름](URL) becomes a linked run."""
    result = []
    for content, url in link_segments(text):
        for chunk in chunk_text(content, RICH_TEXT_CHUNK_SIZE):
            run = {"type": "text", "text": {"content": chunk, **({"link": {"url": url}} if url else {})}}
            if annotations is not None:
                run["annotations"] = dict(annotations)
            result.append(run)
    return result


def rich_text_to_md(rich: list[dict]) -> str:
    """Plain text with linked runs written back as [이름](URL), so a memo
    read, appended to and saved again keeps its links."""
    out = []
    for t in rich or []:
        text = t.get("plain_text", "")
        href = t.get("href") or ((t.get("text") or {}).get("link") or {}).get("url")
        out.append(f"[{text}]({href})" if href and href != text and re.match(r"https?://", href) else text)
    return "".join(out)


def source_url(source: str) -> str:
    """출처링크 is a Notion url property (no link text): "[이름](URL)" -> URL."""
    m = MD_LINK_RE.fullmatch(source.strip())
    return m.group(2) if m else source


def markdown_to_blocks(md: str) -> list[dict]:
    """Note content markdown -> Notion blocks (notes_ext.convert; :::database items left out)."""
    return notes_ext.blocks_only(notes_ext.convert(md)[0])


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


MAX_CATEGORY_LENGTH = 20


def normalize_category(name: str) -> str:
    """Matching key for a 구분 name: all whitespace removed, case folded. Two names with the same key are
    the same option as far as a user is concerned ("모의고사" / "모의 고사",
    "TOEIC" / "toeic"), so allow_new_category reuses the existing option
    instead of creating a near-duplicate next to it."""
    return re.sub(r"\s+", "", name).casefold()


def resolve_category(category, allowed: list[str], allow_new: bool) -> tuple[str | None, dict | None]:
    """Returns (resolved_name, None) or (None, failure_dict).

    allow_new=False (the default) keeps the old behaviour: only a name
    already in the database's select options is accepted. allow_new=True
    lets a genuinely new name through — trimmed, length-capped, and only
    after confirming it isn't just a whitespace/case variant of an option
    that already exists (which is reused instead)."""
    if not isinstance(category, str) or not category.strip():
        return None, save_fail("category 값이 올바르지 않습니다")
    category = category.strip()

    by_key = {normalize_category(a): a for a in allowed}
    existing = by_key.get(normalize_category(category))
    if existing is not None:
        return existing, None

    if not allow_new:
        fail = save_fail(f"허용되지 않는 구분 (가능한 값: {', '.join(allowed)})")
        fail["allowed_categories"] = allowed
        return None, fail

    if len(category) > MAX_CATEGORY_LENGTH:
        return None, save_fail(f"구분 이름은 {MAX_CATEGORY_LENGTH}자 이내여야 합니다")
    return category, None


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
        props[SCHEDULE_PROP_MEMO] = {"rich_text": rich_text_with_links(memo)}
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


def save_schedule_create(
    token: str, db_id: str, title, date_value, category, memo, source,
    cache_key=None, allow_new_category=False,
) -> dict:
    if not isinstance(title, str) or not title.strip():
        return save_fail("title 값이 올바르지 않습니다")
    try:
        start, end = normalize_date_input(date_value)
    except ValueError as e:
        return save_fail(str(e))
    if not isinstance(allow_new_category, bool):
        return save_fail("allow_new_category 값이 올바르지 않습니다 (true 또는 false)")
    if memo is not None and not isinstance(memo, str):
        return save_fail("memo 값이 올바르지 않습니다")
    if source is not None and not isinstance(source, str):
        return save_fail("source 값이 올바르지 않습니다")
    if source is not None:
        source = source_url(strip_wrapping(source, angle_brackets=True))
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

    # A brand-new option is created by Notion itself when a select value is
    # set by a name the property doesn't have yet — resolve_category only
    # decides whether that is allowed to happen at all.
    category, fail = resolve_category(category, allowed, allow_new_category)
    if fail is not None:
        return fail
    created_category = category not in allowed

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
    response = {"success": True, "page_url": result.get("url", ""), "category": category}
    if created_category:
        response["category_created"] = True
        response["message"] = f"'{category}' 구분을 새로 만들어 저장했습니다"
    return response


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
    if page.get("archived") or page.get("in_trash"):
        return save_fail("해당 일정을 찾을 수 없음 (이미 삭제됨)")

    props = page.get("properties", {})
    before_memo = rich_text_to_md(props.get(SCHEDULE_PROP_MEMO, {}).get("rich_text", []))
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
        patch_props[SCHEDULE_PROP_MEMO] = {"rich_text": rich_text_with_links(combined)}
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


def delete_schedule(token: str, db_id: str, record_id) -> dict:
    """action="delete": archives (Notion's own soft-delete) a 일정 row.
    Only ever touches a page that really is a row of RECORDS_DB_ID — a
    page id from anywhere else gets the same "찾을 수 없음" answer as a
    nonexistent one, so this can't be pointed at an arbitrary Notion page.

    If the row carries a 보관함 키, that property is cleared first: the
    link is cut, but the 보관함 (local SQLite) entry it pointed at is left
    completely untouched — 보관함 is this tool's read-only source of
    scraped official dates (see schedule_cache_store.py), not a mirror of
    what the user chose to keep in Notion."""
    if not isinstance(record_id, str) or not record_id.strip():
        return save_fail("record_id 값이 올바르지 않습니다")

    try:
        page = notion_request(token, "GET", f"/pages/{record_id}")
    except PermissionError:
        return save_fail("해당 일정을 찾을 수 없음")
    except RuntimeError as e:
        return save_fail(str(e))

    parent = page.get("parent", {})
    if parent.get("type") != "database_id" or normalize_id(parent.get("database_id")) != normalize_id(db_id):
        return save_fail("해당 일정을 찾을 수 없음")
    if page.get("archived") or page.get("in_trash"):
        return save_fail("해당 일정을 찾을 수 없음 (이미 삭제됨)")

    props = page.get("properties", {})
    title = extract_title(page)
    date_prop = props.get(SCHEDULE_PROP_DATE, {}).get("date") or {}
    start, end = date_prop.get("start"), date_prop.get("end")
    cache_key = plain_rich_text(props, SCHEDULE_PROP_CACHE_KEY)

    if cache_key:
        try:
            notion_request(
                token, "PATCH", f"/pages/{record_id}",
                {"properties": {SCHEDULE_PROP_CACHE_KEY: {"rich_text": []}}},
            )
        except (PermissionError, RuntimeError) as e:
            logger.warning("보관함 키 해제 실패, 삭제는 계속 진행: %s", e)

    try:
        notion_request(token, "PATCH", f"/pages/{record_id}", {"archived": True})
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    logger.info("schedule record archived")
    result = {
        "success": True,
        "record_id": record_id,
        "deleted": {"title": title, "date": {"start": start, **({"end": end} if end else {})}},
        "message": f"'{title}' 일정을 삭제했습니다. Notion 휴지통에서 30일 안에 복구 가능합니다.",
    }
    if cache_key:
        result["cache_key_unlinked"] = cache_key
        result["message"] += " (보관함 연결은 해제됐고, 보관함 데이터는 그대로 남아 있습니다.)"
    return result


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
                "title": bracket_safe(extract_title(page)),
                "category": (props.get(SCHEDULE_PROP_CATEGORY, {}).get("select") or {}).get("name"),
                "memo": rich_text_to_md(props.get(SCHEDULE_PROP_MEMO, {}).get("rich_text", [])),
                "source": props.get(SCHEDULE_PROP_SOURCE, {}).get("url"),
                "cache_key": plain_rich_text(props, SCHEDULE_PROP_CACHE_KEY),
                "page_url": page.get("url"),
            }
        )

    result = {"success": True, "기준일": today.isoformat(), "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def list_categories(token: str, db_id: str) -> dict:
    """The 구분 select's current options — what save_record type="일정"
    accepts without allow_new_category=true."""
    try:
        schema = fetch_schedule_schema(token, db_id)
        options = get_schedule_select_options(schema)
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))
    except ConfigError as e:
        logger.error("schema error: %s", e)
        return list_fail("서버 설정 오류")

    result = {"success": True, "총건수": len(options), "categories": options}
    if not options:
        result["message"] = "등록된 구분 없음"
    return result


# --- schedule cache (보관함) / change log (변경 알림) ------------------------
#
# Both read-only here — the local SQLite store (schedule_cache_store.py) is
# written only by fetch-page (보관함 auto-save on a verified official event
# with a label) and schedule-watch (보관함 change detection, plus every
# 변경 알림 row), both through that module's own functions. There is no
# save path for either store exposed to the model — "mark read" below is
# the only write this tool ever makes to them, and only to 변경 알림's own
# `read` flag.


def plain_rich_text(props: dict, prop_name: str) -> str:
    return "".join(t.get("plain_text", "") for t in props.get(prop_name, {}).get("rich_text", []))


def list_cache(exam_name) -> dict:
    if not isinstance(exam_name, str) or not exam_name.strip():
        return list_fail("exam_name 값이 올바르지 않습니다")

    db_rows = cache_store.list_cache_entries(exam_name)
    status_by_exam = {st["exam_name"]: st for st in cache_store.list_exam_status()}
    rows = [
        {
            "exam_name": r["exam_name"],
            "group": r["group"],
            "group_hint": r["group_hint"],
            "row": r["row"],
            "label": r["label"],
            "date": {"start": r["start"], **({"end": r["end"]} if r["end"] else {})},
            "year_known": r["year_known"],
            "text": r["text"],
            "source": r["source"],
            "last_checked": r["last_checked"],
            "status": r["status"],
            "complete": (status_by_exam.get(r["exam_name"]) or {}).get("complete"),
        }
        for r in db_rows
    ]
    # Per exam: did fetch-page's last check find a complete schedule page?
    # null = never checked since this flag existed.
    exams = sorted({r["exam_name"] for r in db_rows})
    exam_status = [
        {
            "exam_name": name,
            "complete": (status_by_exam.get(name) or {}).get("complete"),
            "final_url": (status_by_exam.get(name) or {}).get("final_url"),
            "checked_at": (status_by_exam.get(name) or {}).get("checked_at"),
        }
        for name in exams
    ]

    result = {"success": True, "총건수": len(rows), "exam_status": exam_status, "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def list_change_log(mark_read: bool) -> dict:
    """Unread 변경 알림 rows, newest first — same request/response shape as
    the old Notion-backed version (minus page_url, which no longer applies
    now that these aren't Notion pages), so the Dify schema/prompt built
    against it doesn't need to change. mark_read marks every row *this
    call returned* as read, same as before."""
    db_rows = cache_store.list_unread_change_log()
    rows = [
        {
            "title": bracket_safe(r["title"]),
            "row": r["row"],
            "label": r["label"],
            "old_date": r["old_text"] or "",
            "new_date": r["new_text"] or "",
            "occurred_at": r["occurred_at"],
        }
        for r in db_rows
    ]

    if mark_read and db_rows:
        try:
            cache_store.mark_change_log_read([r["id"] for r in db_rows])
        except Exception:
            logger.warning("failed to mark change-log entries as read")

    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def list_learned_routes_response() -> dict:
    """Every 학습된 경로 row — fetch-page's own shortcut table, keyed by
    exam_name (see schedule_cache_store's own docstring for why exam_name
    and not domain). Read-only here, no save path: fetch-page/schedule-watch
    are the only writers."""
    db_rows = cache_store.list_learned_routes()
    rows = [
        {
            "exam_name": r["exam_name"],
            "url": r["url"],
            "method": r["method"],
            "last_success": r["last_success"],
            "fail_count": r["fail_count"],
        }
        for r in db_rows
    ]
    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def _rows_response(rows: list[dict]) -> dict:
    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "저장된 기록 없음"
    return result


def list_official_candidates_response() -> dict:
    """fetch-page's 공식 후보 and registered/revoked domains — read-only.
    The allowlist changes only through approve_domain.py (shell, or its
    daily --auto run); there is no write path here."""
    def split(x):
        return [r for r in (x or "").split("; ") if r]

    return _rows_response([
        {"domain": r["domain"], "exam_name": r["exam_name"], "score": r["score"], "reasons": split(r["reasons"]),
         "success_days": r["success_days"], "last_success_day": r["last_success_day"],
         "consecutive_failures": r["consecutive_failures"],
         "상태": "해제됨" if r["revoked_at"] else ("등록됨" if r["approved_at"] else "후보"),
         "source": r["source"], "registered_at": r["approved_at"], "registered_reasons": split(r["approve_reasons"]),
         "revoked_at": r["revoked_at"], "revoke_reason": r["revoke_reason"]}
        for r in cache_store.list_official_candidates(include_all=True)
    ])


def list_fetch_failures_response() -> dict:
    return _rows_response([
        {"exam_name": r["exam_name"], "start_url": r["start_url"], "final_url": r["final_url"],
         "cause": r["cause"], "count": r["count"], "last_seen": r["last_seen"],
         "resolved_at": r["resolved_at"], "sites_yaml_후보": r["resolved_at"] is not None}
        for r in cache_store.list_fetch_failures()
    ])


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
        matches = [c for c in children if same_title(c.get("child_page", {}).get("title"), name)]
        if len(matches) == 1:
            current_id = matches[0]["id"]
            continue
        if len(matches) >= 2:
            return {
                "status": "ambiguous",
                "level": level,
                "name": name,
                "candidates": [
                    {"title": bracket_safe(m.get("child_page", {}).get("title")), "page_url": fallback_page_url(m["id"])}
                    for m in matches
                ],
            }
        if create_missing:
            current_id = create_subpage_container(token, current_id, name)
            continue
        return {"status": "missing", "level": level, "name": name}
    return {"status": "ok", "page_id": current_id}


def resolve_note_target(token: str, root_page_id: str, page_path, page_url, create_missing=False, fail=save_fail):
    """page_url or page_path -> (page_id, None), or (None, response) for a failure / need_choice / missing."""
    try:
        if page_url:
            target_id = extract_page_id_from_url(page_url)
            if target_id is None:
                return None, fail("page_url 형식이 올바르지 않습니다")
            return target_id, None
        if page_path is None:
            return None, fail("page_path 또는 page_url이 필요합니다")
        if not isinstance(page_path, list) or not all(isinstance(p, str) for p in page_path):
            return None, fail("page_path 형식이 올바르지 않습니다")
        resolution = resolve_page_path(token, root_page_id, page_path, create_missing=bool(create_missing))
    except PermissionError:
        return None, fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return None, fail(str(e))
    if resolution["status"] == "ambiguous":
        return None, {"success": False, "need_choice": True, "level": resolution["level"],
                      "name": resolution["name"], "candidates": resolution["candidates"]}
    if resolution["status"] == "missing":
        return None, {"success": False, "missing": True, "level": resolution["level"], "name": resolution["name"]}
    return resolution["page_id"], None


def save_note_record(token: str, root_page_id: str, page_path, page_url, mode, title, content, original, create_missing) -> dict:
    """content 마크다운을 블록으로 바꿔 새 하위 페이지(new) 또는 페이지 끝(append)에 저장.
    original은 받기만 하고 저장하지 않는다 (예전 Dify 프롬프트 호환; "원문" 토글은 더 만들지 않음)."""
    if not isinstance(content, str) or not content.strip():
        return save_fail("content 값이 올바르지 않습니다")
    if len(content) > MAX_TEXT_LENGTH:
        return save_fail(f"content가 {MAX_TEXT_LENGTH}자를 초과했습니다")
    if original is not None and not isinstance(original, str):
        return save_fail("original 값이 올바르지 않습니다")

    mode = mode or "new"
    if mode not in ("new", "append"):
        return save_fail("mode 값이 올바르지 않습니다 (new 또는 append)")
    if mode == "new" and (not isinstance(title, str) or not title.strip()):
        return save_fail("title 값이 올바르지 않습니다")

    target_page_id, failed = resolve_note_target(token, root_page_id, page_path, page_url, create_missing)
    if failed:
        return failed
    items, warnings = notes_ext.convert(content)

    try:
        if mode == "new":
            page = notion_request(token, "POST", "/pages", {
                "parent": {"page_id": target_page_id},
                "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}}})
        else:
            page = notion_request(token, "GET", f"/pages/{target_page_id}")
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))

    w = notes_ext.write(notion_request, token, page["id"], items)
    out = {"success": "error" not in w, "page_url": page.get("url") or fallback_page_url(page["id"])}
    if "error" in w:  # part of the content may already be on the page
        out.update(message=f"저장 실패: {w['error']}", saved_blocks=w["saved_blocks"], total_blocks=w["total_blocks"])
    for key in ("databases", "manual_steps"):
        if w[key]:
            out[key] = w[key]
    if warnings:
        out["warnings"] = warnings
    logger.info("note record saved (mode=%s, blocks=%s/%s)", mode, w["saved_blocks"], w["total_blocks"])
    return out


NOTE_ACTIONS = ("delete_blocks", "update_block", "remove_original", "add_row", "update_row", "from_template")


def note_action(token: str, root_page_id: str, data: dict) -> dict:
    """save_record type="노트" with action: 부분 수정·삭제, DB 행, 템플릿. 대상은 page_url/page_path."""
    action = data.get("action")
    if action == "from_template":
        parent_id, failed = resolve_note_target(token, root_page_id, data.get("page_path"), data.get("page_url"),
                                                data.get("create_missing", False))
        if failed:
            return failed
        inputs = data.get("inputs") or {}
        if not isinstance(inputs, dict):
            return save_fail("inputs는 {필드 이름: 값} 객체여야 합니다")
        try:
            r = notion_templates.create(token, data.get("template_id"), inputs, parent_id)
        except notion_templates.InputError as e:
            return save_fail(str(e))
        except notion_templates.NotionError as e:
            return save_fail(f"Notion API 오류 (status={e.status})")
        return {"success": True, "action": action, "page_url": r["page_url"],
                "databases": [{"key": k, "title": d["title"], "database_id": d["database_id"]} for k, d in r["databases"].items()],
                **({"manual_steps": r["manual_steps"]} if r["manual_steps"] else {})}

    page_id, failed = resolve_note_target(token, root_page_id, data.get("page_path"), data.get("page_url"))
    if failed:
        return failed
    try:
        if action == "delete_blocks":
            r = notes_ext.delete_blocks(notion_request, token, page_id, data.get("block_ids"))
        elif action == "update_block":
            r = notes_ext.update_block(notion_request, token, page_id, data.get("block_id"), data.get("text"), data.get("checked"))
        elif action == "remove_original":
            r = notes_ext.remove_original(notion_request, paginate, token, page_id)
            if r.get("not_found"):
                return {"success": False, "not_found": True, "message": "이 페이지에 \"원문\" 토글이 없습니다"}
        elif action == "add_row":
            r = notes_ext.add_row(notion_request, token, page_id, data.get("database_id"), data.get("values"))
        else:
            r = notes_ext.update_row(notion_request, token, page_id, data.get("row_id"), data.get("values"))
    except notes_ext.EditError as e:
        return {**save_fail(e.message), **e.extra}
    except PermissionError:
        return save_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return save_fail(str(e))
    logger.info("note action %s done", action)
    return {"success": True, "action": action, **r}


def read_note_blocks(token: str, root_page_id: str, page_path, page_url) -> dict:
    """list_record type="노트 내용": 블록 목록 (block_id/row_id는 save_record 노트 action에 그대로 쓴다)."""
    page_id, failed = resolve_note_target(token, root_page_id, page_path, page_url, fail=list_fail)
    if failed:
        return failed
    try:
        blocks = notes_ext.read_page(notion_request, paginate, token, page_id)
    except PermissionError:
        return list_fail("접근 권한이 없습니다")
    except RuntimeError as e:
        return list_fail(str(e))
    return {"success": True, "page_id": page_id, "총건수": len(blocks), "blocks": blocks}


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
                "title": bracket_safe(extract_title(page)),
                "parent_page": bracket_safe(parent_title),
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
        {"title": bracket_safe(c.get("child_page", {}).get("title")), "page_url": fallback_page_url(c["id"])}
        for c in children
    ]
    result = {"success": True, "총건수": len(rows), "rows": rows}
    if not rows:
        result["message"] = "하위 페이지 없음"
    return result


# --- page reader for the 8080 page (GET /page, not in the Dify schema) -------

PAGE_MAX_BLOCKS = 400  # stop reading a huge page; the rest is linked
_MD_PREFIX = {"heading_1": "## ", "heading_2": "### ", "heading_3": "#### ", "bulleted_list_item": "- ",
              "to_do": "- ", "quote": "> ", "callout": "> "}


DB_MAX_ROWS = 20
DB_MAX_COLS = 6


def prop_text(p: dict) -> str:
    """One Notion property value as short display text."""
    t = p.get("type")
    v = p.get(t)
    if t in ("title", "rich_text"):
        return rich_text_to_md(v or [])
    if t in ("select", "status"):
        return (v or {}).get("name", "")
    if t == "multi_select":
        return ", ".join(o.get("name", "") for o in v or [])
    if t == "checkbox":
        return "☑" if v else "☐"
    if t == "date":
        if not v:
            return ""
        return v.get("start", "") + (" ~ " + v["end"] if v.get("end") else "")
    if t == "people":
        return ", ".join(x.get("name") or "" for x in v or [])
    if t == "files":
        return ", ".join(x.get("name") or "" for x in v or [])
    if t == "relation":
        return f"{len(v or [])}개 연결" if v else ""
    if t == "formula":
        f = v or {}
        return prop_text({"type": f.get("type"), f.get("type"): f.get(f.get("type"))}) if f.get("type") in ("date", "checkbox") else str(f.get(f.get("type")) if f.get(f.get("type")) is not None else "")
    if t == "rollup":
        r = v or {}
        return f"{len(r.get('array') or [])}개" if r.get("type") == "array" else str(r.get(r.get("type")) or "")
    if t == "unique_id":
        return f"{(v or {}).get('prefix') or ''}{(v or {}).get('number') or ''}"
    if t in ("created_time", "last_edited_time"):
        return (v or "")[:10]
    if t in ("created_by", "last_edited_by"):
        return (v or {}).get("name") or ""
    return "" if v is None else str(v)


def _rows_to_table(rows: list[dict], has_more: bool) -> list[str]:
    if not rows:
        return ["(행이 없어요)"]
    props = rows[0].get("properties", {})
    cols = sorted(props, key=lambda k: props[k].get("type") != "title")[:DB_MAX_COLS]
    cell = lambda x: x.replace("|", "/").replace("\n", " ").strip()  # noqa: E731
    lines = ["| " + " | ".join(cell(c) for c in cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(cell(prop_text(row["properties"].get(c, {}))) for c in cols) + " |" for row in rows]
    if has_more:
        lines.append(f"(앞의 {DB_MAX_ROWS}행만 보여요. 나머지는 Notion에서 확인)")
    return lines


def db_to_md(token: str, db_id: str, title: str) -> str:
    """A child database's first rows as a markdown table (title column first, at most DB_MAX_COLS columns).
    A multi-source database (400 on the old query endpoint) is read per data source with the newer API."""
    head = f"**데이터베이스: {bracket_safe(title)}**"
    try:
        r = notion_request(token, "POST", f"/databases/{db_id}/query", {"page_size": DB_MAX_ROWS})
        body = _rows_to_table(r.get("results") or [], bool(r.get("has_more")))
    except PermissionError:
        return head + " (이 DB에 Notion 통합이 연결되어 있지 않아 읽지 못했어요)"
    except RuntimeError:
        try:
            sources = notion_request(token, "GET", f"/databases/{db_id}", version=NOTION_VERSION_DATA_SOURCES).get("data_sources") or []
            body = []
            for src in sources:
                q = notion_request(token, "POST", f"/data_sources/{src['id']}/query", {"page_size": DB_MAX_ROWS},
                                   version=NOTION_VERSION_DATA_SOURCES)
                if len(sources) > 1:
                    body += ["", f"데이터 소스: {bracket_safe(src.get('name') or '이름 없음')}", ""]
                body += _rows_to_table(q.get("results") or [], bool(q.get("has_more")))
            if not sources:
                body = ["(데이터 소스가 없어요)"]
        except (PermissionError, RuntimeError):
            return head + " (이 DB를 읽지 못했어요. Notion에서 열어 보세요)"
    lines = [head, ""] + body
    return "\n".join(lines + [""])  # blank line so the next block isn't read as a table row


def _page_title(page: dict) -> str:
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in prop.get("title", []))
    return ""


_FILE_LABEL = {"file": "파일", "pdf": "PDF", "video": "동영상", "audio": "오디오"}


def _file_url(body: dict) -> str:
    """URL of an image/file block, whether uploaded to Notion ("file") or linked ("external"); https only."""
    url = (body.get(body.get("type") or "") or {}).get("url") or ""
    return url if url.startswith("https://") else ""


def _url_name(url: str) -> str:
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]) if url else ""


def blocks_to_md(token: str, block_id: str, depth: int = 0, budget: list | None = None) -> list[str]:
    """Readable markdown for a page body: headings, lists, to-dos, quotes, code, tables,
    toggles (children indented), sub-pages by title. Nested children are read 2 levels deep."""
    budget = budget if budget is not None else [PAGE_MAX_BLOCKS]
    out: list[str] = []
    pad = "  " * depth
    n = 0
    for b in paginate(token, "GET", f"/blocks/{block_id}/children"):
        if budget[0] <= 0:
            out.append(pad + "- …(이후 내용은 Notion에서 확인)")
            break
        budget[0] -= 1
        t = b.get("type", "")
        body = b.get(t, {}) or {}
        text = rich_text_to_md(body.get("rich_text", []))
        if t == "numbered_list_item":
            n += 1
            line = f"{pad}{n}. {text}"
        else:
            n = 0
            if t == "to_do":
                line = f"{pad}- {'☑' if body.get('checked') else '☐'} {text}"
            elif t in _MD_PREFIX:
                line = (pad if t.endswith("list_item") or t in ("quote", "callout") else "") + _MD_PREFIX[t] + text
            elif t == "toggle":
                line = f"{pad}- **{text}**"
            elif t == "code":
                line = "```\n" + "".join(x.get("plain_text", "") for x in body.get("rich_text", [])) + "\n```"
            elif t == "divider":
                line = "---"
            elif t == "child_page":
                line = f"{pad}- 하위 페이지: **{bracket_safe(body.get('title', ''))}**"
            elif t == "child_database":
                line = db_to_md(token, b["id"], body.get("title", ""))
            elif t == "table":
                rows = paginate(token, "GET", f"/blocks/{b['id']}/children")
                cells = [[rich_text_to_md(c).replace("|", "/") for c in (r.get("table_row") or {}).get("cells", [])] for r in rows]
                if cells:
                    line = "\n".join(["| " + " | ".join(cells[0]) + " |", "|" + "---|" * len(cells[0])]
                                     + ["| " + " | ".join(c) + " |" for c in cells[1:]])
                else:
                    line = ""
            elif t == "image":
                # shortcut: Notion-hosted URLs are signed and expire in ~1 h; reopening the page fetches fresh ones
                url, cap = _file_url(body), rich_text_to_md(body.get("caption") or [])
                line = f"{pad}![{cap or '이미지'}]({url})" if url else f"{pad}- 이미지 (주소 없음)"
            elif t in _FILE_LABEL:
                url = _file_url(body)
                name = body.get("name") or rich_text_to_md(body.get("caption") or []) or _url_name(url) or _FILE_LABEL[t]
                line = f"{pad}- {_FILE_LABEL[t]}: [{name}]({url})" if url else f"{pad}- {_FILE_LABEL[t]} (첨부 없음)"
            elif t in ("bookmark", "embed", "link_preview"):
                url = body.get("url", "")
                line = f"{pad}- {url}" if url else ""
            else:  # paragraph and anything unknown with text
                line = pad + text if text else ""
        out.append(line)
        if b.get("has_children") and t not in ("child_page", "child_database", "table") and depth < 2:
            out.extend(blocks_to_md(token, b["id"], depth + 1, budget))
    return out


def read_page(title: str) -> tuple[int, dict]:
    """Finds the page whose title matches (「」/[] treated alike) among pages shared with the
    integration and returns its body as markdown."""
    title = (title or "").strip()
    if not title or len(title) > 200:
        return 400, {"success": False, "message": "title 값이 올바르지 않습니다"}
    try:
        token = get_notion_token()
    except ConfigError:
        return 500, {"success": False, "message": "서버 설정 오류"}
    want = title.replace("「", "[").replace("」", "]")
    try:
        found = paginate(token, "POST", "/search", {"query": want, "filter": {"property": "object", "value": "page"}})
        page = next((p for p in found if _page_title(p).strip() == want), None)
        if page is None:
            return 404, {"success": False, "message": "해당 제목의 Notion 페이지를 찾지 못했습니다"}
        md = "\n".join(blocks_to_md(token, page["id"])).strip()
    except PermissionError:
        return 403, {"success": False, "message": "Notion 접근 권한이 없습니다"}
    except RuntimeError as e:
        return 502, {"success": False, "message": f"조회 실패: {e}"}
    return 200, {"success": True, "title": bracket_safe(_page_title(page)), "url": page.get("url") or fallback_page_url(page["id"]),
                 "last_edited": page.get("last_edited_time"), "markdown": md or "(내용이 비어 있는 페이지입니다)"}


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
                allow_new_category=data.get("allow_new_category", False),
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
        if action == "delete":
            return delete_schedule(token, db_id, record_id=data.get("record_id"))
        return save_fail("action 값이 올바르지 않습니다 (create, update 또는 delete)")

    if rtype == "노트":
        try:
            token = get_notion_token()
            root_page_id = get_notes_root_page_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return save_fail("서버 설정 오류")
        if data.get("action") not in (None, "", "create"):  # "create" = plain save (agents copy 일정's default)
            if data["action"] not in NOTE_ACTIONS:
                return save_fail(f"노트 action 값이 올바르지 않습니다 ({', '.join(NOTE_ACTIONS)}; 생략하면 저장)")
            return note_action(token, root_page_id, data)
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

    return save_fail("type 값이 올바르지 않습니다 (일정 또는 노트)")


def list_record(data: dict) -> dict:
    rtype = data.get("type")

    if rtype == "일정":
        try:
            token = get_notion_token()
            db_id = get_records_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_schedule(token, db_id)

    if rtype == "노트":
        try:
            token = get_notion_token()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_notes(token)

    if rtype == "페이지":
        try:
            token = get_notion_token()
            root_page_id = get_notes_root_page_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_pages(token, root_page_id, data.get("page_path"))

    if rtype == "노트 내용":
        try:
            token = get_notion_token()
            root_page_id = get_notes_root_page_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return read_note_blocks(token, root_page_id, data.get("page_path"), data.get("page_url"))

    if rtype == "템플릿":
        return {"success": True, "총건수": len(notion_templates.list_templates()), "rows": notion_templates.list_templates()}

    if rtype == "구분":
        try:
            token = get_notion_token()
            db_id = get_records_db_id()
        except ConfigError as e:
            logger.error("configuration error: %s", e)
            return list_fail("서버 설정 오류")
        return list_categories(token, db_id)

    if rtype == "보관함":
        return list_cache(data.get("exam_name"))

    if rtype == "변경 알림":
        return list_change_log(bool(data.get("mark_read", False)))

    if rtype == "학습 경로":
        return list_learned_routes_response()

    if rtype == "공식 후보":
        return list_official_candidates_response()

    if rtype == "실패 사례":
        return list_fetch_failures_response()

    return list_fail("type 값이 올바르지 않습니다 (일정, 노트, 노트 내용, 템플릿, 페이지, 구분, 보관함, 변경 알림, 학습 경로, 공식 후보, 실패 사례)")


# --- HTTP server --------------------------------------------------------


# Weekly 점검 reports (fetch-page/weekly_report.py), served read-only to
# index.html's 작업 보고서 panel — not part of the Dify tool schema.
REPORTS_DIR = os.environ.get(
    "REPORTS_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "reports"))
REPORT_CORS_ORIGINS = {"http://localhost:8080", "http://127.0.0.1:8080"}

# --- 8080 첫 화면 (tools/home/home.py writes data/home.json) ------------------
# Read-only GET /home plus two POSTs for the page itself; not part of the
# Dify tool schema (openapi.yaml). POSTs need an allowed Origin.
_home_spec = importlib.util.spec_from_file_location(
    "home_dashboard", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "home", "home.py"))
home_mod = importlib.util.module_from_spec(_home_spec)
_home_spec.loader.exec_module(home_mod)
HOME_REFRESH_LIMIT = 3
HOME_REFRESH_TIMEOUT_S = 240
_home_refresh_lock = threading.Lock()


def _home_refresh_path() -> str:
    return os.path.join(home_mod.DATA_DIR, "home_refresh.json")


def home_refresh_left() -> int:
    try:
        with open(_home_refresh_path(), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    used = st.get("count", 0) if st.get("date") == datetime.now(KST).date().isoformat() else 0
    return max(0, HOME_REFRESH_LIMIT - int(used))


def home_payload() -> tuple[int, dict]:
    interests = home_mod.load_interests()
    base = {"refresh_left": home_refresh_left(), "refresh_limit": HOME_REFRESH_LIMIT,
            "interests": {**interests, "effective": home_mod.effective_interests(interests)}}
    try:
        with open(home_mod.HOME_PATH, encoding="utf-8") as f:
            home = json.load(f)
    except FileNotFoundError:
        return 404, {"success": False, "message": "아직 생성된 대시보드가 없습니다", **base}
    except (OSError, ValueError):
        return 500, {"success": False, "message": "대시보드 파일을 읽지 못했습니다", **base}
    return 200, {"success": True, "home": home, **base}


def home_set_interest(data: dict) -> tuple[int, dict]:
    try:
        d = home_mod.apply_interest_action(home_mod.load_interests(), data.get("action"), data.get("name"))
    except ValueError as e:
        return 400, {"success": False, "message": str(e)}
    home_mod.save_interests(d)
    return 200, {"success": True, "interests": {**d, "effective": home_mod.effective_interests(d)}}


def home_refresh() -> tuple[int, dict]:
    """Runs `home.py build` (at most HOME_REFRESH_LIMIT a KST day, one at a time)."""
    if not _home_refresh_lock.acquire(blocking=False):
        return 409, {"success": False, "message": "이미 새로고침 중입니다"}
    try:
        if home_refresh_left() <= 0:
            return 429, {"success": False, "message": f"새로고침은 하루 {HOME_REFRESH_LIMIT}회까지입니다"}
        today = datetime.now(KST).date().isoformat()
        used = HOME_REFRESH_LIMIT - home_refresh_left()
        home_mod.write_600(_home_refresh_path(), {"date": today, "count": used + 1})  # an attempt counts
        try:
            proc = subprocess.run([sys.executable, home_mod.__file__, "build"], capture_output=True, text=True,
                                  timeout=HOME_REFRESH_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return 504, {"success": False, "message": "대시보드 생성 시간이 초과됐습니다"}
        if proc.returncode != 0:
            logger.warning("home build failed: %s", proc.stderr[-500:])
            return 500, {"success": False, "message": "대시보드를 만들지 못했습니다"}
        return home_payload()
    finally:
        _home_refresh_lock.release()
REPORT_DATE_RE = re.compile(r"^/reports/(\d{4}-\d{2}-\d{2})$")


def list_reports() -> dict:
    """Newest first: date + one-line summary of every weekly-*.json."""
    out = []
    try:
        names = sorted((n for n in os.listdir(REPORTS_DIR) if re.fullmatch(r"weekly-\d{4}-\d{2}-\d{2}\.json", n)),
                       reverse=True)
    except OSError:
        names = []
    for n in names:
        try:
            with open(os.path.join(REPORTS_DIR, n), encoding="utf-8") as f:
                summary = json.load(f).get("summary", "")
        except (OSError, ValueError):
            continue
        out.append({"date": n[len("weekly-"):-len(".json")], "summary": summary})
    return {"success": True, "reports": out}


def read_report(day: str) -> dict | None:
    """day is already YYYY-MM-DD (REPORT_DATE_RE), so the path can't escape REPORTS_DIR."""
    base = os.path.join(REPORTS_DIR, f"weekly-{day}")
    try:
        with open(base + ".json", encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        with open(base + ".md", encoding="utf-8") as f:
            markdown = f.read()
    except OSError:
        markdown = ""
    return {"success": True, "report": report, "markdown": markdown}


class RecordHandler(BaseHTTPRequestHandler):
    server_version = "NotionRecordsTool/1.0"

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin in REPORT_CORS_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Vary", "Origin")

    def _send_report_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/reports":
            self._send_report_json(200, list_reports())
            return
        if path == "/home":
            self._send_report_json(*home_payload())
            return
        if path == "/page":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            self._send_report_json(*read_page((q.get("title") or [""])[0]))
            return
        m = REPORT_DATE_RE.match(path)
        if m:
            r = read_report(m.group(1))
            if r is None:
                self._send_report_json(404, {"success": False, "message": "보고서가 없습니다"})
            else:
                self._send_report_json(200, r)
            return
        self._send_report_json(404, {"success": False, "message": "지원하지 않는 경로입니다"})

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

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

    def _home_post(self, path: str) -> None:
        # Only the 8080 page may change interests or spend a refresh.
        if self.headers.get("Origin") not in REPORT_CORS_ORIGINS:
            self._send_report_json(403, {"success": False, "message": "허용되지 않은 출처입니다"})
            return
        if path == "/home/refresh":
            self._send_report_json(*home_refresh())
            return
        data, err = self._read_json_body()
        if err:
            self._send_report_json(400, {"success": False, "message": err})
            return
        self._send_report_json(*home_set_interest(data))

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path in ("/home/interests", "/home/refresh"):
            self._home_post(path)
            return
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
