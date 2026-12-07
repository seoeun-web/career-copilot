#!/usr/bin/env python3
"""naver_search 응답 줄이기 자체 점검: `python3 tests/test_slim.py`."""
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import server as S  # noqa: E402

r = {"success": True, "queries": ["a", "b"], "kind": "web", "검색어별": [{}], "합친후건수": 3, "총건수": 1, "공식_안내": "x",
     "results": [{"제목": "t", "링크": "https://q-net.or.kr/a", "요약": "s", "도메인": "q-net.or.kr", "공식": True, "matched_query": ["a"]}]}
assert S.slim(r) == {"success": True, "kind": "web", "총건수": 1, "공식_안내": "x",
                     "results": [{"제목": "t", "링크": "https://q-net.or.kr/a", "요약": "s", "공식": True}]}
assert S.slim(S._fail("x")) == {"success": False, "message": "검색 실패: x"}
news = S.slim({"success": True, "kind": "news", "results": [{"제목": "t", "링크": "l", "요약": "s", "공식": False, "발행일": "2026-12-01", "언론사링크": "o"}]})
assert news["results"][0] == {"제목": "t", "링크": "l", "요약": "s", "공식": False, "발행일": "2026-12-01"}
print("ok slim")
