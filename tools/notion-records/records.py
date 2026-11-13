"""Notion reads for the 일정 DB and bot-created notes (list_record type="일정"/"노트").

Split out of server.py so home/home.py can import these without loading the
HTTP server (which in turn loads home.py). server.py re-exports every name.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from notion_client import ConfigError, notion_request, paginate  # noqa: E402,F401  (paginate/token helpers: home.py reads them here)
from notion_client import extract_page_id_from_url, get_notion_token  # noqa: E402,F401

logger = logging.getLogger("notion_records")

MAX_NOTE_LIST = 20
SCHEDULE_PROP_TITLE = "제목"
SCHEDULE_PROP_DATE = "날짜"
SCHEDULE_PROP_CATEGORY = "구분"
SCHEDULE_PROP_MEMO = "메모"
SCHEDULE_PROP_SOURCE = "출처링크"
SCHEDULE_PROP_CACHE_KEY = "보관함 키"
KST = ZoneInfo("Asia/Seoul")
WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]


def get_records_db_id() -> str:
    db_id = os.environ.get("RECORDS_DB_ID")
    if not db_id:
        raise ConfigError("RECORDS_DB_ID environment variable is not set")
    return db_id


def bracket_safe(text):
    """[ ] -> 「 」 in titles this tool returns, so a model putting them in
    a markdown link label ("[[토익] 정리](url)") doesn't break the link.
    Only applied to output; see same_title for matching input back."""
    if not isinstance(text, str):
        return text
    return text.replace("[", "「").replace("]", "」")


def extract_title(page: dict) -> str:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in prop.get("title", []))
    return ""


def list_fail(reason: str) -> dict:
    return {"success": False, "message": f"조회 실패: {reason}"}


def rich_text_to_md(rich: list[dict]) -> str:
    """Plain text with linked runs written back as [이름](URL), so a memo
    read, appended to and saved again keeps its links."""
    out = []
    for t in rich or []:
        text = t.get("plain_text", "")
        href = t.get("href") or ((t.get("text") or {}).get("link") or {}).get("url")
        out.append(f"[{text}]({href})" if href and href != text and re.match(r"https?://", href) else text)
    return "".join(out)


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


def plain_rich_text(props: dict, prop_name: str) -> str:
    return "".join(t.get("plain_text", "") for t in props.get(prop_name, {}).get("rich_text", []))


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
