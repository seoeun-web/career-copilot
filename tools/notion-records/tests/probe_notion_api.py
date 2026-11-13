#!/usr/bin/env python3
"""0단계: live Notion API capability probe. Creates one test page under
NOTES_ROOT_PAGE_ID, runs every check, then moves the page to trash.
`python3 tests/probe_notion_api.py` (reads notion-records/.env; prints no secrets)."""

import json
import os
import sys
import urllib.error
import urllib.request

ENV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
env = dict(line.strip().split("=", 1) for line in open(ENV, encoding="utf-8") if "=" in line and not line.startswith("#"))
TOKEN, ROOT = env["NOTION_TOKEN"], env["NOTES_ROOT_PAGE_ID"]
OLD, DS, NEW = "2022-06-28", "2025-09-03", "2026-03-11"
results = []


def req(method, path, body=None, ver=OLD):
    r = urllib.request.Request("https://api.notion.com/v1" + path, method=method,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Authorization": f"Bearer {TOKEN}", "Notion-Version": ver,
                                        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except ValueError:
            return e.code, {}


def check(name, ver, status, data):
    ok = 200 <= status < 300
    results.append((name, ver, ok, "" if ok else f"{status} {data.get('code', '')}: {data.get('message', '')[:140]}"))
    return data if ok else None


def title(t):
    return [{"type": "text", "text": {"content": t}}]


s, page = req("POST", "/pages", {"parent": {"page_id": ROOT}, "properties": {"title": {"title": title("[API 테스트] 지워도 됨")}}})
if not check("테스트 페이지 생성", OLD, s, page):
    sys.exit(f"cannot create test page: {results}")
P = page["id"]
try:
    # --- current version (2022-06-28): databases, rows, blocks ---
    s, tgt = req("POST", "/databases", {"parent": {"page_id": P}, "is_inline": True, "title": title("대상"),
                                         "properties": {"이름": {"title": {}}}})
    tgt = check("인라인 DB 생성", OLD, s, tgt)
    props = {"이름": {"title": {}}, "상태": {"select": {"options": [{"name": "준비"}, {"name": "완료"}]}},
             "날짜": {"date": {}}, "완료": {"checkbox": {}}}
    s, db = req("POST", "/databases", {"parent": {"page_id": P}, "is_inline": True, "title": title("일정"),
                                        "properties": {**props, "관련": {"relation": {"database_id": tgt["id"], "single_property": {}}}}})
    db = check("select/date/checkbox/relation 속성 생성", OLD, s, db)
    s, t_row = req("POST", "/pages", {"parent": {"database_id": tgt["id"]}, "properties": {"이름": {"title": title("대상1")}}})
    t_row = check("행 추가(대상)", OLD, s, t_row)
    s, row = req("POST", "/pages", {"parent": {"database_id": db["id"]}, "properties": {
        "이름": {"title": title("1회차")}, "상태": {"select": {"name": "준비"}},
        "날짜": {"date": {"start": "2026-12-01"}}, "완료": {"checkbox": False}, "관련": {"relation": [{"id": t_row["id"]}]}}})
    row = check("행 추가(모든 속성)", OLD, s, row)
    s, d = req("PATCH", f"/pages/{row['id']}", {"properties": {"상태": {"select": {"name": "완료"}}, "완료": {"checkbox": True},
                                                              "날짜": {"date": {"start": "2026-12-02"}}}})
    check("행 속성 수정", OLD, s, d)
    s, d = req("PATCH", f"/blocks/{P}/children", {"children": [
        {"type": "paragraph", "paragraph": {"rich_text": title("원래 문장")}},
        {"type": "to_do", "to_do": {"rich_text": title("할 일"), "checked": False}}]})
    blocks = (check("블록 추가", OLD, s, d) or {}).get("results", [])
    s, d = req("PATCH", f"/blocks/{blocks[0]['id']}", {"paragraph": {"rich_text": title("고친 문장")}})
    check("블록 내용 수정(update)", OLD, s, d)
    s, d = req("PATCH", f"/blocks/{blocks[1]['id']}", {"to_do": {"checked": True}})
    check("블록 체크 상태 수정", OLD, s, d)
    s, d = req("DELETE", f"/blocks/{blocks[1]['id']}")
    check("블록 삭제", OLD, s, d)
    s, d = req("POST", "/views", {"database_id": db["id"], "name": "달력", "type": "calendar"})
    check("보기 생성", OLD, s, d)
    s, d = req("POST", "/pages", {"parent": {"database_id": db["id"]}, "template": {"type": "default"},
                                   "properties": {"이름": {"title": title("템플릿 행")}}})
    check("템플릿으로 행 생성", OLD, s, d)

    # --- newer versions: views and templates ---
    for ver in (DS, NEW):
        s, d = req("GET", f"/databases/{db['id']}", ver=ver)
        ds_id = ((check("data_source id 조회", ver, s, d) or {}).get("data_sources") or [{}])[0].get("id")
        s, d = req("POST", "/views", {"database_id": db["id"], "data_source_id": ds_id, "name": "달력", "type": "calendar"}, ver=ver)
        cal = check("달력 보기 생성", ver, s, d)
        if cal is None:
            date_id = next((v["id"] for v in (db.get("properties") or {}).values() if v["type"] == "date"), None)
            s, d = req("POST", "/views", {"database_id": db["id"], "data_source_id": ds_id, "name": "달력", "type": "calendar",
                                           "configuration": {"type": "calendar", "date_property_id": date_id}}, ver=ver)
            cal = check("달력 보기 생성(date 속성 지정)", ver, s, d)
        sel_id = db["properties"]["상태"]["id"]
        s, d = req("POST", "/views", {"database_id": db["id"], "data_source_id": ds_id, "name": "보드", "type": "board",
                                       "configuration": {"type": "board", "group_by": {"type": "select", "property_id": sel_id, "sort": {"type": "manual"}}}}, ver=ver)
        board = check("보드 보기 생성(상태로 묶기)", ver, s, d)
        if board:
            s, d = req("PATCH", f"/views/{board['id']}", {"type": "calendar"}, ver=ver)
            check("보기 종류 변경(보드→달력)", ver, s, d)
        if cal:
            s, d = req("PATCH", f"/views/{cal['id']}", {"name": "시험 달력"}, ver=ver)
            check("보기 변경(이름)", ver, s, d)
        s, d = req("GET", f"/views?database_id={db['id']}", ver=ver)
        check("보기 목록 조회", ver, s, d)
        s, d = req("GET", f"/data_sources/{ds_id}/templates", ver=ver)
        tpl = check("템플릿 목록 조회", ver, s, d)
        if tpl is not None:
            results[-1] = (*results[-1][:3], f"템플릿 {len(tpl.get('templates') or tpl.get('results') or [])}개")
        s, d = req("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": ds_id}, "template": {"type": "default"},
                                       "properties": {"이름": {"title": title("템플릿 행")}}}, ver=ver)
        check("기본 템플릿으로 행 생성", ver, s, d)
        if ver == NEW:  # does the inline-DB create still work as-is on the newest version?
            s, d = req("POST", "/databases", {"parent": {"type": "page_id", "page_id": P}, "is_inline": True, "title": title("새 버전 DB"),
                                               "initial_data_source": {"properties": props}}, ver=ver)
            check("인라인 DB 생성(initial_data_source)", ver, s, d)
            s, d = req("POST", "/databases", {"parent": {"type": "page_id", "page_id": P}, "is_inline": True, "title": title("옛 방식"),
                                               "properties": props}, ver=ver)
            check("인라인 DB 생성(옛 properties 형식)", ver, s, d)
finally:
    s, d = req("PATCH", f"/pages/{P}", {"archived": True})
    check("테스트 페이지 휴지통으로", OLD, s, d)
    for name, ver, ok, note in results:
        print(f"{'OK ' if ok else 'NO '} [{ver}] {name}  {note}")
