#!/usr/bin/env python3
"""다음 회차 미공고 / response dedup / response cache helpers: `python3 tests/test_next_round.py`."""

import os
import sys
import tempfile
from datetime import date

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-next-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

today = date(2026, 11, 4)
r26 = {"row": "26회", "label": "시험일자", "start": "2026-10-10", "end": "2026-10-10", "text": "26.10.10"}
bare = {"start": "2026-10-10", "end": "2026-10-10", "text": "26.10.10"}
r25 = {"row": "25회", "label": "시험일자", "start": "2026-05-16", "end": "2026-05-16", "text": "26.05.16"}
result = {"row": "26회", "label": "성적 발표", "start": "2026-11-09", "end": "2026-11-09", "text": "26.11.09"}

# Every exam day past (a later 성적 발표 doesn't count) -> the latest round.
assert S._last_round([r26, bare, r25, result], today) == {"name": "26회", "date": "2026-10-10"}
# An upcoming exam day, or no exam day at all -> not 미공고.
assert S._last_round([r26, {"label": "시험일", "start": "2026-12-01", "end": "2026-12-01"}], today) is None
assert S._last_round([result], today) is None

# Same (start, end, text): the labeled one stays, in document order.
assert S.dedup_response_events([bare, r26, r25]) == [r26, r25]
# …but two rounds on the same day are both kept.
other = dict(r26, row="IBT 제12회")
assert S.dedup_response_events([bare, r26, other]) == [r26, other]

# Cache: start url and final_url hit; a url only visited on the way does not
# (it is another page); exam_name is part of the key.
S._store_response("https://x.or.kr/", "T", None,
                  {"success": True, "final_url": "https://x.or.kr/a", "visited": [{"url": "https://x.or.kr/b"}]})
for u in ("https://x.or.kr/", "https://x.or.kr/a"):
    assert S._cached_response(u, "T", None)["cached"] is True, u
assert S._cached_response("https://x.or.kr/b", "T", None) is None
assert S._cached_response("https://x.or.kr/a", "U", None) is None

# 미공고 isn't a 실패 사례.
assert S._failure_cause({"상태": "읽음", "exam_matched": True, "status": "다음 회차 미공고"}) is None
print("ok")

# 다음 회차 미공고: "공고되지 않았다"고 단정하지 않고, 공식 발표를 검색하라는 next_action
import inspect as _insp
_src = _insp.getsource(S._fetch_page)
assert "공고가 없다는 뜻은 아님" in _src and 'result["next_action"]' in _src
print("ok next_action")
