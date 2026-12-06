#!/usr/bin/env python3
"""Login-wall rule self-check: run `python3 tests/test_login.py`."""

import os
import sys
import tempfile
from types import SimpleNamespace
from datetime import date

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-login-"), "c.db")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

FORM = '<form><input name="id"><input type="password" name="pw"><button>로그인</button></form>'
BODY = "<p>" + "시험 안내 본문입니다. " * 60 + "</p>"

cases = {
    # login box in site chrome / modal: never a wall
    "header": (f"<header>{FORM}</header><main>{BODY}</main>", False),
    "aside": (f"<aside>{FORM}</aside><div id=content>{BODY}</div>", False),
    "modal": (f'<div class="modal fade">{FORM}</div><div>{BODY}</div>', False),
    "footer": (f"<div id=content>{BODY}</div><footer>{FORM}</footer>", False),
    # unmarked side box next to a real body: main text is not thin
    "side-box": (f'<div class="left">{FORM}</div><div>{BODY}</div>', False),
    # the page is the login form
    "login-page": (f"<header><nav><a href=/>홈</a></nav></header><main><h2>회원 로그인</h2>{FORM}</main>", True),
}
for name, (html, want) in cases.items():
    got = server.parse_page(html).login_wall
    assert got == want, (name, got)

# JS shell: static HTML is only a top_login box -> looks like a login wall,
# but headless renders the schedule, so it must not end as 로그인 필요.
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
shell = open(os.path.join(FIX, "js_shell_top_login.html"), encoding="utf-8").read()
rendered = open(os.path.join(FIX, "js_shell_rendered.html"), encoding="utf-8").read()
assert server.parse_page(shell).login_wall
URL = "https://exam.example.or.kr/"


def visit_with(headless_html):
    server._page_cache.clear()  # 같은 주소를 다른 렌더링 결과로 다시 재므로 원본 캐시를 비운다
    server._fetch_static = lambda url, orig, ov: (None, server.parse_page(shell), url, False, "자바스크립트 렌더링")
    server._fetch_plain_bytes = lambda *a, **k: None
    server.HEADLESS_AVAILABLE = True
    server._headless = SimpleNamespace(render_and_sniff=lambda url, allowed, timeout_s, retry_gate=False: SimpleNamespace(
        html=headless_html, final_url=url, json_responses=[]))
    ex = server._Explorer(URL, URL, "EXAM", {"example.or.kr"}, {"example.or.kr"}, date(2026, 11, 4))
    return ex.visit(URL)


rec = visit_with(rendered)
assert "hard_terminal" not in rec and rec["events"], rec
assert rec["method"] == "headless", rec["method"]
rec = visit_with(shell)  # headless shows the same login-only page
assert rec["hard_terminal"]["상태"] == "로그인 필요", rec
print("ok")
