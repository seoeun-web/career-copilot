"""The 8080 page's own endpoints on the notion-records server (not in the Dify tool schema):

  GET  /home, /reports, /reports/<YYYY-MM-DD>, /page?title=
  POST /home/interests, /home/refresh   (Origin must be the 8080 page)

Split out of server.py; same port and process. server.py's RecordHandler calls
handle_get / handle_home_post and keeps the HTTP plumbing (CORS headers, JSON bodies).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import threading
import urllib.parse
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from notion_client import ConfigError, fallback_page_url, get_notion_token, notion_request, paginate  # noqa: E402
from records import KST, bracket_safe, rich_text_to_md  # noqa: E402

logger = logging.getLogger("notion_records")

# Only the page reader's multi-source DB fallback uses this; everything else stays on NOTION_VERSION
# (2025-09-03 moved /databases/{id}/query to /data_sources/{id}/query, which the schedule code relies on).
NOTION_VERSION_DATA_SOURCES = "2025-09-03"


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


HOME_POST_PATHS = ("/home/interests", "/home/refresh")


def handle_get(path: str, query: str) -> tuple[int, dict]:
    """Every GET this server answers (path already stripped of a trailing /)."""
    if path == "/reports":
        return 200, list_reports()
    if path == "/home":
        return home_payload()
    if path == "/page":
        q = urllib.parse.parse_qs(query)
        return read_page((q.get("title") or [""])[0])
    m = REPORT_DATE_RE.match(path)
    if m:
        r = read_report(m.group(1))
        if r is None:
            return 404, {"success": False, "message": "보고서가 없습니다"}
        return 200, r
    return 404, {"success": False, "message": "지원하지 않는 경로입니다"}


def handle_home_post(path: str, origin: str | None, read_body) -> tuple[int, dict]:
    """POST /home/interests or /home/refresh. read_body() -> (dict, None) or (None, error message)."""
    # Only the 8080 page may change interests or spend a refresh.
    if origin not in REPORT_CORS_ORIGINS:
        return 403, {"success": False, "message": "허용되지 않은 출처입니다"}
    if path == "/home/refresh":
        return home_refresh()
    data, err = read_body()
    if err:
        return 400, {"success": False, "message": err}
    return home_set_interest(data)
