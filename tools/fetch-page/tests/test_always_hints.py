#!/usr/bin/env python3
"""날짜를 못 찾은 페이지의 '상시·연중·수시' 문장: `python3 tests/test_always_hints.py`."""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-always-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

page = S.parse_page("<html><body><h2>시험안내</h2><p>본 시험은 연중 상시로 시행합니다. 응시료는 2만원입니다.</p>"
                    "<table><tr><td>접수</td><td>원하는 날짜를 골라 수시 접수</td></tr></table>"
                    "<p>문의는 고객센터로.</p></body></html>")
hints = S.always_sentences([page])
assert hints == ["본 시험은 연중 상시로 시행합니다.", "접수 원하는 날짜를 골라 수시 접수"], hints  # 표는 한 행을 한 문장으로
assert S.always_sentences([S.parse_page("<p>2026.10.10 시험</p>"), None]) == []
assert len(S.always_sentences([S.parse_page("".join(f"<p>상시 {i}</p>" for i in range(9)))])) == S.ALWAYS_MAX

# 날짜를 하나도 못 찾았을 때만 붙는다
import inspect as _insp
_src = _insp.getsource(S._fetch_page)
assert 'if not capped_events and (hints := always_sentences(' in _src and 'result["always_hints"]' in _src
print("ok")
