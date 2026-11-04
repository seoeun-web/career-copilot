#!/usr/bin/env python3
"""approve_domain.py --auto rules on a scratch DB: `python3 tests/test_auto_register.py`."""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-auto-"), "c.db")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import approve_domain as ad  # noqa: E402
import official  # noqa: E402
from datetime import date  # noqa: E402

store = ad.store
CFG = official.load_config()
EV = [{"row": "제10회", "label": "시험일", "start": "2026-12-05", "end": "2026-12-05"}]


def success(domain, days, title="Home | TOPCIT", events=EV, exam="TOPCIT"):
    for d in range(days):
        store.record_official_success(domain, exam, 9, ["+3 도메인에 시험명 영문 표기"], title, events)
        store._run("UPDATE official_candidate SET last_success_day = ? WHERE domain = ?", (f"2026-10-0{d + 1}", domain))


def cache_row(exam, source, row, label, start):
    store.upsert_cache_entry(exam_name=exam, group="", group_hint="", row=row, label=label, start=start, end=start,
                             text="", source=source, year_known=True)


def news(exam, dates):
    """Fake Naver results: one news snippet per date, naming the exam."""
    return [{"제목": f"{exam} 시험일 {d}", "요약": "", "링크": "https://news.example.com/a"} for d in dates]


def auto(search_hits=()):
    return ad.run_auto(CFG, tls_check=lambda d: True, search=lambda exam, domain: news(exam, search_hits))


def registered():
    return set(store.list_approved_domains())


# 3-day condition: 2 days is not enough, the 3rd day registers (search confirms a date).
success("topcit.or.kr", 2)
assert auto(["2026-12-05"])["registered"] == []
success("topcit.or.kr", 1)
store._run("UPDATE official_candidate SET success_days = 3 WHERE domain = 'topcit.or.kr'")
r = auto(["2026-12-05"])
assert [x["domain"] for x in r["registered"]] == ["topcit.or.kr"], r
row = store.get_official_candidate("topcit.or.kr")
assert row["source"] == "auto" and row["approved_at"], row
assert store.in_probation("topcit.or.kr", CFG["probation_days"])

# No other source agrees -> not registered.
success("quiet-exam.or.kr", 3, title="QUIET 시험", exam="QUIET")
store._run("UPDATE official_candidate SET success_days = 3 WHERE domain = 'quiet-exam.or.kr'")
assert auto()["registered"] == [] and "quiet-exam.or.kr" not in registered()

# Bad TLS -> not registered.
assert ad.run_auto(CFG, tls_check=lambda d: False, search=lambda e, d: news(e, ["2026-12-05"]))["registered"] == []

# Search shows only a different date -> "uncertain", not a match (and never a conflict).
success("other-date.or.kr", 3, title="ODATE 시험", exam="ODATE")
store._run("UPDATE official_candidate SET success_days = 3 WHERE domain = 'other-date.or.kr'")
assert "other-date.or.kr" not in [x["domain"] for x in auto(["2026-12-07"])["registered"]]
store._run("DELETE FROM official_candidate WHERE domain = 'other-date.or.kr'")  # keep later steps independent
r = official.compare_with_search([{**EV[0], "exam_name": "ODATE"}], news("ODATE", ["2026-12-07"]), "ODATE", date(2026, 11, 4))
assert r["match"] == [] and len(r["uncertain"]) == 1, r
# A snippet about another exam, or on the candidate's own domain, is ignored.
assert official.search_events(news("TOEIC", ["2026-12-05"]), "ODATE", date(2026, 11, 4)) == []
own = [{"제목": "ODATE 시험일 2026-12-05", "요약": "", "링크": "https://www.other-date.or.kr/n"}]
assert official.search_events(own, "ODATE", date(2026, 11, 4), "other-date.or.kr") == []

# denylist: a blog / an academy title never registers, even with everything else true.
for dom, title in [("tistory.com", "TOPCIT 일정"), ("topcit-prep.co.kr", "TOPCIT 학원")]:
    success(dom, 3, title=title)
    store._run("UPDATE official_candidate SET success_days = 3 WHERE domain = ?", (dom,))
r = auto(["2026-12-05"])
assert [x["domain"] for x in r["registered"]] == ["quiet-exam.or.kr"], r  # the earlier one, now confirmed
assert not {"tistory.com", "topcit-prep.co.kr"} & registered()

