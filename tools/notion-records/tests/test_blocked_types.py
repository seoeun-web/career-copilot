#!/usr/bin/env python3
"""Operator-Notion types are refused before any Notion call: `python3 tests/test_blocked_types.py`."""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="nr-blocked-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402


def no_notion():
    raise AssertionError("blocked type reached Notion")


S.get_notion_token = no_notion  # a blocked type must never fetch the operator key

for t in ("일정", "노트", "페이지", "노트 내용", "구분"):
    r = S.list_record({"type": t})
    assert r["success"] is False and "notion_note" in r["message"], (t, r)
for t in ("일정", "노트"):
    r = S.save_record({"type": t, "title": "x", "content": "y", "action": "create"})
    assert r["success"] is False and "notion_schedule_save" in r["message"], (t, r)

# Shared-cache and static types still answer.
for t in ("보관함", "변경 알림", "학습 경로", "공식 후보", "실패 사례", "템플릿"):
    r = S.list_record({"type": t, "exam_name": "정보처리기사"})
    assert r.get("success") is True, (t, r)
print("ok")
