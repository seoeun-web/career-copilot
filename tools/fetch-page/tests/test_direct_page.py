#!/usr/bin/env python3
"""요청한 주소 읽기 self-check: run `python3 tests/test_direct_page.py` (네트워크 없음).
시작 경로가 있는 시험(의사)에서
1) 첨부 주소 → 시작 경로 없이 그 파일
2) 첫 화면이 아닌 일반 페이지 → 링크 탐색 없이 그 한 장, 날짜 0개일 때만 시작 경로
3) 첫 화면 → 지금처럼 시작 경로"""
import os
import sys
import tempfile

os.environ["OFFICIAL_DATA_DIR"] = tempfile.mkdtemp(prefix="fp-od-")
os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-direct-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

K = "https://www.kuksiwon.or.kr"
PDF, DATED, EMPTY, OTHER = (K + "/infoOpen/down.do?data_seq=67&serial=9", K + "/notice/brd/m_51/list.do?seq=51",
                            K + "/subcnt/c_3/1/view.do?seq=7", K + "/exam/other.do")
SEED = S.get_seed_route("의사", None)["url"]
y = S.datetime.now(S.KST).year + 1
LINK = f'<a href="{OTHER}">의사 시험일정 안내</a>'
PAGES = {
    DATED: f"<html><head><title>의사 공지</title></head><body><h1>의사 국가시험</h1><p>원서접수: {y}.03.02 ~ {y}.03.06</p>"
           f"<p>시험일: {y}.04.10</p>{LINK}</body></html>",
    EMPTY: f"<html><head><title>의사 시험정보</title></head><body><h1>의사 시험정보</h1><p>{'시험 안내 문장입니다. ' * 20}</p>{LINK}</body></html>",
}
SEED_HTML = (f"<html><head><title>직종별 시험정보</title></head><body><h1>시험일정</h1><table><tr><th>구분</th><th>원서접수</th><th>시험일</th></tr>"
             f"<tr><td>의사 필기</td><td>{y}-09-01 ~ {y}-09-05</td><td>{y}-11-20</td></tr></table></body></html>")
static, plain = [], []


def fake_static(url, orig, ov):
    static.append(url)
    if url == PDF:
        return None, None, url, False, "HTML 응답이 아닙니다 (application/pdf)"
    return None, S.parse_page(PAGES.get(url, "<html><body>본문</body></html>")), url, False, ""


class FakeResp:
    headers = type("H", (), {"get_content_charset": lambda self: None})()

    def __init__(self, url):
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def geturl(self):
        return self.url

    def read(self, n=-1):
        return b"%PDF"


S._fetch_static = fake_static
S._fetch_plain_bytes = lambda url, *a, **k: plain.append(url) or SEED_HTML.encode()
S._opener = lambda no_redirect=False: type("O", (), {"open": staticmethod(lambda req, timeout=None: FakeResp(req.full_url))})()
S._documents.extract_document = lambda body: ("pdf", f"2 시험일정 등\n접수기간\n{y}. 7. 20.(월) 09:00\n~ 7. 24.(금) 18:00\n{y}. 9. 1.(화)\n", False)
S._polite_wait = lambda *a, **k: None
S.validate_url_or_reason = lambda url, ov=None: None
S.HEADLESS_AVAILABLE = False


def call(url):
    static.clear(), plain.clear()
    return S.official_gate(S.fetch_page(url, "official", "의사", retry=True))


# 1) 첨부: 그 파일만, 시작 경로 안 감
r = call(PDF)
assert r["method"] == "pdf" and {e["start"] for e in r["events"]} >= {f"{y}-07-20", f"{y}-09-01"}, r
assert static == [PDF] and plain == [], (static, plain)

# 2) 날짜가 있는 일반 페이지: 그 한 장만 (링크 탐색·시작 경로 없음)
r = call(DATED)
assert any(e["start"] == f"{y}-04-10" for e in r["events"]) and r["method"] == "html", r
assert static == [DATED] and plain == [] and "attempts" not in r, (static, plain)

# 2) 날짜 0개인 일반 페이지: 링크 탐색 없이 시작 경로로, attempts에 남김
r = call(EMPTY)
assert static == [EMPTY] and plain == [SEED], (static, plain)
assert any(e["start"] == f"{y}-11-20" for e in r["events"]), r
assert [(a["method"], a["ok"]) for a in r["attempts"]] == [("요청한 페이지", False), ("시작 경로", True)], r["attempts"]

# 3) 첫 화면: 지금처럼 시작 경로부터
r = call(K + "/")
assert plain == [SEED] and static == [] and r.get("explore_skipped") == "seed", (static, plain, r.get("explore_skipped"))

# 시작 경로 주소 자체로 불러도 시작 경로
r = call(SEED)
assert plain == [SEED] and r.get("explore_skipped") == "seed", (plain, r.get("explore_skipped"))
print("direct page OK")
