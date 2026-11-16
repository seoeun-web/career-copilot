"""Unified date parsing for fetch-page (every format: HTML, JSON, PDF, HWP).

parse_date_spans(text, verified, today) finds every date or date range in
`text` and returns DateSpan objects with:
  - start / end: ISO "YYYY-MM-DD" when the year is known (explicit, an
    accepted 2-digit year, or inherited from the range start), otherwise
    the literal Korean form "M월 D일" (year_known=False). Never guessed.
  - year_known: both ends have a known year.
  - year_from_2digit: a bare "YY.MM.DD" was accepted as 20YY — only when
    `verified` (official domain) and within ±2 years of `today`.
  - pos / end_pos: character offsets of the whole span in `text`, so the
    caller can sniff a label before it or keep context around it.

Recognized start forms: YYYY.MM.DD, YYYY-MM-DD, YYYY/MM/DD, "YYYY. M. D.",
YYYY년 M월 D일, YY.MM.DD, M월 D일. A range is a start, optional weekday /
time filler ("(화) 10:00", "오전 9시"), a separator (~ ∼ 〜 ～ – —, a
spaced " - ", or "부터" — "…부터 1. 19.(월) 18:00까지"), and an end that may omit the year ("11.10", "11월 10일") or
year+month ("10일") — those are inherited from the start. If the inherited
end falls before the start, it rolls into the next year (next month when
only the day was given). Weekday/time text stays in the event's `text`;
only the date itself is normalized.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

FULL = r"(?<!\d)(?P<y>\d{4})\s*(?:[./\-]|년)\s*(?P<m>\d{1,2})\s*(?:[./\-]|월)\s*(?P<d>\d{1,2})(?!\d)(?:\s*일|\.)?"
# Dot-only 2-digit year (hyphenated "NN-NN-NNNN" is almost always a phone or
# business number in Korean footers). Not preceded by a digit or dot so it
# can't start inside "2026.12.13" or "1.2.3.4".
TWO = r"(?<![\d.])(?P<yy>\d{2})\.\s*(?P<m2>\d{1,2})\.\s*(?P<d2>\d{1,2})(?![\d])\.?"
MD = r"(?<!\d)(?P<m3>\d{1,2})\s*월\s*(?P<d3>\d{1,2})\s*일"

START_RE = re.compile(f"{FULL}|{TWO}|{MD}")
# Table cells only (md_dot=True): "4.4(토)", "3.3~9", "2.13.(토)", "1/9(토)" —
# month.day or month/day with no year; the year comes from the table's
# caption/heading (context_year) when it states one, else the date stays
# year-unknown. Not inside "1/2/3" or "2026/12/21" (FULL takes that one).
MDOT = r"(?<![\dA-Za-z./])(?P<m5>\d{1,2})(?:\.\s*|/)(?P<d5>\d{1,2})(?![\d/])\.?"
START_CELL_RE = re.compile(f"{FULL}|{TWO}|{MD}|{MDOT}")


FILLER = r"(?:\s*\([^()\n]{1,8}\))?(?:\s*(?:오전|오후|AM|PM|am|pm)?\s*\d{1,2}\s*(?::\s*\d{2}|시(?:\s*\d{1,2}\s*분)?)(?:\s*(?:AM|PM|am|pm))?)?(?:\s*\([^()\n]{1,8}\))?"
SEP = r"\s*(?:~|∼|〜|～|–|—|\s-\s|부터)\s*"
END_RE = re.compile(
    FILLER + SEP + r"(?:"
    + FULL.replace("?P<y>", "?P<ey>").replace("?P<m>", "?P<em>").replace("?P<d>", "?P<ed>")
    + "|" + TWO.replace("?P<yy>", "?P<eyy>").replace("?P<m2>", "?P<em2>").replace("?P<d2>", "?P<ed2>")
    + "|" + MD.replace("?P<m3>", "?P<em3>").replace("?P<d3>", "?P<ed3>")
    + r"|(?<!\d)(?P<em4>\d{1,2})\s*[./]\s*(?P<ed4>\d{1,2})(?!\d)\.?"
    + r"|(?<!\d)(?P<ed5>\d{1,2})\s*일"
    + r")"
)


# Table cells: the end may also be a bare day ("3.3~9").
END_CELL_RE = re.compile(END_RE.pattern[:-1] + r"|(?<![\d.])(?P<ed6>\d{1,2})(?![\d.:])" + ")")


@dataclass
class DateSpan:
    pos: int
    end_pos: int
    start: str
    end: str
    year_known: bool
    year_from_2digit: bool
    year_from_context: bool = False


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _two_digit(yy: str, m: str, d: str, verified: bool, today: date) -> date | None:
    if not verified:
        return None
    dt = _mk(2000 + int(yy), int(m), int(d))
    return dt if dt and abs((dt - today).days) <= 731 else None


def _literal_md(m: int, d: int) -> str:
    return f"{m}월 {d}일"


def parse_date_spans(
    text: str, verified: bool, today: date, md_dot: bool = False, context_year: int | None = None,
) -> list[DateSpan]:
    spans: list[DateSpan] = []
    pos = 0
    start_re = START_CELL_RE if md_dot else START_RE
    end_re = END_CELL_RE if md_dot else END_RE
    while True:
        sm = start_re.search(text, pos)
        if not sm:
            break
        g = sm.groupdict()
        s_date: date | None = None
        s_md: tuple[int, int] | None = None  # month/day when the year is unknown
        from2 = False
        if g["y"]:
            s_date = _mk(int(g["y"]), int(g["m"]), int(g["d"]))
            if s_date is None:
                pos = sm.end()
                continue
        elif g["yy"]:
            s_date = _two_digit(g["yy"], g["m2"], g["d2"], verified, today)
            if s_date is None:
                # Unaccepted 2-digit year: not trusted as a date at all
                # (could be anything off an unofficial page).
                pos = sm.end()
                continue
            from2 = True
        else:
            # In a table cell (md_dot) both "4.4(토)" and "4월 4일" take the
            # table's stated year; elsewhere "M월 D일" stays year-unknown.
            from_ctx = md_dot
            m3, d3 = (int(g["m5"]), int(g["d5"])) if g.get("m5") else (int(g["m3"]), int(g["d3"]))
            if not (1 <= m3 <= 12 and 1 <= d3 <= 31):
                pos = sm.end()
                continue
            if from_ctx and context_year:
                s_date = _mk(context_year, m3, d3)
                if s_date is None:
                    pos = sm.end()
                    continue
            else:
                s_md = (m3, d3)

        em = end_re.match(text, sm.end())
        e_date: date | None = None
        e_md: tuple[int, int] | None = None
        span_end = sm.end()
        if em:
            eg = em.groupdict()
            ok = True
            if eg["ey"]:
                e_date = _mk(int(eg["ey"]), int(eg["em"]), int(eg["ed"]))
                ok = e_date is not None
            elif eg["eyy"]:
                e_date = _two_digit(eg["eyy"], eg["em2"], eg["ed2"], verified, today)
                ok = e_date is not None
                from2 = from2 or ok
            else:
                if eg.get("ed6"):
                    base_m = s_date.month if s_date else (s_md[0] if s_md else 0)
                    em_, ed_ = base_m, int(eg["ed6"])
                    inherited_month = True
                elif eg["em3"]:
                    em_, ed_ = int(eg["em3"]), int(eg["ed3"])
                    inherited_month = False
                elif eg["em4"]:
                    em_, ed_ = int(eg["em4"]), int(eg["ed4"])
                    inherited_month = False
                else:
                    base_m = s_date.month if s_date else (s_md[0] if s_md else 0)
                    em_, ed_ = base_m, int(eg["ed5"])
                    inherited_month = True
                if s_date:
                    e_date = _mk(s_date.year, em_, ed_)
                    if e_date and e_date < s_date:
                        if inherited_month:
                            ny, nm = (s_date.year + 1, 1) if em_ == 12 else (s_date.year, em_ + 1)
                            e_date = _mk(ny, nm, ed_)
                        else:
                            e_date = _mk(s_date.year + 1, em_, ed_)
                    ok = e_date is not None
                elif 1 <= em_ <= 12 and 1 <= ed_ <= 31:
                    e_md = (em_, ed_)
                else:
                    ok = False
            if ok:
                span_end = em.end()
            else:
                e_date = e_md = None

        if s_date:
            start = s_date.isoformat()
            if e_date:
                end, end_known = e_date.isoformat(), True
            else:
                end, end_known = start, True
            year_known = end_known
        else:
            start = _literal_md(*s_md)
            end = _literal_md(*e_md) if e_md else start
            year_known = False
        ctx_used = md_dot and not g["y"] and not g["yy"] and context_year is not None and year_known
        spans.append(DateSpan(sm.start(), span_end, start, end, year_known, from2 and year_known, ctx_used))
        pos = span_end
    return spans


def iso_to_date(s: str | None) -> date | None:
    if not s or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None
