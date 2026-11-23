"""Table → events for fetch-page.

1. expand_grid: rowspan/colspan merged cells are copied into every grid
   position they cover (copies marked spanned=True), so each cell can be
   matched with the right row and column titles. Dates are only read from
   a cell's origin position, never from its spanned copies.
2. Column titles: leading header rows (≥ half <th>, or a first row with no
   digits at all), several header rows joined per column. Without any,
   the table's <caption> or the heading above it labels every date.
3. Row title: the first column when it holds no date (회차, 자격명...).
4. Transposed tables (labels down the first column, rounds across the top
   — e.g. "구분 | 제82회 | 제83회" / "시험일 | 2.13 | 5.23") are detected by
   their first-column cells reading like schedule labels, and read with
   label = the leading column(s), row = the column's title cell(s) — several
   title rows under a spanning corner ("제105회" over "PBT") are joined.
5. Paired tables: each group header ("필기" / "실기") spans its own
   "제목 | 일시" columns, and every title names its own round and stage
   ("145-2회(2급)필기 접수"). The groups are independent lists — one row can
   hold 145-2 필기 접수 next to 145-1 실기 발표 (kca-coffee.org) — so a date
   takes round/stage from the title cell beside it, never from the row, and
   its type from the group header. group_rounds() regroups them by round.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Callable

# First-column words that mark a transposed table's label column.
LABEL_WORD_RE = re.compile(r"시험일|시험일자|시험일시|접수|원서|발표|응시|시행일|수험표|결과|성적|등록|기간|마감|신청|일정|필기|실기")


# A caption/heading that only names the widget ("… 일정 보기", "시험일정")
# never labels the dates under it (server.GENERIC_SCHEDULE_TITLE_RE).
GENERIC_TITLE_RE = re.compile(
    r"일정\s*(?:보기|안내|확인|조회)\s*$|^\s*(?:\d{4}\s*년도?\s*)?(?:시험|시행|연간)\s*일정\s*$")

YEAR_RE = re.compile(r"(20\d{2})\s*(?:년도|학년도|년)")
BARE_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")


def context_year(table: dict) -> int | None:
    """The year a table's year-less cells ("4.4(토)") belong to, read from
    its caption, the heading above it, or the text right before it —
    only when one of them states it ("2026년 … 일정표", "<2027년도 …>")."""
    for src in (table.get("caption"), table.get("group"), table.get("lead")):
        if not src:
            continue
        m = YEAR_RE.search(src) or BARE_YEAR_RE.search(src)
        if m:
            return int(m.group(1))
    return None


def row_year_anchor(row: list[dict], spans_fn) -> tuple[int, object] | None:
    """(column, date) of the row's first date written with its year — the
    year a year-less cell in the same row ("02.20 (토)") most likely has."""
    for ci, c in enumerate(row):
        if c.get("spanned"):
            continue
        for sp in spans_fn(_clean(c["text"]), md_dot=True):
            if sp.year_known and not sp.year_from_context:
                return ci, sp.start
    return None


def cell_year(text: str, ci: int, anchor, spans_fn) -> int:
    """The year for `text`'s year-less dates, from the row anchor: the
    anchor's year, rolled forward when the cell is right of the anchor yet
    would fall before it (접수 2026.12.15 → 시험 02.20 = 2027) and back when
    it is left of the anchor yet would fall after it."""
    aci, adate = anchor
    y = int(adate[:4])
    for sp in spans_fn(_clean(text), md_dot=True, context_year=y):
        if sp.year_from_context:
            if ci > aci and sp.start < adate:
                return y + 1
            if ci < aci and sp.start > adate:
                return y - 1
            break
    return y


PROSE_CELL_CHARS = 300  # 이보다 긴 칸은 표 값이 아니라 본문(문장)으로 본다


_SENT_END = re.compile(r"(?<=다\.)\s|(?<=[.!?])\s(?=[가-힣A-Z])")


def _sentence_context(line: str, pos: int, end_pos: int, limit: int = 260) -> str:
    """본문 속 날짜: 그 문장과 바로 앞 문장 (누가·무슨 시험의 날짜인지가 앞 문장에 있을 때가 많다)."""
    ends = [m.end() for m in _SENT_END.finditer(line)]
    start = max([e for e in ends if e <= pos] or [0])
    prev = max([e for e in ends if e < start] or [0])
    stop = min([e for e in ends if e >= end_pos] or [len(line)])
    text = line[prev:stop].strip()
    return text if len(text) <= limit else "…" + line[max(prev, pos - limit // 2): min(stop, end_pos + limit // 2)].strip() + "…"


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def expand_grid(rows: list[list[dict]]) -> list[list[dict]]:
    grid: list[list[dict]] = []
    pending: dict[int, list] = {}  # col -> [remaining_rows, cell]
    for row in rows:
        out: list[dict] = []
        col = 0
        cells = list(row)
        idx = 0
        while idx < len(cells) or col in pending:
            if col in pending:
                rem_cell = pending[col]
                out.append(dict(rem_cell[1], spanned=True))
                rem_cell[0] -= 1
                if rem_cell[0] <= 0:
                    del pending[col]
                col += 1
                continue
            cell = cells[idx]
            idx += 1
            colspan = max(1, min(int(cell.get("colspan") or 1), 50))
            rowspan = max(1, min(int(cell.get("rowspan") or 1), 100))
            for k in range(colspan):
                out.append(cell if k == 0 else dict(cell, spanned=True))
                if rowspan > 1:
                    pending[col] = [rowspan - 1, dict(cell, spanned=True)]
                col += 1
        grid.append(out)
    return grid


TITLE_HEAD_RE = re.compile(r"제목|내용|항목")
DATE_HEAD_RE = re.compile(r"일시|일자|날짜|기간")
TRACK_HEAD_RE = re.compile(r"전형")
ROUND_STAGE_RE = re.compile(r"(\d{1,4}(?:-\d{1,2})?)\s*회.*?(접수|시험|합격자\s*발표|발표)")
KIND_RE = re.compile(r"필기|실기")
YY_YEAR_RE = re.compile(r"(?<!\d)(\d{2})\s*년(?!도)")
STAGES = ("접수", "시험", "발표")


def _paired_columns(grid: list[list[dict]], header_rows: int):
    """([(kind, title_col, date_col)], track_col, track_kind) for a paired
    table (docstring 5), else None. Most filled title cells must read as
    "<회차>회 … <stage>"."""
    if header_rows < 2:
        return None
    top, sub = grid[0], grid[header_rows - 1]
    pairs = []
    for ci in range(min(len(top), len(sub)) - 1):
        kind = _clean(top[ci]["text"])
        if (kind and _clean(top[ci + 1]["text"]) == kind and TITLE_HEAD_RE.search(_clean(sub[ci]["text"]))
                and DATE_HEAD_RE.search(_clean(sub[ci + 1]["text"]))):
            pairs.append((kind, ci, ci + 1))
    titles = [t for r in grid[header_rows:] for _, tci, _ in pairs if tci < len(r) and (t := _clean(r[tci]["text"]))]
    if not pairs or 2 * sum(1 for t in titles if ROUND_STAGE_RE.search(t)) < len(titles):
        return None
    title_cols = {tci for _, tci, _ in pairs}
    track = next((ci for ci, c in enumerate(sub) if ci not in title_cols and TRACK_HEAD_RE.search(_clean(c["text"]))), None)
    return pairs, track, (_clean(top[track]["text"]) if track is not None else None)


def _days_apart(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _read_dates(text: str, prev: str | None, fallback_year: int | None, spans_fn) -> list:
    """A cell's date spans. A written year is kept; a year-less date ("1/9(토)")
    takes the year that puts it nearest the date read just before it in the
    table — the lists run in date order across New Year ("2026년 12/21" … "1/4")."""
    spans = [sp for sp in spans_fn(text, md_dot=True) if sp.year_known]
    if spans:
        return spans
    if m := YY_YEAR_RE.search(text):  # "25년 12/15": written year, two digits
        return [replace(sp, year_from_context=False, year_from_2digit=True)
                for sp in spans_fn(text, md_dot=True, context_year=2000 + int(m.group(1)))]
    if prev is None:  # nothing dated yet: only the caption/heading year, if any
        return spans_fn(text, md_dot=True, context_year=fallback_year) if fallback_year else []
    y = int(prev[:4])
    options = [s for yy in (y - 1, y, y + 1) if (s := spans_fn(text, md_dot=True, context_year=yy))]
    return min(options, key=lambda s: _days_apart(s[0].start, prev)) if options else []


def _paired_events(grid, header_rows, layout, group, year, spans_fn, is_boilerplate) -> list[dict]:
    pairs, track_col, track_kind = layout
    body = grid[header_rows:]
    # 전형 sits under one group header (필기): it describes that group's titles only.
    tracks: dict[str, str] = {}
    for r in body:
        for kind, tci, _ in pairs:
            if kind == track_kind and track_col < len(r) and tci < len(r):
                m = ROUND_STAGE_RE.search(_clean(r[tci]["text"]))
                if m and (t := _clean(r[track_col]["text"])):
                    tracks.setdefault(m.group(1), t)
    events, prev = [], None
    for r in body:
        for kind, tci, dci in pairs:
            if dci >= len(r) or r[dci].get("spanned"):
                continue
            line = _clean(r[dci]["text"])
            if not line or is_boilerplate(line):
                continue
            title = _clean(r[tci]["text"]) if tci < len(r) else ""
            m = ROUND_STAGE_RE.search(title)
            for sp in _read_dates(line, prev, year, spans_fn):
                prev = sp.start
                ev = {"group": group, "start": sp.start, "end": sp.end, "text": f"{title} {line}".strip()[:120],
                      "year_known": sp.year_known, "year_from_2digit": sp.year_from_2digit,
                      "year_from_context": sp.year_from_context}
                if m:
                    rnd, stage = m.group(1), "발표" if "발표" in m.group(2) else m.group(2)
                    track = tracks.get(rnd, "")
                    ev.update(row=f"{rnd}회 {track}".strip(), label=f"{kind} {stage}", round=rnd, kind=kind,
                              stage=stage, **({"track": track} if track else {}))
                    if (tk := KIND_RE.search(title)) and tk.group(0) != kind:
                        ev["kind_mismatch"] = True
                else:
                    # Title cell missing or not a "<회차> … <stage>" (the site
                    # put a date there): the type is known, the round is not.
                    ev.update(row="", label=kind, title_unreadable=True)
                events.append(ev)
    return events


def group_rounds(events: list[dict], today: date | None = None) -> list[dict]:
    """Paired-table events regrouped per round, in document order:
    {"round": "145-2", "track": "일반전형", "필기": {"접수": "2026-12-21~2026-12-22",
    "시험": "2027-01-09", "발표": …}, "실기": {…}}. misaligned=True when a type's
    stages are out of 접수 < 시험 < 발표 order, a title names the other type, or
    one stage got two different dates. With `today`, only rounds with a date
    on or after it."""
    rounds: dict[str, dict] = {}
    last: dict[str, str] = {}
    for ev in events:
        rnd = ev.get("round")
        if not rnd:
            continue
        r = rounds.setdefault(rnd, {"round": rnd})
        if ev.get("track"):
            r.setdefault("track", ev["track"])
        when = ev["start"] if ev["start"] == ev["end"] else f"{ev['start']}~{ev['end']}"
        if r.setdefault(ev["kind"], {}).setdefault(ev["stage"], when) != when or ev.get("kind_mismatch"):
            r["misaligned"] = True
        last[rnd] = max(last.get(rnd, ""), ev["end"] or ev["start"])
    for r in rounds.values():
        for stages in [v for v in r.values() if isinstance(v, dict)]:
            starts = [stages[s].split("~")[0] for s in STAGES if s in stages]
            if any(a >= b for a, b in zip(starts, starts[1:])):
                r["misaligned"] = True
    return [r for rnd, r in rounds.items() if today is None or last[rnd] >= today.isoformat()]


def _row_is_all_text(row: list[dict]) -> bool:
    texts = [_clean(c["text"]) for c in row]
    texts = [t for t in texts if t]
    return bool(texts) and all(not any(ch.isdigit() for ch in t) for t in texts)


def _is_header_row(row: list[dict]) -> bool:
    return bool(row) and 2 * sum(1 for c in row if c.get("tag") == "th") >= len(row)


def extract_table_events(
    tables: list[dict],
    spans_fn: Callable[[str], list],
    sniff_label: Callable[[str], str],
    is_boilerplate: Callable[[str], bool],
    context_window: Callable[[str, int, int], str],
) -> list[dict]:
    events: list[dict] = []
    for table in tables:
        grid = expand_grid(table["rows"])
        grid = [r for r in grid if r]
        if not grid:
            continue
        group = table.get("group", "")
        popup = bool(table.get("popup"))
        year = context_year(table)

        def cell_spans(text: str, ctx_year: int | None = None):
            return spans_fn(text, md_dot=True, context_year=year or ctx_year)

        def emit(text: str, row_label: str, col_label: str, blanket_label: bool = False,
                 ctx_year: int | None = None) -> None:
            line = _clean(text)
            if not line or is_boilerplate(line):
                return
            prose = len(line) > PROSE_CELL_CHARS
            # 본문에서는 "3.5점" 같은 소수를 3월 5일로 읽지 않는다 (md_dot은 표 칸의 "3.7." 표기용)
            spans = spans_fn(line, context_year=year or ctx_year) if prose else cell_spans(line, ctx_year)
            for sp in spans:
                # A real column title wins; a blanket one (caption/heading)
                # yields to a label written right before the date in the cell.
                # A prose cell (보도자료 본문 under "제목") uses only what is written next to the date.
                sniffed = sniff_label(line[: sp.pos])
                label = sniffed if prose else (sniffed or col_label) if blanket_label else (col_label or sniffed)
                ev = {
                    "group": group, "row": row_label, "label": label,
                    "start": sp.start, "end": sp.end,
                    "text": line if len(line) <= 120 else (
                        ("…" if sp.pos > 50 else "") + line[max(0, sp.pos - 50): sp.end_pos + 50].strip()
                        + ("…" if sp.end_pos + 50 < len(line) else "")
                    ),
                    "year_known": sp.year_known, "year_from_2digit": sp.year_from_2digit,
                    "year_from_context": sp.year_from_context,
                }
                if prose:
                    ev["context"] = _sentence_context(line, sp.pos, sp.end_pos)
                    ev["prose"] = True
                elif not label:
                    ev["context"] = context_window(line, sp.pos, sp.end_pos)
                if popup:
                    ev["popup"] = True
                events.append(ev)

        # --- transposed? -------------------------------------------------
        first = grid[0]
        corner = first[0]
        lead = 1
        while lead < len(first) and first[lead].get("spanned") and _clean(first[lead]["text"]) == _clean(corner["text"]):
            lead += 1
        label_like = sum(
            1 for r in grid[1:]
            if r and not cell_spans(_clean(r[0]["text"])) and LABEL_WORD_RE.search(_clean(r[0]["text"]))
        )
        top_has_dates = any(cell_spans(_clean(c["text"])) for c in first[lead:])
        if label_like >= 2 and not top_has_dates and len(first) > lead:
            # Several title rows over the rounds ("제105회" / "PBT | IBT",
            # the corner cell spanning them): the column's title is all of
            # them joined — "제105회 PBT".
            n_head = 1
            while (n_head < len(grid) - 1 and grid[n_head] and grid[n_head][0].get("spanned")
                   and _clean(grid[n_head][0]["text"]) == _clean(corner["text"])
                   and not any(cell_spans(_clean(c["text"])) for c in grid[n_head][lead:])):
                n_head += 1

            def col_title(ci: int) -> str:
                parts: list[str] = []
                for hr in grid[:n_head]:
                    t = _clean(hr[ci]["text"]) if ci < len(hr) else ""
                    if t and t not in parts:
                        parts.append(t)
                return " ".join(parts)

            for r in grid[n_head:]:
                parts = []
                for c in r[:lead]:
                    t = _clean(c["text"])
                    if t and t not in parts:
                        parts.append(t)
                label = " ".join(parts)
                for ci in range(lead, len(r)):
                    c = r[ci]
                    if c.get("spanned"):
                        continue
                    emit(c["text"], col_title(ci), label)
            continue

        # --- normal orientation ------------------------------------------
        header_rows = 0
        while header_rows < len(grid) and _is_header_row(grid[header_rows]):
            header_rows += 1
        if header_rows == 0 and _row_is_all_text(grid[0]):
            header_rows = 1
        if layout := _paired_columns(grid, header_rows):
            evs = _paired_events(grid, header_rows, layout, group, year, spans_fn, is_boilerplate)
            events.extend(dict(ev, popup=True) if popup else ev for ev in evs)
            continue
        headers: dict[int, str] = {}
        for hr in grid[:header_rows]:
            for ci, c in enumerate(hr):
                t = _clean(c["text"])
                if not t:
                    continue
                prev = headers.get(ci, "")
                if t != prev and t not in prev.split(" / "):
                    headers[ci] = f"{prev} / {t}" if prev else t
        blanket = "" if headers else next(
            (t for t in (table.get("caption"), group) if t and not GENERIC_TITLE_RE.search(t)), "")

        for r in grid[header_rows:]:
            # Row title: every leading cell up to the first one with a date
            # ("빅데이터 분석기사 | 제12회 | 필기" -> "빅데이터 분석기사 제12회 필기"),
            # rowspan copies included.
            parts = []
            for c in r:
                t = _clean(c["text"])
                if not t or t in ("-", "–", "—"):
                    continue
                if cell_spans(t) and (c.get("spanned") or int(c.get("rowspan") or 1) > 1) and parts:
                    continue  # 위 행에서 이어진 날짜 칸(공통 접수기간) 너머의 차수 칸까지 제목에 넣는다
                if cell_spans(t) or len(parts) >= 3:
                    break
                if t not in parts:
                    parts.append(t)
            first_text = _clean(r[0]["text"])
            row_label = " ".join(parts) if first_text and not cell_spans(first_text) else ""
            # Key-value table ("접수기간 | 2026.11.03 ~ 11.10") with no column
            # title: the row title is the label.
            row_is_label = bool(row_label and LABEL_WORD_RE.search(row_label))
            anchor = None if year else row_year_anchor(r, spans_fn)
            for ci, c in enumerate(r):
                if c.get("spanned"):
                    continue
                col_label = headers.get(ci, "")
                ctx = cell_year(c["text"], ci, anchor, spans_fn) if anchor else None
                if not col_label and row_is_label and ci > 0:
                    emit(c["text"], "", row_label, ctx_year=ctx)
                else:
                    emit(c["text"], row_label, col_label or blanket, blanket_label=not col_label, ctx_year=ctx)
    return events
