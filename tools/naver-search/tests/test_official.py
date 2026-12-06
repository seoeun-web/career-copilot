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
