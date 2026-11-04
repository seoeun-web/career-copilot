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
"""

from __future__ import annotations

import re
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
            for sp in cell_spans(line, ctx_year):
                # A real column title wins; a blanket one (caption/heading)
                # yields to a label written right before the date in the cell.
                sniffed = sniff_label(line[: sp.pos])
                label = (sniffed or col_label) if blanket_label else (col_label or sniffed)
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
                if not label:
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
