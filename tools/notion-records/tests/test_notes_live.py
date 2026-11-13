#!/usr/bin/env python3
"""노트 확장 실제 노션 확인: 저장 → 노트 내용 → update/delete/add_row/update_row → remove_original → from_template.
NOTES_ROOT_PAGE_ID 아래에 만들고 끝나면 휴지통으로. `python3 tests/test_notes_live.py` (notion-records/.env 필요)."""

import os
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="nr-live-"), "c.db")
for line in open(os.path.join(HERE, ".env"), encoding="utf-8"):
    if "=" in line and not line.startswith("#"):
        k, v = line.strip().split("=", 1)
        os.environ.setdefault(k, v)
sys.path.insert(0, HERE)
import server as S  # noqa: E402

T = S.get_notion_token()
MD = """# 정보처리기사 정리
> [!warning] 접수 마감 **11/20**
[목차]
- [ ] 기출 1회
<details><summary>요약</summary>
- 핵심 1
</details>
$$a^2+b^2=c^2$$
https://www.google.com/maps/place/Sogang+University
:::database 학습 계획
| 할 일 | 상태 | 날짜 |
|---|---|---|
| 기출 1회 | 진행 중 | 2026-11-20 |
| 기출 2회 | 예정 | 2026-11-27 |
:::
마지막 문단
"""
made = []
try:
    r = S.save_record({"type": "노트", "page_path": [], "title": "[API 테스트] 노트 확장", "content": MD, "original": "원문은 안 저장"})
    assert r["success"], r
    made.append(r["page_url"])
    print("save:", {k: r.get(k) for k in ("databases", "manual_steps", "warnings")})
    url = r["page_url"]

    read = S.list_record({"type": "노트 내용", "page_url": url})
    blocks = read["blocks"]
    print("read:", [(b["type"], b["preview"][:20]) for b in blocks])
    assert [b["type"] for b in blocks][-2:] == ["child_database", "paragraph"], "DB가 순서대로, 원문 토글 없이"
    assert not any(b["type"] == "toggle" and b["preview"] == "원문" for b in blocks)
    toggle = next(b for b in blocks if b["type"] == "toggle")
    assert toggle["children"][0]["preview"] == "핵심 1"
    db = next(b for b in blocks if b["type"] == "child_database")
    assert db["properties"]["상태"]["options"] == ["진행 중", "예정"] and len(db["rows"]) == 2, db

    u = S.save_record({"type": "노트", "action": "update_block", "page_url": url,
                       "block_id": toggle["children"][0]["block_id"], "text": "핵심 1 (수정)"})
    assert u["success"] and u["before"]["text"] == "핵심 1", u
    todo = next(b for b in blocks if b["type"] == "to_do")
    c = S.save_record({"type": "노트", "action": "update_block", "page_url": url, "block_id": todo["block_id"], "checked": True})
    assert c["success"] and c["before"]["checked"] is False, c
    d = S.save_record({"type": "노트", "action": "delete_blocks", "page_url": url, "block_ids": [blocks[0]["block_id"]]})
    assert d["success"] and d["deleted_content"][0]["text"] == "정보처리기사 정리", d

    a = S.save_record({"type": "노트", "action": "add_row", "page_url": url, "database_id": db["database_id"],
                       "values": {"할 일": "기출 3회", "상태": "예정", "날짜": "2026-12-04"}})
    assert a["success"], a
    bad = S.save_record({"type": "노트", "action": "update_row", "page_url": url, "row_id": a["row_id"], "values": {"상태": "보류"}})
    assert not bad["success"] and bad["allowed_options"] == {"상태": ["진행 중", "예정"]}, bad
    up = S.save_record({"type": "노트", "action": "update_row", "page_url": url, "row_id": a["row_id"], "values": {"상태": "진행 중"}})
    assert up["success"] and up["before"] == {"상태": "예정"}, up

    # 예전 노트처럼 "원문" 토글이 있는 페이지 → remove_original
    pid = S.extract_page_id_from_url(url)
    S.notion_request(T, "PATCH", f"/blocks/{pid}/children", {"children": [S.notes_ext._text_block("toggle", "원문")]})
    ro = S.save_record({"type": "노트", "action": "remove_original", "page_url": url})
    assert ro["success"] and ro["removed"] == 1, ro
    assert S.save_record({"type": "노트", "action": "remove_original", "page_url": url}).get("not_found") is True

    # 남의 페이지 블록은 거부: 템플릿 페이지를 만들고 그 블록을 이 노트 기준으로 지우려 한다
    t = S.save_record({"type": "노트", "action": "from_template", "page_path": [], "template_id": "weekly-plan",
                       "inputs": {"week_start": "2026-11-16"}})
    assert t["success"], t
    made.append(t["page_url"])
    other = S.list_record({"type": "노트 내용", "page_url": t["page_url"]})["blocks"][0]["block_id"]
    x = S.save_record({"type": "노트", "action": "delete_blocks", "page_url": url, "block_ids": [other]})
    assert not x["success"] and "이 페이지의 블록이 아닙니다" in x["message"], x
    print("OK live: save / 노트 내용 / update_block / checked / delete_blocks / add_row / update_row / remove_original / from_template / 소속 거부")
finally:
    for u in made:
        S.notion_request(T, "PATCH", f"/pages/{S.extract_page_id_from_url(u)}", {"archived": True})
    print(f"trashed {len(made)} test pages")
