#!/usr/bin/env python3
"""Failure kinds + 점검 불가 split (no network): `python3 tests/test_failure_kind.py`."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import regression  # noqa: E402

K = regression.failure_kind
assert K("요청 실패: 도메인을 확인할 수 없습니다") == "DNS 실패"
assert K("<urlopen error [Errno -3] Temporary failure in name resolution>") == "DNS 실패"
assert K("읽을 수 없음: 요청 시간이 초과되었습니다") == "시간 초과"
assert K("HTTP 오류 (status=404)") == "4xx"
assert K("접근 권한이 필요합니다 (HTTP 403)") == "4xx"
assert K("HTTP 오류 (status=503)") == "5xx"
assert K("호출 실패: <urlopen error [Errno 111] Connection refused>") == "연결 실패"
assert K("읽을 수 없음: 일정을 찾지 못했습니다") == "기타"


class FakeStore:
    def __init__(self, urls):
        self.rows = [{"exam_name": f"E{i}", "start_url": u, "count": 1, "cause": "c"} for i, u in enumerate(urls)]
        self.stamped, self.resolved = [], []

    def list_failures_to_retry(self):
        return self.rows

    def mark_fetch_retry(self, e, u):
        self.stamped.append(u)

    def resolve_fetch_failure(self, e, u):
        self.resolved.append(u)


DNS = {"success": False, "message": "요청 실패: 도메인을 확인할 수 없습니다"}
NOT_FOUND = {"success": True, "상태": "읽을 수 없음", "message": "HTTP 오류 (status=404)"}

# DNS fails on 2+ different hosts at once → 점검 불가, last_retry not stamped (stays first in the queue).
s = FakeStore(["https://a.or.kr/", "https://b.or.kr/x", "https://c.or.kr/"])
res = {"https://a.or.kr/": DNS, "https://b.or.kr/x": DNS, "https://c.or.kr/": NOT_FOUND}
out = regression.retry_failures(s, [], lambda u, e, retry=False: (res[u], 0), "2026-11-11")
assert [o["unverifiable"] for o in out] == [True, True, False], out
assert [o["kind"] for o in out] == ["DNS 실패", "DNS 실패", "4xx"], out
assert s.stamped == ["https://c.or.kr/"], s.stamped

# Retry that now reads the right exam with nothing upcoming → resolved as 정상, not a failure.
s = FakeStore(["https://n.or.kr/"])
none = {"success": True, "상태": "읽음", "exam_matched": True, "complete": False, "status": "다가오는 일정 없음", "events": []}
out = regression.retry_failures(s, [], lambda u, e, retry=False: (none, 0), "2026-11-11")
assert out[0]["now"] == "정상: 다가오는 일정 없음" and s.resolved == ["https://n.or.kr/"], (out, s.resolved)
assert not out[0]["sites_yaml_후보"]

# Two DNS failures on the same host are one site, not an environment problem.
s = FakeStore(["https://a.or.kr/", "https://a.or.kr/y"])
out = regression.retry_failures(s, [], lambda u, e, retry=False: (DNS, 0), "2026-11-11")
assert not any(o["unverifiable"] for o in out) and len(s.stamped) == 2, (out, s.stamped)

# Regression rows: local server down for every site → 점검 불가.
rows = [{"name": n, "ok": False, "why": "호출 실패: <urlopen error [Errno 111] Connection refused>"} for n in ("A", "B")]
rows.append({"name": "C", "ok": True, "why": ""})
regression.mark_unverifiable(rows, "why", "name")
assert [r["unverifiable"] for r in rows] == [True, True, False] and rows[2]["kind"] is None, rows

# An "unavailable" site whose call failed reports the call error (so it can be 점검 불가), not "returned a schedule".
down = {"success": False, "message": "호출 실패: <urlopen error [Errno 111] Connection refused>"}
assert regression.judge(down, {"unavailable": True}, "2026-11-11") == (False, down["message"])
assert regression.judge({"success": True, "상태": "읽을 수 없음"}, {"unavailable": True}, "2026-11-11") == (True, "")

print("ok")

# Weekly report: Notion re-sync log → per-document failure counts, only runs inside the period.
import json as _json, tempfile as _tf  # noqa: E401,E402
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import weekly_report  # noqa: E402

log = os.path.join(_tf.mkdtemp(prefix="ns-"), "n.jsonl")
with open(log, "w", encoding="utf-8") as f:
    for at, ok in (("2026-11-01T07:30:00+09:00", False), ("2026-11-05T07:30:00+09:00", False), ("2026-11-06T07:30:00+09:00", True)):
        f.write(_json.dumps({"ran_at": at, "rows": [{"name": "프로필", "ok": ok, "why": "HTTP 404"}, {"name": "P1", "ok": True, "why": ""}]}) + "\n")
    f.write("not json\n")
ns = weekly_report.notion_sync_summary("2026-11-04T00:00:00+09:00", "2026-11-11T00:00:00+09:00", log)
assert ns["runs"] == 2 and ns["failed"] == [{"name": "프로필", "count": 1, "why": "HTTP 404", "last_at": "2026-11-05T07:30:00+09:00"}], ns
assert weekly_report.notion_sync_summary("a", "b", log + ".missing") == {"runs": 0, "failed": []}
print("ok notion")
