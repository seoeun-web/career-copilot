"""쿠키 통(요청마다 새로, 도메인·요청끼리 안 섞임, 값이 로그에 안 남음) · 날짜 없는 페이지는 읽음+next_action · 표 대체."""
import io
import logging
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["OFFICIAL_DATA_DIR"] = tempfile.mkdtemp(prefix="fp-ck-od-")
os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-ck-"), "c.db")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server  # noqa: E402

SECRET = "SECRETCOOKIE123"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        has = SECRET in (self.headers.get("Cookie") or "")
        if self.path == "/loop":  # 국시원처럼: 쿠키 없으면 /loop2로, /loop2는 다시 /loop로
            if has:
                return self._ok(b"home")
            self.send_response(302)
            self.send_header("Set-Cookie", f"sid={SECRET}; Path=/")
            self.send_header("Location", "/loop2")
            self.end_headers()
        elif self.path == "/loop2":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
        else:  # /check: 받은 쿠키가 있었는지
            self._ok(b"cookie" if has else b"none")

    def _ok(self, body):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
get = lambda host, path: server._opener().open(f"http://{host}:{port}{path}", timeout=5).read()

log = io.StringIO()
handler = logging.StreamHandler(log)
logging.getLogger().addHandler(handler)
logging.getLogger().setLevel(logging.DEBUG)

with server.cookie_session():
    assert get("127.0.0.1", "/loop") == b"home"           # 쿠키를 받아 왕복이 멈춤
    assert get("127.0.0.1", "/check") == b"cookie"        # 같은 요청 안에서는 유지
    assert get("localhost", "/check") == b"none"          # 다른 도메인에는 안 보냄
with server.cookie_session():
    assert get("127.0.0.1", "/check") == b"none"          # 다음 요청은 새 통
assert get("127.0.0.1", "/check") == b"none"              # 요청 밖(통 없음)에서도 섞이지 않음
assert server._COOKIES.get() is None                      # 끝나면 버림
logging.getLogger().removeHandler(handler)
assert SECRET not in log.getvalue(), "쿠키 값이 로그에 남음"
srv.shutdown()

# 표 대체: '합격률'이 표 머리칸에만 있을 때
html = ("<table><tr><th>회차</th><th>응시자</th><th>합격자</th><th>합격률</th></tr>"
        "<tr><td>66회</td><td>26,291</td><td>25,092</td><td>95.4%</td></tr>"
        "<tr><td>65회</td><td>28,000</td><td>27,000</td><td>96.0%</td></tr></table>")
rows, missing = server.find_table_rows(server.parse_page(html).tables, ["합격률", "없는말"])
assert missing == ["없는말"] and rows[0]["match"] == "표", (rows, missing)
assert rows[0]["text"].splitlines()[0] == "회차: 66회 · 응시자: 26,291 · 합격자: 25,092 · 합격률: 95.4%", rows

# 날짜 없는 페이지: 읽었으면 '읽음' + 일정 0건 + next_action (못 열었으면 그대로 '읽을 수 없음')
class Ex:
    def __init__(self, pages):
        self.pages, self.official = pages, None

    def done(self):
        return True

    def best_page(self):
        return None

    def response_links(self, _):
        return []

    def verified_value(self, _):
        return True


real = server._Explorer
for rec, want in [({"url": "https://aws.amazon.com/x", "page": object()}, "읽음"),
                  ({"url": "https://aws.amazon.com/x", "page": None, "reason": "HTTP 오류 (status=404)"}, "읽을 수 없음")]:
    server._Explorer = lambda *a, rec=rec, **k: Ex([rec])
    r = server._fetch_page("https://aws.amazon.com/x")
    assert r["상태"] == want and r["events"] == [], r
    assert ("next_action" in r) == (want == "읽음"), r
server._Explorer = real
print("cookies/tables OK")

# 링크 붙이기: 목록의 글 제목 문단에 같은 사이트 글 주소만
board = ("<div class='board-section'><a href='./view.do?seq=4028&amp;srchWord='>\n[시험]\n"
         "2027년도 제92회 의사 국가시험 실기시험 합격자 공고\n게시일 :\n2026-11-27</a></div>"
         "<a href='https://blog.example.com/p/1'>\n2027년도 제92회 의사 국가시험 실기시험 합격자 공고 정리\n</a>"
         "<a href='https://other.example.org/x'>\n외부 실기시험 합격자 공고 안내 페이지로 이동합니다 확인\n</a>")
pg = server.parse_page(board)
base = "https://www.kuksiwon.or.kr/notice/brd/m_51/list.do?seq=51"
paras, _ = server.find_paragraphs(pg.get_text(), ["실기시험 합격자"])
server.attach_links(paras, pg.links, base)
by = {p["text"]: p.get("url") for p in paras}
assert by["2027년도 제92회 의사 국가시험 실기시험 합격자 공고"].startswith("https://www.kuksiwon.or.kr/notice/brd/m_51/view.do?seq=4028"), by
assert all(u is None for t, u in by.items() if t != "2027년도 제92회 의사 국가시험 실기시험 합격자 공고"), by  # 외부 링크는 안 붙음
assert next(p for p in paras if p.get("url"))["url_official"] is True
print("links OK")
