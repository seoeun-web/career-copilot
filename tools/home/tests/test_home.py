#!/usr/bin/env python3
"""관심 분야 추출 / 다음 행동 제안 rules: `python3 tests/test_home.py`."""

import os
import sys
import tempfile
from datetime import date

os.environ["HOME_DATA_DIR"] = tempfile.mkdtemp(prefix="home-test-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import home as H  # noqa: E402

# --- extract_interests -------------------------------------------------------
texts = [
    "제584회 TOEIC 접수 시험 접수 정기접수: 2026.10.12 응시료 결제: 내일 할 예정",
    "한자능력검정 시험 기타 시험 시간: 11:00",
    "데이터분석 스터디 정리 — 파이썬으로 데이터분석 실습 https://example.com/데이터분석",
    "데이터분석 포트폴리오에서 파이썬 프로젝트",
    "백엔드 인턴 지원 [채용 공고](https://example.com/x) 백엔드",
    "AI 공부, AI 서비스 기획",
]
got = H.extract_interests(texts, exam_names=["한자능력검정"])
# exams -> one 상위 분야; URL/stopwords/numbers/particles ignored; ≥2 mentions only; ties first-seen.
assert got == ["데이터분석", "자격·어학", "파이썬", "백엔드", "AI"], got
assert "시험" not in got and "접수" not in got and "584회" not in got
assert H.extract_interests(["딱 한 번 나오는 단어"]) == []
assert len(H.extract_interests(["가나 다라 마바 사아 자차 카타"] * 2)) == 5  # capped at 5

# --- pinned / blocked --------------------------------------------------------
d = {"auto": ["데이터분석", "자격·어학", "파이썬"], "pinned": [], "blocked": []}
d = H.apply_interest_action(d, "pin", "UX 디자인")
d = H.apply_interest_action(d, "block", "파이썬")
assert H.effective_interests(d) == ["UX 디자인", "데이터분석", "자격·어학"]
d = H.apply_interest_action(d, "block", "UX 디자인")  # block wins over an earlier pin
assert "UX 디자인" not in H.effective_interests(d) and d["pinned"] == []
d = H.apply_interest_action(d, "unblock", "파이썬")
assert "파이썬" in H.effective_interests(d)
for bad in (("drop", "x"), ("pin", ""), ("pin", "가" * 21), ("pin", None)):
    try:
        H.apply_interest_action(d, *bad)
    except ValueError:
        pass
    else:
        raise AssertionError(bad)
H.save_interests(d)
assert H.load_interests()["blocked"] == d["blocked"]
assert oct(os.stat(H.INTERESTS_PATH).st_mode & 0o777) == "0o600"

# --- suggest -----------------------------------------------------------------
today = date(2026, 11, 5)
schedule = [{"title": "제584회 TOEIC 접수", "memo": "응시료 결제", "start": "2026-11-18"}]
cache = [
    {"exam_name": "TOEIC", "label": "접수기간", "start": "2026-11-10"},     # already in 일정 DB
    {"exam_name": "GTQ", "label": "인터넷접수", "start": "2026-11-18"},     # within 14 days -> rule 1
    {"exam_name": "TEPS", "label": "정기접수", "start": "2026-11-30"},      # > 14 days
    {"exam_name": "SQLD", "label": "시험일", "start": "2026-11-08"},        # not a registration
]
s = H.suggest(today, schedule, [], cache, ["자격·어학", "데이터분석"])
assert [x["rule"] for x in s] == ["registration", "activity", "goal"], s
assert s[0]["title"] == "GTQ 접수 일정 저장하기" and "2026-11-18" in s[0]["prompt"]
assert s[1]["title"] == "자격·어학 관련 활동 기록 남기기"
assert all(x["prompt"] for x in s) and len(s) <= 3

# Rules switched off one by one.
notes = [{"title": "TOEIC 공부 기록", "text": "데이터분석 공부", "created_time": "2026-10-20T09:00:00Z"}]
schedule_goal = [{"title": "제584회 TOEIC 접수", "memo": "목표 900점", "start": "2026-11-18"}]
assert H.suggest(today, schedule_goal, notes, [], ["자격·어학", "데이터분석"]) == []
old = [{"title": "옛 노트", "text": "", "created_time": "2026-09-01T00:00:00Z"}]
s = H.suggest(today, [], old, [], [])
assert [x["rule"] for x in s] == ["recap"] and "30일" in s[0]["reason"]
assert H.suggest(today, [], [], [], [])[0]["reason"] == "아직 작성한 노트가 없어요"

# --- upcoming_schedule -------------------------------------------------------
rows = [
    {"title": "진행 중", "date": {"start": "2026-11-01", "end": "2026-11-07"}},
    {"title": "지난", "date": {"start": "2026-10-01"}},
    {"title": "30일 안", "date": {"start": "2026-12-05"}},
    {"title": "너무 먼", "date": {"start": "2026-12-06"}},
]
assert [r["title"] for r in H.upcoming_schedule(rows, today)] == ["진행 중", "30일 안"]

# --- news dedup --------------------------------------------------------------
seen = set()
res = [{"제목": "a", "언론사링크": "https://www.news.com/1", "발행일": "2026-11-04"},
       {"제목": "a2", "언론사링크": "https://www.news.com/1"},
       {"제목": "bad", "언론사링크": "javascript:alert(1)"}]
assert [n["press"] for n in H.news_items(res, seen)] == ["news.com"]
assert H.news_items(res, seen) == []  # already shown under another field
res = [{"제목": "취업 특강 개최", "언론사링크": "https://n.kr/1"}, {"제목": "토익 시험 개편", "언론사링크": "https://n.kr/2"}]
assert [n["title"] for n in H.news_items(res, set(), terms=["자격증", "토익"])] == ["토익 시험 개편"]
print("ok")

# --- 접수 타임라인 (8주) --------------------------------------------------------
today = date(2026, 11, 11)
cache = [
    {"exam_name": "A", "label": "접수기간", "start": "2026-11-05", "end": "2026-11-14"},   # running → kept
    {"exam_name": "A", "label": "원서접수", "start": "2026-11-05", "end": "2026-11-14"},   # same bar → deduped
    {"exam_name": "B", "label": "시험일", "start": "2026-11-20", "end": "2026-11-20"},     # not a 접수 → dropped
    {"exam_name": "C", "label": "정기접수", "start": "2027-01-10", "end": "2027-01-12"},   # past 8 weeks → dropped
    {"exam_name": "D", "label": "인터넷접수", "start": "2026-10-01", "end": "2026-11-01"},  # ended → dropped
    {"exam_name": "E", "label": "추가접수", "start": "2026-12-01", "end": None},           # single day → kept
    {"exam_name": "F", "label": "접수", "start": "2026-11-30", "end": "2026-12-02", "year_known": False},  # guessed year → dropped
]
cache.append({"exam_name": "A", "label": "접수 취소 기간", "start": "2026-11-06", "end": "2026-11-20"})  # not a 접수 → dropped
cache.append({"exam_name": "A", "label": "추가접수", "start": "2026-11-25", "end": "2026-11-26"})       # 2nd period, same row
tl = H.registration_timeline(cache, today)
assert [t["exam"] for t in tl] == ["A", "E"], tl
assert [(p["start"], p["end"]) for p in tl[0]["periods"]] == [("2026-11-05", "2026-11-14"), ("2026-11-25", "2026-11-26")], tl
assert tl[1]["periods"] == [{"label": "추가접수", "start": "2026-12-01", "end": "2026-12-01"}]
assert len(H.registration_timeline(cache, today, limit=1)) == 1
ov = [{"exam_name": "W", "label": "접수기간", "start": f"2026-11-{d:02d}", "end": f"2026-11-{d + 9:02d}"} for d in (10, 15, 20)]
ov.append({"exam_name": "W", "label": "접수기간", "start": "2026-12-01", "end": "2026-12-03"})  # gap → separate
assert [(p["start"], p["end"]) for p in H.registration_timeline(ov, today)[0]["periods"]] == [("2026-11-10", "2026-11-29"), ("2026-12-01", "2026-12-03")]
print("ok timeline")
