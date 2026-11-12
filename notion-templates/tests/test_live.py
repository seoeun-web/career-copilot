#!/usr/bin/env python3
"""Live check against Notion: creates every template under NOTES_ROOT_PAGE_ID
(token from notion-records/.env), reads, runs each edit action, then moves the
created pages to trash. `python3 tests/test_live.py [--keep]`."""

import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import notion_templates as nt  # noqa: E402

env_path = os.path.join(os.path.dirname(HERE), "notion-records", ".env")
env = dict(l.strip().split("=", 1) for l in open(env_path, encoding="utf-8") if "=" in l and not l.startswith("#"))
TOKEN, ROOT = env["NOTION_TOKEN"], env["NOTES_ROOT_PAGE_ID"]
INPUTS = {
    "cert-prep": {"exam_name": "정보처리기사", "exam_date": "2027-03-07", "goal": "필기 한 번에 합격"},
    "project-retro": {"project_name": "시험 알림 봇", "period": "2026-09 ~ 2026-11"},
    "exam-schedule": {"first_exam": "TOEIC", "first_exam_date": "2026-12-13"},
    "weekly-plan": {"week_start": "2026-11-16"},
}
made = []
try:
    for tid, inputs in INPUTS.items():
        r = nt.create(TOKEN, tid, inputs, ROOT)
        made.append(r["page_id"])
        page = nt.read(TOKEN, page_id=r["page_id"])
        types = [b["type"] for b in page["blocks"]]
        assert types.count("child_database") == len(r["databases"]), (tid, types)
        print(f"OK create {tid}: {len(page['blocks'])} blocks, dbs={list(r['databases'])}, "
              f"manual_steps={r['manual_steps']} {r['page_url']}")
        for k, d in r["databases"].items():
            if d.get("view_errors"):
                print("   view errors:", d["view_errors"])

    # edits on the last cert-prep page
    cert = nt.create(TOKEN, "cert-prep", INPUTS["cert-prep"], ROOT)
    made.append(cert["page_id"])
    blocks = nt.read(TOKEN, page_id=cert["page_id"])["blocks"]
    callout = next(b for b in blocks if b["type"] == "callout")
    u = nt.edit(TOKEN, "update_block", page_id=cert["page_id"], block_id=callout["block_id"], text="목표: 실기까지")
    assert nt._plain(u["before"]["callout"]["rich_text"]) == "목표: 필기 한 번에 합격", u
    plan = cert["databases"]["plan"]["database_id"]
    rows = nt.read(TOKEN, database_id=plan)["rows"]
    assert rows and rows[0]["values"]["할 일"] == "정보처리기사 시험" and rows[0]["values"]["날짜"] == "2027-03-07", rows
    add = nt.edit(TOKEN, "add_row", database_id=plan, values={"할 일": "기출 1회", "날짜": "2026-11-20", "완료": False})
    up = nt.edit(TOKEN, "update_row", database_id=plan, row_id=add["row_id"], values={"완료": True, "상태": "완료"})
    assert up["before"] == {"완료": False, "상태": None}, up
    after = {r["row_id"]: r["values"] for r in nt.read(TOKEN, database_id=plan)["rows"]}
    assert after[add["row_id"]]["완료"] is True and after[add["row_id"]]["상태"] == "완료", after
    first_h2 = next(b for b in blocks if b["type"] == "heading_2")
    de = nt.edit(TOKEN, "delete_blocks", page_id=cert["page_id"], block_ids=[first_h2["block_id"]])
    assert de["before"][0]["block"]["type"] == "heading_2", de
    # ownership checks: another page's block / another database's row are refused
    other = r["page_id"]  # weekly-plan page
    for bad in (lambda: nt.edit(TOKEN, "update_block", page_id=other, block_id=callout["block_id"], text="x"),
                lambda: nt.edit(TOKEN, "update_row", database_id=r["databases"]["tasks"]["database_id"],
                                row_id=add["row_id"], values={"할 일": "x"}),
                lambda: nt.edit(TOKEN, "add_row", database_id=plan, values={"없는 속성": 1})):
        try:
            bad()
            raise AssertionError("should have been refused")
        except nt.InputError as e:
            print("OK refused:", e)
    print("OK edits: update_block / add_row / update_row / delete_blocks, with before values")
finally:
    if "--keep" not in sys.argv:
        for p in made:
            nt.request(TOKEN, "PATCH", f"/pages/{p}", {"in_trash": True})
        print(f"trashed {len(made)} test pages")
