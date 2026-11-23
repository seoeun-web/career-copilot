"""검색으로 찾은 출처도 학습 경로로 저장하고, 다음엔 시험명만으로 그 출처를 읽는다 (네트워크 없음)."""
import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-learn-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

store = S.cache_store

# 1) search call on an official page → learned; user-given link → never
S._maybe_learn("국가직 7급 공채", "search", True, "https://www.mpm.go.kr/mpm/etc/yearlySchedule/", "html", True, None)
assert store.get_learned_route("국가직 7급 공채")["url"] == "https://www.mpm.go.kr/mpm/etc/yearlySchedule/"
S._maybe_learn("블로그 시험", "search", False, "https://blog.example.com/x", "html", True, None)
assert store.get_learned_route("블로그 시험") is None  # 공식·likely가 아니면 저장 안 함
S._maybe_learn("사용자 링크 시험", "user", True, "https://www.mpm.go.kr/a", "html", True, None)
assert store.get_learned_route("사용자 링크 시험") is None

# 2) exam_name only → reads the learned source as official; none → no_route without fetching
seen = []
S._fetch_page = lambda url, st, name, rank: seen.append((url, st, name)) or {"success": True}
S._record_outcome = S._store_response = lambda *a, **k: None
S._cached_response = lambda *a, **k: None
assert S.fetch_page(None, exam_name="국가직 7급 공채")["success"]
assert seen == [("https://www.mpm.go.kr/mpm/etc/yearlySchedule/", "official", "국가직 7급 공채")]
r = S.fetch_page("", exam_name="없는 시험")
assert r["status"] == "no_route" and "naver_search" in r["message"] and len(seen) == 1
print("ok")

# 3) a learned *.go.kr route (official, but not on the allowlist) is readable
import importlib
S2 = importlib.reload(S)
got = []
S2._fetch_plain_bytes = lambda url, m="GET", allowed=None: got.append(allowed) or None
ex = S2._Explorer("https://www.mpm.go.kr/a", "https://www.mpm.go.kr/a", "x", set(), None, __import__("datetime").date.today(), None)
ex.visit_learned({"url": "https://www.mpm.go.kr/mpm/etc/yearlySchedule/", "method": "html"})
assert got == [{"mpm.go.kr"}], got
print("ok go.kr route")
