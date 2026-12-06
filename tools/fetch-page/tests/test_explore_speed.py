#!/usr/bin/env python3
"""Exploration speed rules self-check: run `python3 tests/test_explore_speed.py`.
A 게시판 글 탐색 건너뛰기, D 원본 캐시(판단은 매번 다시), E 관계없는 경로 빼기, F 시간 한도 표시."""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-speed-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

# -- helpers --
assert server.is_board_post("https://www.kuksiwon.or.kr/notice/brd/m_51/view.do?seq=3977")
assert server.is_board_post("https://example.or.kr/bbs/board.php?bo_table=n&wr_id=12") is False  # 경로에 view/read 없음
assert server.is_board_post("https://example.or.kr/board/read.jsp?idx=5")
assert not server.is_board_post("https://www.kuksiwon.or.kr/")
assert not server.is_board_post("https://www.kuksiwon.or.kr/peryearPass/list.do?seq=13&srchWord=05")
assert not server.is_board_post("https://www.kuksiwon.or.kr/subcnt/c_2005/1/view.do?seq=7")  # 안내 페이지, 게시판 아님

for u in ("https://aws.amazon.com/ko/savingsplans/?nc2=h_pr_sp", "https://console.aws.amazon.com/cost-reports/home",
          "https://example.or.kr/member/login.do", "https://example.or.kr/shop/cart", "https://example.com/pricing/",
          "https://example.or.kr/mypage/index.do", "https://example.com/checkout/step1"):
    assert server.is_unrelated_link(u), u
for u in ("https://example.or.kr/exam/schedule.do", "https://example.or.kr/receipt/register.do",
          "https://example.or.kr/cnt/c_7003/view.do?seq=104", "https://example.or.kr/info/fee.do",
          "https://example.or.kr/loginguide/exam.do"):
    assert not server.is_unrelated_link(u), u

assert server.dedup_query("https://k.or.kr/cnt/c_7003/view.do?seq=104&seq=104") == "https://k.or.kr/cnt/c_7003/view.do?seq=104"
assert server.dedup_query("https://k.or.kr/a?x=1&y=2") == "https://k.or.kr/a?x=1&y=2"

# -- fetch flow with a fake site --
BODY = "<p>" + "시험 안내 본문입니다. " * 30 + "</p>"
DATED = ("<html><head><title>테스트시험 시행계획 공고</title></head><body><h1>테스트시험 시행계획 공고</h1>"
         "<table><tr><th>구분</th><th>원서접수</th><th>시험일</th></tr>"
         "<tr><td>테스트시험</td><td>27.01.05 ~ 27.01.09</td><td>27.02.01</td></tr></table>" + BODY +
         '<a href="/exam/schedule.do">시험일정</a><a href="/shop/cart">장바구니</a></body></html>')
PLAIN = ("<html><head><title>합격자 발표 안내</title></head><body><h1>합격자 발표 안내</h1>" + BODY +
         '<a href="/exam/schedule.do">시험일정</a></body></html>')
PAGES = {}
calls = []


def fake_static(url, orig, ov):
    calls.append(url)
    html = PAGES.get(url, PLAIN)
    return None, server.parse_page(html), url, False, ""


server._fetch_static = fake_static
server._fetch_plain_bytes = lambda *a, **k: None
server.HEADLESS_AVAILABLE = False
server._polite_wait = lambda *a, **k: None
server.validate_url_or_reason = lambda url, ov=None: None  # 가짜 사이트: DNS·사설 IP 검사 건너뜀
official = {"on": True}
server.is_verified_official = lambda host: official["on"] and host.endswith("example.or.kr")

# A: 날짜 없는 게시판 글은 그 글만 읽고 끝, next_action에 목록 안내
POST = "https://www.example.or.kr/notice/brd/m_1/view.do?seq=10"
calls.clear()
r = server.official_gate(server.fetch_page(POST, "search", "테스트시험", retry=True))
assert calls == [POST], (calls, r)
assert r.get("explore_skipped") == "board_post", r
assert r["next_action"].startswith(server.BOARD_POST_NEXT_ACTION), r["next_action"]

# D: 같은 주소를 시험명·출처 판정만 달리 물으면 내려받기는 한 번, 판단은 매번
DOC = "https://www.example.or.kr/notice/brd/m_1/view.do?seq=11"
PAGES[DOC] = DATED
calls.clear()
a = server.official_gate(server.fetch_page(DOC, "search", "테스트시험"))
b = server.official_gate(server.fetch_page(DOC, "search", "다른시험"))
assert calls.count(DOC) == 1, calls
assert a["exam_matched"] is True and b["exam_matched"] is False, (a.get("exam_matched"), b.get("exam_matched"))
assert a["events"], a
official["on"] = False  # 같은 원본이 이번엔 비공식 사이트로 판정되면 날짜가 지워져야 한다
c = server.official_gate(server.fetch_page(DOC, "search", "테스트시험 2"))
assert calls.count(DOC) == 1, calls
assert not c.get("events"), c.get("events")
official["on"] = True
# retry=True는 원본 캐시도 쓰지 않는다
server.fetch_page(DOC, "search", "테스트시험", retry=True)
assert calls.count(DOC) == 2, calls

# E: 관계없는 경로(장바구니)는 탐색 후보에 안 들어간다
ex = server._Explorer("https://www.example.or.kr/", "https://www.example.or.kr/", "테스트시험",
                      {"example.or.kr"}, {"example.or.kr"}, server.datetime.now(server.KST).date())
ex.add_links([{"href": "/shop/cart", "text": "시험 접수 장바구니"}, {"href": "/exam/schedule.do", "text": "시험일정"}],
             "https://www.example.or.kr/")
assert "https://www.example.or.kr/shop/cart" not in ex.candidates and ex.candidates, ex.candidates

# F: 시간 한도에 닿아 멈추면 explore_stopped와 이유
server.EXPLORE_BUDGET_S = 0
r = server.fetch_page("https://www.example.or.kr/", "search", "없는시험", retry=True)
assert r.get("explore_stopped") == "time" and server.EXPLORE_STOPPED_NOTE in r.get("message", ""), r
print("ok")
