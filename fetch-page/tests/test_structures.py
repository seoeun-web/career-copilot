#!/usr/bin/env python3
"""General layout rules (no site-specific code): `python3 tests/test_structures.py`.

topik_main.html — rendered www.topik.go.kr (2026-11-05): a slider of cards,
each "<strong>한국어능력시험 제105회</strong><dl>국내시험일/국내접수기간/성적발표</dl>",
under an h5 link "2026년도 한국어능력시험 일정 보기". Plus minimal fixtures for
a transposed table with two header rows, tab panels, and range formats.
"""

import os
import sys
import tempfile
from datetime import date

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fp-struct-"), "c.db")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import dates  # noqa: E402
import server  # noqa: E402

TODAY = date(2026, 11, 5)


def events(name: str) -> list[dict]:
    with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as f:
        page = server.parse_page(f.read())
    evs, _ = server._extract_events_from_page(page, lambda t, **kw: dates.parse_date_spans(t, True, TODAY, **kw))
    server.mark_pairing_uncertain(evs)
    return evs


def kind(ev) -> set:
    return server._label_kind(ev.get("label") or "")


# --- TOPIK: dl cards keep their round; the "일정 보기" link title is only a hint
ev = events("topik_main.html")
exam_days = [e for e in ev if "exam" in kind(e)]
assert len(exam_days) == 16, len(exam_days)
assert all(e["row"] for e in exam_days), [e for e in exam_days if not e["row"]]
assert {"한국어능력시험 제109회", "토픽 IBT 제16회"} <= {e["row"] for e in exam_days}
reg = [e for e in ev if "registration" in kind(e)]
assert len(reg) >= 1 and all(e["row"] for e in reg)
r109 = {e["label"]: (e["start"], e["end"]) for e in ev if e["row"] == "한국어능력시험 제109회"}
assert r109 == {"국내시험일": ("2026-11-15", "2026-11-15"), "국내접수기간": ("2026-09-01", "2026-09-07"),
                "성적발표": ("2026-12-22", "2026-12-22")}, r109
assert not any("일정 보기" in e["group"] for e in ev) and "일정 보기" in ev[0]["group_hint"]
assert not any(e.get("pairing_uncertain") for e in ev)
# Same date, different rounds (IBT 제12회 and 말하기 제10회 on 3.21) both survive dedup.
assert len([e for e in exam_days if e["start"] == "2026-03-21"]) == 2

# --- transposed table, two header rows: row = "제105회 PBT"
ev = events("transposed_table.html")
got = {(e["row"], e["label"]): (e["start"], e["end"]) for e in ev}
assert got[("제105회 PBT", "접수기간")] == ("2026-01-27", "2026-02-02"), got
assert got[("제105회 IBT", "시험일")] == ("2026-04-18", "2026-04-18")
assert got[("제106회 PBT", "성적발표")] == ("2026-06-25", "2026-06-25")
assert len(ev) == 9 and not any(e.get("pairing_uncertain") for e in ev)

# --- tab panels: the tab's name is the group (aria-labelledby, aria-controls, order), hidden panels too
ev = events("tab_panels.html")
by = {(e["group"], e["label"]): e["start"] for e in ev}
assert by[("PBT 일정", "시험일")] == "2026-04-12", by
assert by[("IBT 일정", "시험일")] == "2026-04-18"
assert by[("말하기 평가", "시험일")] == "2026-06-13"
assert not any(e.get("pairing_uncertain") for e in ev)  # one 시험일 per tab
ev_nogroup = [e for e in ev if e["group"] == "시험 안내"]
assert not ev_nogroup, ev_nogroup  # nothing leaks to the heading outside the panels

# --- ranges: weekday/time, "~" across a line break, 부터/까지, same-day time range
ev = {e["label"]: e for e in events("range_formats.html")}
assert (ev["원서접수"]["start"], ev["원서접수"]["end"]) == ("2026-01-13", "2026-01-19")
assert (ev["추가접수"]["start"], ev["추가접수"]["end"]) == ("2026-01-20", "2026-01-21"), ev["추가접수"]
assert (ev["환불신청"]["start"], ev["환불신청"]["end"]) == ("2026-01-22", "2026-01-23")
assert (ev["시험일시"]["start"], ev["시험일시"]["end"]) == ("2026-03-21", "2026-03-21")
assert "09:00 ~ 12:00" in ev["시험일시"]["text"] and "18:00까지" in ev["환불신청"]["text"]
assert len(ev) == 4 and all(e["row"] == "" for e in ev.values())

# --- pairing_uncertain: repeated (group, row, label) in separate places only
evs = [{"group": "g", "row": "", "label": "성적발표", "start": "2026-12-10", "text": "a"},
       {"group": "g", "row": "", "label": "성적발표", "start": "2026-12-22", "text": "b"},
       {"group": "g", "row": "", "label": "접수", "start": "2026-10-12", "text": "정기 10.12 / 특별 11.18"},
       {"group": "g", "row": "", "label": "접수", "start": "2026-11-18", "text": "정기 10.12 / 특별 11.18"},
       {"group": "g", "row": "제1회", "label": "시험일", "start": "2026-11-15", "text": "c"}]
server.mark_pairing_uncertain(evs)
assert [bool(e.get("pairing_uncertain")) for e in evs] == [True, True, False, False, False]
print("ok")
