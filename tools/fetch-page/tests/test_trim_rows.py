#!/usr/bin/env python3
"""큐넷 일정 페이지 row(회차별 종목 전체 목록) 줄이기 자체 점검: `python3 tests/test_trim_rows.py`."""
import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-trim-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

LONG = "2026년/ 제3회 경영 : 사회조사분석사1급,직업상담사2급디자인 : 시각디자인산업기사정보통신 : 정보처리기사,정보처리산업기사" + ",가" * 200
short = {"row": "2026년 제1회 필기 1.10~1.13"}
r = S.trim_rows({"events": [{"group": "종목검색", "row": LONG}, dict(short)]}, "정보처리기사")
assert r["events"][0]["row"].startswith("2026년/ 제3회 … 정보처리기사 포함 (종목 목록") and len(r["events"][0]["row"]) < 80
assert r["events"][1] == short  # 짧은 row는 그대로
assert "직업상담사 2급 포함" in S.trim_rows({"events": [{"row": LONG}]}, "직업상담사 2급")["events"][0]["row"]
assert "전기기사 없음" in S.trim_rows({"events": [{"row": LONG}]}, "전기기사")["events"][0]["row"]
same = {"events": [{"row": LONG}]}
assert S.trim_rows(same, None)["events"][0]["row"] == LONG  # 시험명이 없으면 줄이지 않음
assert S.trim_rows({"success": False}, "x") == {"success": False}
print("ok trim_rows")
