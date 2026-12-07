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
assert S.get_learned_route("국가직 7급 공채")["url"] == "https://www.mpm.go.kr/mpm/etc/yearlySchedule/"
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

# 3) 시험명 정규화: 회차·연도·'국가시험'은 빼고, 실기·필기·차수·급수는 구분을 남긴다
K = S.learned_route_key
assert K("의사 국가시험 93회") == K("의사 93회") == K("의사") == K("2027년도 의사 국가시험") == "의사"
assert K("의사 국가시험 실기시험") == K("의사 실기") == "의사 실기"
assert K("2급 응급구조사") == K("응급구조사 2급") == "응급구조사 2급"
assert len({K("의사 실기"), K("의사 필기"), K("의사")}) == 3
assert len({K("응급구조사 1급"), K("응급구조사 2급")}) == 2
assert len({K("청소년지도사 1차"), K("청소년지도사 2차")}) == 2
assert K("한국사능력검정시험") == "한국사능력검정" and K("TOEIC 스피킹") == "toeic 스피킹"
S._maybe_learn("의사 국가시험 93회", "search", True, "https://www.kuksiwon.or.kr/x", "html", True, None)
assert S.get_learned_route("의사 92회")["url"] == "https://www.kuksiwon.or.kr/x"
assert S.get_learned_route("의사 실기") is None
# 정규화 전 이름으로 저장된 예전 경로도 그대로 찾는다
store.save_learned_route("한국사능력검정시험", "https://www.historyexam.go.kr/s", "html", "www.historyexam.go.kr")
assert S.get_learned_route("한국사능력검정시험")["url"] == "https://www.historyexam.go.kr/s"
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

# 4) 학습 조건: 개별 공고 글·첫 화면 위젯은 배우지 않고, 90일 넘게 성공 없는 경로는 쓰지 않는다
S._maybe_learn("간호사", "search", True, "https://www.kuksiwon.or.kr/notice/brd/m_51/view.do?seq=3841", "html", True, None)
S._maybe_learn("간호사", "official", True, "https://www.kuksiwon.or.kr/main/indexNew.do?seq=2", "html", True, None)
S._maybe_learn("간호사", "official", True, "https://www.kuksiwon.or.kr/", "html", True, None)
assert S.get_learned_route("간호사") is None
S._maybe_learn("간호사", "official", True, "https://www.kuksiwon.or.kr/cnt/c_3010/view.do?seq=14", "html", True, None)
assert S.get_learned_route("간호사")["url"].endswith("c_3010/view.do?seq=14")
import sqlite3
old = (S.datetime.now(S.KST) - __import__("datetime").timedelta(days=91)).isoformat(timespec="seconds")
con = sqlite3.connect(os.environ["SCHEDULE_CACHE_DB_PATH"]); con.execute("update learned_route set last_success=? where exam_name='간호사'", (old,)); con.commit()
assert S.get_learned_route("간호사") is None and store.get_learned_route("간호사") is None  # 오래된 경로는 지워짐
print("ok learn rules")

# 5) 다가오는 일정이 없어도 일정 안내·공고 목록 페이지는 학습 대상, 꺼냈는데 다가오는 일정이 없으면 경로는 두고 다시 탐색
ex = S._Explorer("https://www.kuksiwon.or.kr/", "https://www.kuksiwon.or.kr/", "간호사", {"kuksiwon.or.kr"}, None, S.date(2026, 12, 7))
info = __import__("types").SimpleNamespace(page_title="시험정보 > 직종별 시험정보")
ex.candidates["https://www.kuksiwon.or.kr/subcnt/c_2005/1/view.do?seq=7"] = {"score": 8, "text": "시험일정", "doc": False}
assert ex.is_schedule_info_page({"url": "https://www.kuksiwon.or.kr/subcnt/c_2005/1/view.do?seq=7", "page": info})
lst = __import__("types").SimpleNamespace(page_title="한국보건의료인국가시험원 고객소통 > 공지사항")
assert ex.is_schedule_info_page({"url": "https://www.kuksiwon.or.kr/notice/brd/m_51/list.do?seq=51", "page": lst})
assert not ex.is_schedule_info_page({"url": "https://www.kuksiwon.or.kr/cnt/c_3010/view.do?seq=14",
                                     "page": __import__("types").SimpleNamespace(page_title="응시원서접수 > 응시원서 접수방법")})
store.save_learned_route("간호사", "https://www.kuksiwon.or.kr/subcnt/c_2005/1/view.do?seq=7", "html", "www.kuksiwon.or.kr")
S._fetch_plain_bytes = lambda *a, **k: "<html><head><title>시험일정</title></head><body><p>간호사 시험일 2026-01-23</p></body></html>".encode()
ex2 = S._Explorer("https://www.kuksiwon.or.kr/", "https://www.kuksiwon.or.kr/", "간호사", {"kuksiwon.or.kr"}, None, S.date(2026, 12, 7))
assert ex2.visit_learned(S.get_learned_route("간호사")) is None and ex2.learned_state == "no_upcoming"
assert S.get_learned_route("간호사") is not None  # 지우지 않음
print("ok relaxed learn")
