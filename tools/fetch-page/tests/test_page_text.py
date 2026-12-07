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