# Conflict: another source (보관함, other domain) has the same 회차/항목 on another date -> revoked.
cache_row("TOPCIT", "https://other.go.kr/s", "제10회", "시험일", "2026-12-12")
r = auto()
assert [x["domain"] for x in r["revoked"]] == ["topcit.or.kr"], r
row = store.get_official_candidate("topcit.or.kr")
assert row["revoked_at"] and "충돌" in row["revoke_reason"], row
assert "topcit.or.kr" not in registered()

# 3 consecutive failures -> revoked; a success in between resets the count.
store.register_official_domain("flaky.or.kr", "manual", ["수동 승인"])
for _ in range(2):
    store.record_official_failure("flaky.or.kr")
store.record_official_success("flaky.or.kr", "FLAKY", 9, [], "", [])
store.record_official_failure("flaky.or.kr")
assert auto()["revoked"] == []
store.record_official_failure("flaky.or.kr")
store.record_official_failure("flaky.or.kr")
r = auto()
assert [x["reason"] for x in r["revoked"]] == ["3회 연속 실패"], r

# Manual registration is not on probation.
assert not store.in_probation("flaky.or.kr", CFG["probation_days"])

# --- comparison rules (official.compare_sources) ---
T = date(2026, 11, 4)


def cmp(cand, other):
    r = official.compare_sources(cand, other, T)
    return len(r["match"]), len(r["conflict"]), len(r["incomparable"])


ev = lambda exam, row, label, start, end=None: {"exam_name": exam, "row": row, "label": label, "start": start, "end": end or start}  # noqa: E731
# alias + same kind + same date = match, whatever the label wording
assert cmp([ev("토익", "", "정기시험", "2026-12-20")], [ev("TOEIC", "", "시험일", "2026-12-20")]) == (1, 0, 0)
# same 회차, different date = conflict
assert cmp([ev("TOEIC", "제586회", "시험일", "2026-12-20")], [ev("TOEIC", "586회", "시험일자", "2026-12-27")]) == (0, 1, 0)
# no 회차: nearest future dates within ±3 days = same round -> conflict; 5 days apart -> incomparable
assert cmp([ev("TOEIC", "", "시험일", "2026-12-20")], [ev("TOEIC", "", "시험일", "2026-12-22")]) == (0, 1, 0)
assert cmp([ev("TOEIC", "", "시험일", "2026-12-20")], [ev("TOEIC", "", "시험일", "2026-12-25")]) == (0, 0, 1)
# registration range -> 접수 시작 + 접수 마감, compared separately
assert cmp([ev("TOEIC", "", "원서접수", "2026-11-20", "2026-11-27")],
           [ev("TOEIC", "", "접수기간", "2026-11-20", "2026-11-28")]) == (1, 1, 0)
# different kind or different exam = incomparable
assert cmp([ev("TOEIC", "", "합격자발표", "2026-12-30")], [ev("TOEIC", "", "시험일", "2026-12-30")]) == (0, 0, 1)
assert cmp([ev("HSK 지필", "", "시험일", "2026-12-20")], [ev("HSK IBT", "", "시험일", "2026-12-20")]) == (0, 0, 1)
assert cmp([ev("TOEIC 스피킹", "", "시험일", "2026-11-07")], [ev("TOEIC", "", "시험일", "2026-11-08")]) == (0, 0, 1)
assert official.same_exam("SQLD", "SQL개발자") and official.same_exam("토익", "TOEIC")

# --- "www." rows are merged into the base domain (approve_domain.normalize_stored_domains) ---
store.register_official_domain("www.merge.or.kr", "manual", ["수동 승인"])
store.record_official_success("merge.or.kr", "MERGE", 9, [], "", [])
store.record_official_failure("merge.or.kr")
assert ad.normalize_stored_domains() == 1
row = store.get_official_candidate("merge.or.kr")
assert row["approved_at"] and row["source"] == "manual" and store.get_official_candidate("www.merge.or.kr") is None, row
assert ad.normalize_stored_domains() == 0  # idempotent
assert ad.base_domain("https://www.topcit.or.kr/a") == "topcit.or.kr" == ad.base_domain("WWW.topcit.or.kr")
print("ok")
