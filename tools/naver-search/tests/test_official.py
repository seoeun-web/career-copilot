#!/usr/bin/env python3
"""공식 표시 self-check: run `python3 tests/test_official.py` (네트워크 없음)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tempfile  # noqa: E402
os.environ["OFFICIAL_DATA_DIR"] = tempfile.mkdtemp(prefix="od-")  # 실제 data/에 기록하지 않게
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

# web_search_global: Tavily 응답을 naver kind=web 모양으로 바꾸고, 키가 없으면 실패를 알린다
import io, json, urllib.request  # noqa: E402
os.environ.pop("TAVILY_API_KEY", None)
assert server.web_search_global("AWS exam")["success"] is False
os.environ["TAVILY_API_KEY"] = "test"
sent = {}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake(req, timeout=None):
    sent["body"], sent["auth"] = json.loads(req.data), req.headers.get("Authorization")
    return _Resp(json.dumps({"results": [
        {"title": "AWS Certification", "url": "https://aws.amazon.com/certification/", "content": "Schedule an exam"},
        {"title": "blog", "url": "https://someblog.example.com/aws", "content": "x"}, {"title": "no url"}]}).encode())


server.urllib.request.urlopen = _fake
r = server.mark_official(server.web_search_global("AWS exam", max_results=50))
assert sent["body"]["max_results"] == server.GLOBAL_MAX_RESULTS and sent["auth"] == "Bearer test", sent
assert [i["도메인"] for i in r["results"]] == ["aws.amazon.com", "someblog.example.com"], r
assert [i["공식"] for i in r["results"]] == [True, False] and "공식_안내" in r, r  # aws.amazon.com은 공식, 블로그는 비공식
assert server.web_search_global("  ")["success"] is False
print("global OK")

# 3단계 집계: web·global 검색의 비공식 도메인만 기록, 블로그 검색은 기록 안 함
import json as _j  # noqa: E402
import official_domains as _od  # noqa: E402
server.mark_official({"kind": "blog", "results": [{"도메인": "x.example.com", "링크": "https://x.example.com"}]})
server.mark_official({"kind": "web", "results": [{"도메인": "www.y.example.com", "링크": "https://y.example.com"}, {"도메인": "q-net.or.kr", "링크": "https://q-net.or.kr"}]})
seen = [_j.loads(l) for l in open(_od.SEEN_LOG)]
assert [(r["tool"], r["host"]) for r in seen][-1:] == [("naver_search", "y.example.com")] and "x.example.com" not in str(seen), seen
# 2단계 목록 파일이 있으면 공식으로 본다
_j.dump({"auto": [{"domain": "z.or.kr"}]}, open(_od.REGISTRY_PATH, "w"))
assert _od.is_official_host("exam.z.or.kr", set())
print("seen/registry OK")
