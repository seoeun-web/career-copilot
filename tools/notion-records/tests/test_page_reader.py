#!/usr/bin/env python3
"""GET /page block→markdown conversion, no network: `python3 tests/test_page_reader.py`."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dashboard  # noqa: E402  (GET /page's reader lives here)
from notion_client import NOTION_VERSION  # noqa: E402

rt = lambda s: [{"plain_text": s}]  # noqa: E731
TREE = {
    "root": [
        {"id": "h", "type": "heading_2", "heading_2": {"rich_text": rt("프로젝트")}},
        {"id": "p", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "링크", "href": "https://ex.com"}]}},
        {"id": "n1", "type": "numbered_list_item", "numbered_list_item": {"rich_text": rt("하나")}},
        {"id": "n2", "type": "numbered_list_item", "numbered_list_item": {"rich_text": rt("둘")}},
        {"id": "t", "type": "to_do", "to_do": {"rich_text": rt("책 읽기"), "checked": True}},
        {"id": "g", "type": "toggle", "toggle": {"rich_text": rt("접힘")}, "has_children": True},
        {"id": "c", "type": "child_page", "child_page": {"title": "[하위] 페이지"}},
        {"id": "tb", "type": "table", "table": {}, "has_children": True},
    ],
    "g": [{"id": "gi", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rt("안쪽")}}],
    "tb": [{"type": "table_row", "table_row": {"cells": [rt("a"), rt("b|c")]}},
           {"type": "table_row", "table_row": {"cells": [rt("1"), rt("2")]}}],
}
dashboard.paginate = lambda token, method, path, payload=None: TREE[path.split("/")[2]]
md = "\n".join(dashboard.blocks_to_md("tok", "root"))
want = ["### 프로젝트", "[링크](https://ex.com)", "1. 하나", "2. 둘", "- ☑ 책 읽기", "- **접힘**", "  - 안쪽",
        "- 하위 페이지: **「하위」 페이지**", "| a | b/c |\n|---|---|\n| 1 | 2 |"]
assert md == "\n".join(want), md

# images and files: Notion-hosted or external, https only
TREE["media"] = [
    {"id": "i1", "type": "image", "image": {"type": "file", "file": {"url": "https://s3.example/a/photo.png?sig=1"}, "caption": rt("발표 사진")}},
    {"id": "i2", "type": "image", "image": {"type": "external", "external": {"url": "http://insecure/x.png"}, "caption": []}},
    {"id": "f1", "type": "pdf", "pdf": {"type": "external", "external": {"url": "https://ex.com/docs/%EA%B8%B0%ED%9A%8D.pdf"}, "caption": []}},
    {"id": "f2", "type": "file", "file": {"type": "file", "file": {"url": "https://s3.example/b.zip"}, "name": "자료.zip", "caption": []}},
    {"id": "f3", "type": "video", "video": {"type": "external", "external": {"url": ""}, "caption": []}},
]
assert dashboard.blocks_to_md("tok", "media") == [
    "![발표 사진](https://s3.example/a/photo.png?sig=1)", "- 이미지 (주소 없음)",
    "- PDF: [기획.pdf](https://ex.com/docs/%EA%B8%B0%ED%9A%8D.pdf)", "- 파일: [자료.zip](https://s3.example/b.zip)", "- 동영상 (첨부 없음)"], dashboard.blocks_to_md("tok", "media")

# A huge page stops at the block budget instead of reading forever.
TREE["big"] = [{"id": f"b{i}", "type": "paragraph", "paragraph": {"rich_text": rt(str(i))}} for i in range(5)]
assert dashboard.blocks_to_md("tok", "big", budget=[2]) == ["0", "1", "- …(이후 내용은 Notion에서 확인)"]
assert dashboard.read_page("")[0] == 400 and dashboard.read_page("x" * 201)[0] == 400
# child databases become a table: title column first, values as text, errors say why
def fake_req(token, method, path, payload=None, version=NOTION_VERSION):
    if path == "/databases/db1/query":
        return {"results": [{"properties": {
            "상태": {"type": "status", "status": {"name": "진행 중"}},
            "완료": {"type": "checkbox", "checkbox": True},
            "마감일": {"type": "date", "date": {"start": "2026-11-20", "end": None}},
            "태그": {"type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b|c"}]},
            "이름": {"type": "title", "title": [{"plain_text": "보고서"}]}}}], "has_more": True}
    if path == "/databases/nope/query":
        raise PermissionError("x")
    # multi-source DB: only reachable with the data-sources API version
    if path == "/databases/multi" and version == dashboard.NOTION_VERSION_DATA_SOURCES:
        return {"data_sources": [{"id": "s1", "name": "할 일"}, {"id": "s2", "name": "빈 소스"}]}
    if path == "/data_sources/s1/query" and version == dashboard.NOTION_VERSION_DATA_SOURCES:
        return {"results": [{"properties": {"이름": {"type": "title", "title": [{"plain_text": "장보기"}]}}}], "has_more": False}
    if path == "/data_sources/s2/query" and version == dashboard.NOTION_VERSION_DATA_SOURCES:
        return {"results": [], "has_more": False}
    raise RuntimeError("Notion API 오류 (status=400)")
dashboard.notion_request = fake_req
t = dashboard.db_to_md("tok", "db1", "작업 트래커").split("\n")
assert t[0] == "**데이터베이스: 작업 트래커**" and t[2] == "| 이름 | 상태 | 완료 | 마감일 | 태그 |", t
assert t[4] == "| 보고서 | 진행 중 | ☑ | 2026-11-20 | a, b/c |" and "20행" in t[-2] and t[-1] == "", t
assert "연결되어 있지 않아" in dashboard.db_to_md("tok", "nope", "X")
m = dashboard.db_to_md("tok", "multi", "Y").split("\n")
assert "데이터 소스: 할 일" in m and "| 장보기 |" in m and "데이터 소스: 빈 소스" in m and "(행이 없어요)" in m, m
assert "읽지 못했어요" in dashboard.db_to_md("tok", "broken", "Z")  # both endpoints fail → says so
print("ok")
