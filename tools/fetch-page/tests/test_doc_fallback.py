#!/usr/bin/env python3
"""첨부에서 날짜가 0개일 때만 이미 있는 다른 방법으로 한 번 더 읽기 self-check: run `python3 tests/test_doc_fallback.py` (네트워크 없음).
- sections 모드: 첨부에서 제목을 못 찾으면 같은 본문에서 날짜(events)
- 일정 모드: 첨부 날짜 0개 → 같은 본문을 제목별 본문(sections)으로
- HWP·HWPX 실패 → 같은 공고의 같은 이름 PDF
- 날짜를 이미 찾았으면 attempts 없이 지금과 같다"""
import os
import sys
import tempfile

os.environ["OFFICIAL_DATA_DIR"] = tempfile.mkdtemp(prefix="fp-od-")
os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-docfb-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import date  # noqa: E402

import server  # noqa: E402

BODIES = {}  # url -> bytes the fake server returns
TEXTS = {}   # body -> (kind, text, image_only)


class FakeResp:
    def __init__(self, url):
        self.url, self.headers = url, type("H", (), {"get_content_charset": lambda self: None})()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def geturl(self):
        return self.url

    def read(self, n=-1):
        return BODIES[self.url]


server._opener = lambda no_redirect=False: type("O", (), {"open": staticmethod(lambda req, timeout=None: FakeResp(req.full_url))})()
server._documents.extract_document = lambda body: TEXTS.get(body, (None, None, False))
server._fetch_static = lambda url, orig, ov: (None, None, url, False, "HTML 응답이 아닙니다 (application/pdf)")
server._fetch_plain_bytes = lambda *a, **k: None
server._polite_wait = lambda *a, **k: None
server.HEADLESS_AVAILABLE = False
server.validate_url_or_reason = lambda url, ov=None: None
server.is_verified_official = lambda host: host.endswith("example.or.kr")

LONG = "이 시험의 시행 방법과 응시자 유의사항이 길게 이어지는 문장입니다. " * 2
TABLE = LONG + "\n2 시험일정 등\n응시원서\n접수기간\n시험기간\n2027. 7. 20.(월) 09:00\n~ 7. 24.(금) 18:00\n2027. 9. 1.(화)\n※ 총 40일간\n"  # 실제 PDF 표처럼 짧은 줄만
NO_DATES = "1. 시험 일정\n" + LONG + "\n" + LONG + "\n2. 원서 접수\n" + LONG + "\n"

# 1) sections 모드, PDF에서 제목을 못 찾음 → 같은 본문에서 날짜
U = "https://www.example.or.kr/down.do?seq=1"
BODIES[U] = b"%PDF table"
TEXTS[b"%PDF table"] = ("pdf", TABLE, False)
r = server.read_sections(U, ["시험 일정"])
assert r["상태"] == "읽음" and r["missing"] == ["시험 일정"], r
assert {e["start"] for e in r["events"]} >= {"2027-07-20", "2027-09-01"}, r["events"]
assert [a["ok"] for a in r["attempts"]] == [False, True] and "events에 넣었습니다" in r["message"], r["attempts"]

# 2) sections 모드, 제목을 다 찾음 → 지금과 같음 (events 없음, attempts 없음)
TEXTS[b"%PDF table"] = ("pdf", NO_DATES, False)
r = server.read_sections(U, ["시험 일정", "원서 접수"])
assert not r["missing"] and r["events"] == [] and "attempts" not in r, r

# 3) sections 모드, HWP 본문을 못 읽음 → 실패 이유를 attempts에
TEXTS[b"%PDF table"] = ("hwp", None, False)
r = server.read_sections(U, ["시험 일정"])
assert r["상태"] == "읽을 수 없음" and r["attempts"] == [{"method": "hwp", "ok": False, "reason": "본문 글자를 읽지 못했습니다"}], r

# 4) 일정 모드, PDF 날짜 0개 → 같은 본문을 제목별 본문으로
D = "https://www.example.or.kr/plan.pdf"
BODIES[D] = b"%PDF nodates"
TEXTS[b"%PDF nodates"] = ("pdf", NO_DATES, False)
r = server.official_gate(server.fetch_page(D, retry=True))
assert r["상태"] == "읽음" and {s["keyword"] for s in r["sections"]} >= {"시험 일정", "원서 접수"}, r
assert [a["ok"] for a in r["attempts"]] == [False, True] and r["events"] == [], r["attempts"]

# 5) 일정 모드, 날짜를 찾음 → attempts·sections 없음 (지금과 같음)
D2 = "https://www.example.or.kr/plan2.pdf"
BODIES[D2] = b"%PDF dated"
TEXTS[b"%PDF dated"] = ("pdf", TABLE, False)
r = server.official_gate(server.fetch_page(D2, retry=True))
assert r["events"] and "attempts" not in r and "sections" not in r, r

# 6) HWP 실패 → 같은 공고의 같은 이름 PDF, 이름이 다른 PDF는 안 읽음
ex = server._Explorer("https://www.example.or.kr/notice.do", "https://www.example.or.kr/notice.do", None,
                      {"example.or.kr"}, None, date(2026, 12, 8))
H, P, OTHER = ("https://www.example.or.kr/f?n=1", "https://www.example.or.kr/f?n=2", "https://www.example.or.kr/f?n=3")
BODIES.update({H: b"HWP", P: b"%PDF dated", OTHER: b"%PDF other"})
TEXTS[b"HWP"] = ("hwp", None, False)
ex.candidates = {H: {"score": 9, "text": "붙임 시행계획 공고문.hwp", "doc": True},
                 OTHER: {"score": 8, "text": "별첨 유의사항.pdf", "doc": True},
                 P: {"score": 5, "text": "붙임 시행계획 공고문.pdf", "doc": True}}
ex.visit(H, doc_hint=True)
assert [(a["method"], a["ok"]) for a in ex.attempts] == [("hwp", False), ("같은 공고의 PDF", True)], ex.attempts
assert ex.best_page() and ex.best_page()["url"] == P and OTHER not in ex.visited_urls, ex.visited_urls

# 7) 같은 이름 PDF가 없으면 그 이유만 남기고 끝
ex.attempts.clear()
ex.pages.clear()
ex.visited_urls = set()
ex.candidates = {H: {"score": 9, "text": "붙임 시행계획 공고문.hwp", "doc": True}}
ex.visit(H, doc_hint=True)
assert ex.attempts[-1] == {"method": "같은 공고의 PDF", "ok": False, "reason": "같은 이름의 PDF 첨부가 없음"}, ex.attempts
print("doc fallback OK")
