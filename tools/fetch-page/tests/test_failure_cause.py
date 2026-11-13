#!/usr/bin/env python3
"""실패 사례 classification + retry bookkeeping: `python3 tests/test_failure_cause.py`."""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-fail-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

store = server.cache_store
OK = {"success": True, "상태": "읽음", "complete": True, "exam_matched": True}
CASES = [
    (OK, None),
    ({**OK, "complete": False}, "complete=false"),
    ({**OK, "exam_matched": False, "complete": False}, "exam_matched=false"),
    ({"success": True, "상태": "로그인 필요", "message": "로그인 폼이 감지됐습니다"}, "로그인 필요: 로그인 폼이 감지됐습니다"),
    ({"success": False, "message": "요청 실패: https만 허용됩니다"}, None),  # pre-request failure: not a 실패 사례
    ({"success": True, "상태": "읽을 수 없음", "message": "요청 시간이 초과되었습니다"}, "읽을 수 없음: 요청 시간이 초과되었습니다"),
    ({**OK, "complete": False, "status": "다가오는 일정 없음"}, None),  # right exam, no future date: normal
]
for result, want in CASES:
    assert server._failure_cause(result) == want, (result, server._failure_cause(result))

# A failure counts once; retries only stamp last_retry; a full success on retry resolves it.
U, LOGIN = "https://exam.example.or.kr/", CASES[3][0]
server._record_outcome(U, "EXAM", LOGIN)
for _ in range(3):
    server._record_outcome(U, "EXAM", LOGIN, retry=True)
(row,) = store.list_fetch_failures()
assert row["count"] == 1 and row["last_retry"], row
server._record_outcome(U, "EXAM", OK, retry=True)
assert store.list_fetch_failures(unresolved_only=True) == []

# Retry order: never-retried first, then the oldest last_retry.
for u in ("https://a.or.kr/", "https://b.or.kr/", "https://c.or.kr/"):
    server._record_outcome(u, "X", LOGIN)
for u, ts in (("https://a.or.kr/", "2026-11-01T08:00:00+09:00"), ("https://b.or.kr/", "2026-11-03T08:00:00+09:00")):
    store._run("UPDATE fetch_failure SET last_retry = ? WHERE start_url = ?", (ts, u))
order = [f["start_url"] for f in store.list_failures_to_retry()]
assert order == ["https://c.or.kr/", "https://a.or.kr/", "https://b.or.kr/"], order

# exam_matched=false is 소스 교체 필요: kept as unresolved, but never queued for retry.
server._record_outcome("https://other.or.kr/", "X", {**OK, "exam_matched": False, "complete": False})
assert "https://other.or.kr/" in [f["start_url"] for f in store.list_fetch_failures(unresolved_only=True)]
assert "https://other.or.kr/" not in [f["start_url"] for f in store.list_failures_to_retry()]

# A no-upcoming read resolves an earlier failure of the same pair.
server._record_outcome("https://a.or.kr/", "X", {**OK, "complete": False, "status": "다가오는 일정 없음"})
assert "https://a.or.kr/" not in [f["start_url"] for f in store.list_fetch_failures(unresolved_only=True)]
print("ok")
