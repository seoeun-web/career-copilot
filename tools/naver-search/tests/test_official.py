#!/usr/bin/env python3
"""공식 표시 self-check: run `python3 tests/test_official.py` (네트워크 없음)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

server._od.approved_domains = lambda: set()  # 보관함 DB 없이 시작 목록·정부 규칙만으로
r = server.mark_official({"success": True, "results": [
    {"링크": "https://www.kuksiwon.or.kr/a", "도메인": "www.kuksiwon.or.kr"},
    {"링크": "https://bomsup.com/x", "도메인": "bomsup.com"},
    {"링크": "https://www.korea.kr/n", "도메인": "www.korea.kr"},
    {"링크": "https://www.moel.go.kr/n", "도메인": ""}]})
assert [i["공식"] for i in r["results"]] == [True, False, True, True], r
assert "비공식 출처" in r["공식_안내"], r
assert "공식_안내" not in server.mark_official({"results": [{"도메인": "www.q-net.or.kr"}]})
assert server.mark_official({"success": False, "message": "x"}) == {"success": False, "message": "x"}
print("official OK")
