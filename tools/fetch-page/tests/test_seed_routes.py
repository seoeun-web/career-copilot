#!/usr/bin/env python3
"""시작 경로(config/seed_routes.json) 자체 점검: run `python3 tests/test_seed_routes.py`."""
import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-seed-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

NA = S.SEED_ROUTES[S.learned_route_key("간호사")]["next_action"]
assert NA.startswith("다음 회차는 아직 공고되지 않았어요") and "m_51/list.do?seq=51" in NA
assert S.get_seed_route("의사 국가시험 93회", "https://www.kuksiwon.or.kr/")["url"].endswith("c_2/1/view.do?seq=7")
assert S.get_seed_route("의사 국가시험 실기시험", None)["url"].endswith("c_3/1/view.do?seq=7")
assert S.get_seed_route("간호사", "https://blog.example.com/x") is None  # 다른 사이트를 물으면 안 씀
assert S.get_seed_route("간호조무사", None) is None  # 보류
assert S.get_seed_route("응급구조사 2급", "https://www.kuksiwon.or.kr/notice/brd/m_51/view.do?seq=3977") is None  # 공고 글은 그 글

# 지난 회차만 있는 시작 경로 페이지: 탐색 없이 그 페이지 일정 + 공고 목록 안내, exam_matched true
PAST = ("<html><head><title>직종별 시험정보</title></head><body><h1>시험일정</h1><table><tr><th>구분</th><th>원서접수</th><th>시험일</th></tr>"
        "<tr><td>제67회</td><td>2026-10-13 ~ 2026-10-20</td><td>2027-01-22</td></tr></table></body></html>")
S._fetch_plain_bytes = lambda *a, **k: PAST.encode()
static = []
S._fetch_static = lambda url, orig, ov: static.append(url) or (None, None, url, False, "x")
S.validate_url_or_reason = lambda url, ov=None: None
S.HEADLESS_AVAILABLE = False
today = S.datetime.now(S.KST).date()

r = S.official_gate(S.fetch_page("https://www.kuksiwon.or.kr/", "official", "간호사", retry=True))
if today > S.date(2027, 1, 22):
    raise SystemExit("fixture date passed; move it forward")
# 다가오는 시험일이 있으면 시작 경로 페이지가 답: 사이트 탐색 없음
assert static == [] and r.get("explore_skipped") == "seed" and r["exam_matched"] is True and r["events"], r
static.clear()

PAST2 = PAST.replace("2027-01-22", "2026-01-23").replace("2026-10-13 ~ 2026-10-20", "2025-10-13 ~ 2025-10-20")
S._fetch_plain_bytes = lambda *a, **k: PAST2.encode()
r = S.official_gate(S.fetch_page("https://www.kuksiwon.or.kr/", "official", "간호사", retry=True))
assert static == [], static  # 사이트 탐색 안 함
assert r["exam_matched"] is True and r["events"], r  # 지난 회차 일정은 그대로
assert r["next_action"] == NA and r.get("explore_skipped") == "seed_no_upcoming", r
assert S.get_learned_route("간호사") is None  # 시작 경로 페이지는 학습 경로로 따로 저장하지 않음

# 공식 판정·비공식 날짜 제거는 그대로: 같은 페이지가 비공식으로 판정되면 날짜가 지워진다
S.is_verified_official = lambda host: False
r = S.official_gate(S.fetch_page("https://www.kuksiwon.or.kr/", "official", "간호사", retry=True))
assert not r.get("events"), r.get("events")
print("ok seed")
