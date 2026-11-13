#!/usr/bin/env python3
"""No-network checks: `python3 tests/test_offline.py`."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notion_templates as nt  # noqa: E402

T = nt.load_templates()
assert set(T) == {"cert-prep", "project-retro", "exam-schedule", "weekly-plan"}, set(T)
for t in T.values():  # every database block / relation / view points at something that exists
    keys = [d["key"] for d in t["databases"]]
    assert sorted(b["database"] for b in t["page"]["blocks"] if "database" in b) == sorted(keys), t["id"]
    for i, d in enumerate(t["databases"]):
        for p in d["properties"].values():
            if p["type"] == "relation":
                assert p["database"] in keys[:i], (t["id"], "relation target must be created first")
        for v in d.get("views", []):
            assert (v.get("group_by") or v.get("date_property")) in d["properties"], (t["id"], v)
        for row in d.get("rows", []):
            assert set(row) <= set(d["properties"]), (t["id"], row)

g = {e["id"]: e for e in nt.list_templates()}
assert g["cert-prep"]["preview"][1] == {"type": "heading", "text": "과목"}, g["cert-prep"]["preview"]
assert {"type": "database", "title": "학습 계획", "views": ["calendar", "board"]} in g["cert-prep"]["preview"]

assert nt._fill("목표: {goal}", {"goal": ""}) is None
assert nt._fill("목표: {goal}", {"goal": "합격"}) == "목표: 합격"
assert nt._fill("", {}) == ""  # a deliberately empty block stays
assert nt.resolve_inputs(T["exam-schedule"], {})["title"] == "시험 일정"  # default
for bad in ({}, {"exam_name": "x", "exam_date": "3월 7일"}, {"exam_name": "x", "user_id": "u1"}):
    try:
        nt.resolve_inputs(T["cert-prep"], bad)
        raise AssertionError(bad)
    except nt.InputError:
        pass

# A view the API refuses → manual_steps, the page is still created; the empty-goal callout is left out.
calls = []


def fake(token, method, path, body=None):
    calls.append((method, path, body))
    if path == "/views":
        raise nt.NotionError(400, "validation_error", "nope")
    if path == "/databases":
        n = sum(1 for c in calls if c[1] == "/databases")
        return {"id": f"db{n}", "data_sources": [{"id": f"ds{n}"}]}
    if path.startswith("/data_sources/"):
        return {"properties": {"날짜": {"id": "d"}, "상태": {"id": "s"}, "진도": {"id": "j"}}}
    return {"id": "page1", "url": "https://notion.so/page1"}


nt.request = fake
r = nt.create("tok", "cert-prep", {"exam_name": "정보처리기사"}, "root")
assert r["manual_steps"] == ["'과목' 데이터베이스에 보드 보기 '진도 보드' 추가 ('진도'로 묶기)",
                             "'학습 계획' 데이터베이스에 달력 보기 '달력' 추가 ('날짜' 기준)",
                             "'학습 계획' 데이터베이스에 보드 보기 '보드' 추가 ('상태'로 묶기)"], r["manual_steps"]
appended = [b["type"] for c in calls if c[1] == "/blocks/page1/children" for b in c[2]["children"]]
assert "callout" not in appended, appended  # "목표: {goal}" without a goal
row = next(c[2] for c in calls if c[1] == "/pages" and c[2]["parent"].get("data_source_id"))
assert row["parent"] == {"type": "data_source_id", "data_source_id": "ds2"} and "날짜" not in row["properties"], row
rel = next(c[2] for c in calls if c[1] == "/databases" and "과목" in c[2]["initial_data_source"]["properties"]
           and c[2]["title"][0]["text"]["content"] == "학습 계획")
assert rel["initial_data_source"]["properties"]["과목"]["relation"]["data_source_id"] == "ds1", rel
print("ok")
