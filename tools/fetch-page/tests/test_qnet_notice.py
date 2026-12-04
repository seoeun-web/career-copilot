#!/usr/bin/env python3
"""Q-Net 공지사항(man004.do) self-check: `python3 tests/test_qnet_notice.py` (네트워크 없음).

qnet_L66_notice_list.html — the getNoticeList XHR fragment (id=man00401s01, gId=66, 2026-12-04).
qnet_L66_notice_view_5263726.html — the man00402 detail page POSTed with ARTL_SEQ=5263726.
"""
import os
import sys
import tempfile
import urllib.parse

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-qnet-"), "c.db")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import server  # noqa: E402
from regression import judge  # noqa: E402


def fixture(name: str) -> bytes:
    with open(os.path.join(HERE, "fixtures", name), "rb") as f:
        return f.read()


BASE = "https://www.q-net.or.kr/man004.do?"

# --- which URLs are routed here
assert server.qnet_notice_query(BASE + "id=man00402&gSite=L&gId=66")["gId"] == "66"
assert server.qnet_notice_query(BASE + "id=man00401&gSite=L&gId=67")["id"] == "man00401"
assert server.qnet_notice_query("https://q-net.or.kr/man004.do?id=man00401&gSite=L&gId=67") is not None
assert server.qnet_notice_query(BASE + "id=man00403&gSite=L&gId=66") is None
assert server.qnet_notice_query("https://www.q-net.or.kr/rcv002.do?id=rcv00202&gSite=L&gId=66") is None
assert server.qnet_notice_query("https://www.example.com/man004.do?id=man00401") is None

# --- list fragment: every row, full title (td title=, not the cut-off text), ISO date, a POST-able detail URL
notices = server.parse_qnet_notice_list(fixture("qnet_L66_notice_list.html").decode(), BASE + "id=man00402&gSite=L&gId=66")
assert len(notices) == 8, len(notices)
by_seq = {urllib.parse.parse_qs(urllib.parse.urlsplit(n["url"]).query)["ARTL_SEQ"][0]: n for n in notices}
assert by_seq["5265924"]["title"] == "2027년도 청소년지도사 2급 자격검정 제도 변경 안내", by_seq["5265924"]
assert by_seq["5265924"]["date"] == "2026-06-11"
assert by_seq["5263726"]["title"] == "2026년도 제34회 청소년지도사 자격시험 시행계획 공고"
assert by_seq["5263726"]["date"] == "2026-05-22"
assert by_seq["5259124"]["pinned"] is True and by_seq["5263726"]["pinned"] is False
assert all(server.qnet_notice_query(n["url"])["id"] == "man00402" for n in notices)

# --- detail page: title, date, body text without markup, attachment download URLs
FILE_BASE = BASE + "id=man00402s01&gSite=L&gId=66&fileCode=R001&BOARD_ID=Q001&ARTL_SEQ=5263726"
view = server.parse_qnet_notice_view(fixture("qnet_L66_notice_view_5263726.html").decode(), FILE_BASE)
assert view["title"] == "2026년도 제34회 청소년지도사 자격시험 시행계획 공고", view["title"]
assert view["date"] == "2026-05-22"
assert "2026년 5월 22일" in view["text"] and "한국산업인력공단 이사장" in view["text"], view["text"]
assert "<" not in view["text"] and "FONT-SIZE" not in view["text"] and "목록" not in view["text"], view["text"]
assert [a["name"] for a in view["attachments"]] == ["1. 2026년도 제34회 청소년지도사 국가자격시험 시행계획 공고.pdf",
                                                     "2. 2026년 청소년지도사 자격검정요강.hwp"]
q = urllib.parse.parse_qs(urllib.parse.urlsplit(view["attachments"][1]["url"]).query)
assert q["filePath"] == ["bbs/Q001/Q001_2257435"] and q["fileSeq"] == ["2257435"] and q["ARTL_SEQ"] == ["5263726"]
assert q["fileName"] == ["2. 2026년 청소년지도사 자격검정요강.hwp"]
assert server.parse_qnet_notice_view("<html>목록이 비었습니다</html>", FILE_BASE) is None

# --- fetch_page end to end, requests faked: list → GET XHR; detail URL → POST with ARTL_SEQ
calls = []


def fake_fetch(url, http_method="GET", allowed_override=None, max_bytes=0, data=None):
    calls.append((url, http_method, data))
    return fixture("qnet_L66_notice_view_5263726.html" if data else "qnet_L66_notice_list.html")


server._fetch_plain_bytes = fake_fetch
server.unsafe_host_reason = lambda host: None  # no DNS offline

r = server.fetch_page(BASE + "id=man00402&gSite=L&gId=66")
assert r["상태"] == "읽음" and r["method"] == "qnet_notice" and len(r["notices"]) == 8, r
url, method, data = calls[-1]
xhr = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
assert method == "GET" and data is None and xhr["id"] == ["man00401s01"] and xhr["gId"] == ["66"], calls[-1]
ok, why = judge(r, {"notices": True}, "2026-12-04")
assert ok, why

r = server.fetch_page(by_seq["5263726"]["url"])
url, method, data = calls[-1]
assert method == "POST" and "id=man00402" in url and "ARTL_SEQ" not in url, calls[-1]
form = urllib.parse.parse_qs(data.decode())
assert form["ARTL_SEQ"] == ["5263726"] and form["BOARD_ID"] == ["Q001"], form
assert r["상태"] == "읽음" and r["notice"]["title"].startswith("2026년도 제34회") and len(r["notice"]["attachments"]) == 2, r

server._fetch_plain_bytes = lambda *a, **k: None  # site down
r = server.fetch_page(BASE + "id=man00401&gSite=L&gId=67", retry=True)
assert r["상태"] == "읽을 수 없음" and "목록" in r["message"], r
assert not judge(r, {"notices": True}, "2026-12-04")[0]
print("ok")
