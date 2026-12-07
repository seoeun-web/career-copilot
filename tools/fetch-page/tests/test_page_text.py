#!/usr/bin/env python3
"""page_text(메뉴·푸터 빼고 표 포함) self-check: `python3 tests/test_page_text.py` (네트워크 없음).
fixture: https://www.ihd.or.kr/introducesubject5.do·10.do 원본 HTML (2026-12-07)."""
import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-pt-"), "c.db")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import server  # noqa: E402

for n in (5, 10):
    html = open(os.path.join(HERE, "fixtures", f"ihd_introducesubject{n}.html"), encoding="utf-8").read()
    txt = server.parse_page(html).read_text()[:server.PAGE_TEXT_MAX]
    for w in ("민간등록자격", "등록번호", "50,000", "70점"):  # 50,000·70점은 표 안에만 있다
        assert w in txt, (n, w)
    assert " | " in txt, n  # 표 줄
print("ok")

# ihd.or.kr는 공식 목록에 있다 (하위 도메인 포함), 비슷한 이름은 아니다
assert server.is_verified_official("www.ihd.or.kr") and server.is_verified_official("ihd.or.kr")
assert not server.is_verified_official("ihd.or.kr.example.com") and not server.is_verified_official("fakeihd.or.kr")
print("ok official")

# 본문을 붙이는 도메인 규칙: q-net·kuksiwon은 일정을 다 찾으면 안 붙이고, 그 밖의 공식 도메인은 늘 붙인다
assert not server.wants_page_text(True, "https://www.q-net.or.kr/crf005.do")
assert not server.wants_page_text(True, "https://www.kuksiwon.or.kr/x")
assert server.wants_page_text(False, "https://www.q-net.or.kr/crf005.do")
assert server.wants_page_text(True, "https://www.ihd.or.kr/introducesubject5.do")

# fetch_page 전체 (네트워크 대신 fixture): ihd는 날짜와 네 문구가 함께 나온다
server.unsafe_host_reason = lambda host: None  # no DNS offline
for n in (5, 10):
    html = open(os.path.join(HERE, "fixtures", f"ihd_introducesubject{n}.html"), "rb").read()
    server._fetch_plain_bytes = lambda *a, _h=html, **k: _h
    r = server.official_gate(server.fetch_page(f"https://www.ihd.or.kr/introducesubject{n}.do"))
    assert r["official"] and r["events"], (n, r.get("상태"))
    for w in ("민간등록자격", "등록번호", "50,000", "70점"):
        assert w in r["page_text"], (n, w)
print("ok e2e")
