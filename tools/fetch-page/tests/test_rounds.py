#!/usr/bin/env python3
"""Paired 회차 tables, round grouping, and the response cache key:
`python3 tests/test_rounds.py`."""

import os
import sys
import tempfile
from datetime import date

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-rounds-"), "c.db")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import dates  # noqa: E402
import server  # noqa: E402
import tables  # noqa: E402

TODAY = date(2026, 11, 16)

with open(os.path.join(HERE, "fixtures", "paired_round_table.html"), encoding="utf-8") as f:
    page = server.parse_page(f.read())
ev, _ = server._extract_events_from_page(page, lambda t, **kw: dates.parse_date_spans(t, True, TODAY, **kw))

# --- each date takes round/stage from the title beside it, type from the group header
r = {x["round"]: x for x in tables.group_rounds(ev)}
assert r["45-2"] == {"round": "45-2", "track": "일반전형",
                     "필기": {"접수": "2026-12-21~2026-12-22", "시험": "2027-01-09", "발표": "2027-01-17"},
                     "실기": {"접수": "2027-01-25~2027-01-26", "시험": "2027-02-12~2027-02-14", "발표": "2027-02-21"}}, r["45-2"]
# 실기 발표 of 45-1 sits in 45-2 필기 접수's row: it still belongs to 45-1.
assert r["45-1"]["실기"] == {"접수": "2027-01-04~2027-01-05", "시험": "2027-01-15~2027-01-17", "발표": "2027-01-24"}
assert r["45-1"]["track"] == "특별전형 ★무시험검정" and "시험" not in r["45-1"]["필기"]
assert r["45-3"] == {"round": "45-3", "track": "특별전형 ★무시험검정",
                     "필기": {"접수": "2027-01-04~2027-01-05", "발표": "2027-01-17"}}, r["45-3"]
assert not any(x.get("misaligned") for x in r.values())
# No row title carries a date (the old "46회 … 11/21(일), 09:00").
assert not any(dates.parse_date_spans(e.get("row", ""), True, TODAY, md_dot=True) for e in ev)
# 46-1 필기 접수: the site's title cell is a date — the type is kept, the round is not guessed.
bad = [e for e in ev if e.get("title_unreadable")]
assert [(e["label"], e["start"]) for e in bad] == [("필기", "2027-02-01")], bad
assert "필기" not in r["46-1"] or "접수" not in r["46-1"]["필기"]
# Backward-compatible events: row = round + track, label = type + stage.
assert any(e["row"] == "45-2회 일반전형" and e["label"] == "필기 시험" and e["start"] == "2027-01-09" for e in ev)
print("ok (paired table)")

# --- misaligned: stages out of order, or a title naming the other type
evs = [{"round": "9-1", "kind": "필기", "stage": s, "start": d, "end": d}
       for s, d in (("접수", "2027-01-10"), ("시험", "2027-01-05"), ("발표", "2027-01-20"))]
assert tables.group_rounds(evs)[0]["misaligned"] is True
ok = [dict(e, start=d, end=d) for e, d in zip(evs, ("2027-01-01", "2027-01-05", "2027-01-20"))]
assert "misaligned" not in tables.group_rounds(ok)[0]
assert tables.group_rounds([dict(ok[0], kind_mismatch=True)])[0]["misaligned"] is True
assert tables.group_rounds(ok, date(2027, 2, 1)) == []  # every date before today
print("ok (misaligned)")

# --- year-less "M/D" cells now parse in tables; "1/2/3" and FULL dates unaffected
f = lambda t, **kw: dates.parse_date_spans(t, True, TODAY, md_dot=True, **kw)  # noqa: E731
assert [(s.start, s.end) for s in f("1/9(토)~1/10(일)", context_year=2027)] == [("2027-01-09", "2027-01-10")]
assert f("1/2/3", context_year=2027) == []
assert [s.start for s in f("2026/12/21")] == ["2026-12-21"]
# "25년 12/15" is a written 2-digit year, not the caption's year.
sp = lambda t, **kw: dates.parse_date_spans(t, True, TODAY, **kw)  # noqa: E731
got = tables._read_dates("25년 12/15(월)~12/17(수)", None, 2026, sp)
assert [(s.start, s.end, s.year_from_2digit) for s in got] == [("2025-12-15", "2025-12-17", True)], got
assert [s.start for s in tables._read_dates("1/4(일), 09:00", "2025-12-27", None, sp)] == ["2026-01-04"]
print("ok (M/D)")

# --- response cache: a page only visited while exploring is not an alias of the answer
server._response_cache.clear()
start = "https://exam.example.or.kr/sched?MENU_ID=1"
other = "https://exam.example.or.kr/sched?MENU_ID=2"
server._store_response(start, "x", None, {"success": True, "visited": [{"url": start}, {"url": other}]})
assert server._cached_response(start, "x", None)["cached"] is True
assert server._cached_response(other, "x", None) is None
assert server._cached_response(start, "y", None) is None  # exam_name is part of the key
print("ok (cache key)")
