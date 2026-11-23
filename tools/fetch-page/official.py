"""official_score: how likely a non-allowlisted, non-.go.kr domain is an
exam's official site. Pure function over what one fetch of the start page
already gave us (host, title, footer, links) plus two outside signals
(search rank, links seen from official pages). Never used to write 보관함
or 학습 경로 — only to unlock official-grade exploration/date parsing
(verified_official="likely") and to propose 공식 후보 for a human to approve.
"""

from __future__ import annotations

import os
import re
import urllib.parse

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
DEFAULT_CONFIG = {
    "likely_threshold": 5,
    "auto_register": {"min_score": 7, "min_success_days": 3, "require_valid_tls": True, "require_cross_source": True},
    "probation_days": 14,
    "revoke_after_failures": 3,
}


def load_config(path: str | None = None) -> dict:
    """config/official.yaml over DEFAULT_CONFIG (a missing file/key keeps the default)."""
    cfg = {**DEFAULT_CONFIG, "auto_register": dict(DEFAULT_CONFIG["auto_register"])}
    try:
        import yaml

        with open(path or os.path.join(CONFIG_DIR, "official.yaml"), encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, ImportError):
        return cfg
    for k, v in data.items():
        if k == "auto_register" and isinstance(v, dict):
            cfg["auto_register"].update(v)
        else:
            cfg[k] = v
    return cfg


def load_denylist(path: str | None = None) -> list[re.Pattern]:
    try:
        with open(path or os.path.join(CONFIG_DIR, "denylist.txt"), encoding="utf-8") as f:
            lines = [ln.strip() for ln in f]
    except OSError:
        return []
    return [re.compile(ln, re.IGNORECASE) for ln in lines if ln and not ln.startswith("#")]


def is_denied(host: str, title: str = "", denylist: list[re.Pattern] | None = None) -> bool:
    pats = load_denylist() if denylist is None else denylist
    return any(p.search(host or "") or p.search(title or "") for p in pats)


LIKELY_THRESHOLD = int(load_config()["likely_threshold"])
# base domain -> exam words its owner issues (config/official.yaml issuers).
ISSUERS: dict = load_config().get("issuers") or {}

# Korean second-level public-suffix labels where the registrable domain is
# the label in front of them (e.g. "q-net.or.kr", not "or.kr"). Not a full
# public-suffix-list implementation — good enough to scope same-domain
# navigation and key 공식 후보 rows without a PSL dependency.
KR_SLD_SUFFIXES = {"co.kr", "or.kr", "go.kr", "ac.kr", "ne.kr", "pe.kr", "re.kr", "ms.kr", "hs.kr", "es.kr"}


def derive_base_domain(hostname_or_url: str) -> str:
    """"www.topcit.or.kr" / "https://www.topcit.or.kr/x" -> "topcit.or.kr"."""
    host = hostname_or_url or ""
    if "://" in host:
        host = urllib.parse.urlsplit(host).hostname or ""
    labels = host.lower().strip(".").split(".")
    if len(labels) <= 2:
        return ".".join(labels)
    last_two = ".".join(labels[-2:])
    if last_two in KR_SLD_SUFFIXES:
        return ".".join(labels[-3:])
    return last_two


# --- exam names and date-label kinds (shared with server.py) ---------------

# Exam-name aliases (both directions) so "TOEIC" also matches "토익" etc.
EXAM_ALIASES = {
    "토익": "toeic", "텝스": "teps", "오픽": "opic", "토픽": "topik", "제이엘피티": "jlpt",
    "컴활": "컴퓨터활용능력", "한국사": "한국사능력검정", "한자": "한자능력검정", "큐넷": "q-net",
    "sqld": "sql개발자", "sqlp": "sql전문가", "adsp": "데이터분석준전문가", "adp": "데이터분석전문가",
    "dasp": "데이터아키텍처준전문가", "dap": "데이터아키텍처전문가",
    "공채": "공개경쟁채용", "국가직": "국가공무원", "지방직": "지방공무원",  # 공무원 시험: 사용자 말 ↔ 인사처 표기
}


def _ws(s: str | None) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def exam_token_sets(exam_name: str | None) -> list[set[str]]:
    """One set of acceptable spellings per whitespace-separated token of
    exam_name; an event matches when every token matches."""
    if not exam_name:
        return []
    out = []
    for tok in exam_name.split():
        t = _ws(tok)
        if not t:
            continue
        alts = {t}
        for a, b in EXAM_ALIASES.items():
            if t == a or t == b or t.startswith(a) or t.startswith(b):
                alts |= {a, b}
        out.append(alts)
    return out


def same_exam(a: str | None, b: str | None) -> bool:
    """The same exam, aliases included: "TOEIC" ~ "토익", "SQLD" ~ "SQL개발자".
    Both names must cover each other, so "TOEIC" vs "TOEIC 스피킹" (another
    exam) and "HSK" vs "HSK 지필" are not the same — a false "same exam"
    would turn into a false conflict, which revokes a domain."""
    def covered(name, other):
        sets = exam_token_sets(name)
        return bool(sets) and all(any(alt in _ws(other) for alt in alts) for alts in sets)
    return covered(a, b) and covered(b, a)


EXAM_LABEL_RE = re.compile(r"시험일|시험날짜|응시일|시행일|시험기간|examdate|testdate", re.IGNORECASE)
# "필기시험", "실기시험", "정기시험", "시험(1차)": a label that IS the exam
# (ends in 시험) — unless it is about registration or results.
EXAM_NOUN_RE = re.compile(r"시험(?:$|\(|\d|차)|시행$")
REGISTRATION_LABEL_RE = re.compile(r"접수|원서|신청|registration", re.IGNORECASE)
RESULT_LABEL_RE = re.compile(r"발표|결과|성적|합격")


def label_kind(label: str) -> set[str]:
    label = _ws(label)
    kinds = set()
    if label and EXAM_LABEL_RE.search(label):
        kinds.add("exam")
    elif label and EXAM_NOUN_RE.search(label) and not REGISTRATION_LABEL_RE.search(label) and not RESULT_LABEL_RE.search(label):
        kinds.add("exam")
    if label and REGISTRATION_LABEL_RE.search(label):
        kinds.add("registration")
    return kinds


PUBLIC_SUFFIXES = (".or.kr", ".re.kr", ".ac.kr")
# Sales/marketing wording in the footer (academies, publishers, shops).
BAD_FOOTER_RE = re.compile(r"학원|통신판매업|교재|수강|인강|\d위")
MENU_WORDS = ("접수", "일정", "원서", "시험안내", "schedule", "registration", "receipt", "apply")


def _norm(s: str) -> str:
    return re.sub(r"[\s\-_.]+", "", s or "").lower()


def official_score(
    host: str, token_sets: list[set[str]], title: str, footer: str, links: list[dict],
    search_rank: int | None = None, linked_from_official: bool = False,
    denylist: list[re.Pattern] | None = None,
) -> tuple[int, list[str]]:
    """Returns (score, reasons). `token_sets` is server.exam_token_sets(exam_name);
    `denylist` defaults to config/denylist.txt."""
    host = (host or "").lower()
    reg_label = derive_base_domain(host).split(".")[0]
    hnorm = _norm(host)
    alts = {a for s in token_sets for a in s}
    latin = {a for a in alts if re.fullmatch(r"[a-z0-9\-]{3,}", a)}
    score, why = 0, []

    def add(n: int, reason: str) -> None:
        nonlocal score
        score += n
        why.append(f"{'+' if n > 0 else ''}{n} {reason}")

    if any(_norm(a) in hnorm for a in latin):
        add(3, "도메인에 시험명 영문 표기")
    elif alts & {_ws(w) for w in ISSUERS.get(derive_base_domain(host)) or []}:
        add(3, "시험 주관기관 도메인 (config issuers)")
    elif token_sets:
        add(-2, "도메인이 시험명과 무관")
    if alts and any(_norm(a) in _norm(title) for a in alts):
        add(2, "페이지 제목에 시험명")
    if alts and any(_norm(a) in _norm(footer) for a in alts):
        add(1, "footer에 시험명")
    if host.endswith(PUBLIC_SUFFIXES):
        add(2, "공공·비영리 도메인")
    if search_rank is not None and 1 <= search_rank <= 3:
        add(2, f"검색 결과 {search_rank}위")
    if linked_from_official:
        add(3, "공식 사이트에서 링크됨")
    if any(any(w in _norm(l.get("text", "")) or w in (l.get("href") or "").lower() for w in MENU_WORDS) for l in links):
        add(1, "접수·일정 메뉴 있음")
    if is_denied(host, title, denylist):
        add(-6, "denylist (학원·블로그·카페·위키·쇼핑 등)")
    elif BAD_FOOTER_RE.search(footer or ""):
        add(-3, "footer에 판매·광고 문구")
    if reg_label.count("-") >= 2 or re.search(r"\d{3,}", reg_label):
        add(-2, "유사 도메인 의심 (하이픈/숫자 많음)")
    return score, why


# --- auto-registration / revocation decisions (pure; see approve_domain.py) ---


ROUND_RE = re.compile(r"제?\s*(\d{1,4})\s*회")
SAME_ROUND_WINDOW_DAYS = 3


def date_points(ev: dict) -> list[tuple[str, str]]:
    """(kind, ISO date) pairs an event states, kind one of 시험일 / 접수 시작 /
    접수 마감 / 발표 — e.g. "원서접수 2026-11-20~11-27" gives both 접수 points."""
    label, start = ev.get("label") or "", ev.get("start")
    if not label or not start or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
        return []
    end = ev.get("end") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ev.get("end") or "") else start
    kinds, n = label_kind(label), _ws(label)
    if "registration" in kinds:
        if "마감" in n and "시작" not in n:
            return [("접수 마감", end)]
        if "시작" in n and "마감" not in n:
            return [("접수 시작", start)]
        return [("접수 시작", start), ("접수 마감", end)]
    if "exam" in kinds:
        return [("시험일", start)]
    if RESULT_LABEL_RE.search(n):
        return [("발표", start)]
    return []


def _round(ev: dict) -> int | None:
    m = ROUND_RE.search(" ".join(ev.get(k) or "" for k in ("row", "group", "label")))
    return int(m.group(1)) if m else None


def _points(events: list[dict]) -> list[dict]:
    return [{"exam": e.get("exam_name") or "", "kind": k, "date": d, "round": _round(e), "row": e.get("row") or ""}
            for e in events for k, d in date_points(e)]


def compare_sources(cand_events: list[dict], other_events: list[dict], today) -> dict:
    """Each of the candidate's date points is "match" (another source has the
    same exam + kind on the same date), "conflict" (same exam + kind + 회차
    with a different date; with no 회차 on either side, the two nearest
    future dates of that kind within ±3 days count as the same 회차), or
    "incomparable". Returns {"match": [...], "conflict": [...], "incomparable": [...]}."""
    from datetime import date as _date

    today_s = today.isoformat() if isinstance(today, _date) else str(today)
    cand, other = _points(cand_events), _points(other_events)
    out = {"match": [], "conflict": [], "incomparable": []}

    def nearest(points, kind, exam):
        fut = [p["date"] for p in points if p["kind"] == kind and p["date"] >= today_s and same_exam(p["exam"], exam)]
        return min(fut) if fut else None

    for p in cand:
        peers = [o for o in other if o["kind"] == p["kind"] and same_exam(o["exam"], p["exam"])]
        tag = f"{p['exam']} {p['row']} {p['kind']} {p['date']}".replace("  ", " ")
        if not peers:
            out["incomparable"].append(tag)
        elif any(o["date"] == p["date"] for o in peers):
            out["match"].append(tag)
        elif p["round"] is not None and any(o["round"] == p["round"] for o in peers):
            o = next(o for o in peers if o["round"] == p["round"])
            out["conflict"].append(f"{tag} ≠ {o['date']} (같은 {p['round']}회)")
        else:
            mine, theirs = nearest(cand, p["kind"], p["exam"]), nearest(peers, p["kind"], p["exam"])
            if mine == p["date"] and theirs and abs((_date.fromisoformat(theirs) - _date.fromisoformat(mine)).days) <= SAME_ROUND_WINDOW_DAYS:
                out["conflict"].append(f"{tag} ≠ {theirs} (가장 가까운 회차, ±{SAME_ROUND_WINDOW_DAYS}일)")
            else:
                out["incomparable"].append(tag)
    return out


_MD_RE = re.compile(r"^(\d{1,2})월 (\d{1,2})일$")


def _iso_nearest_year(s: str, today) -> str | None:
    """"2026-11-20" as is; a year-less "10월 30일" gets the year that puts it
    closest to `today` (a snippet from last week about "10월 30일 발표" means
    this year, not next)."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s or ""):
        return s
    m = _MD_RE.match(s or "")
    if not m:
        return None
    from datetime import date as _date

    days = []
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            days.append(_date(y, int(m.group(1)), int(m.group(2))))
        except ValueError:
            continue
    return min(days, key=lambda d: abs((d - today).days)).isoformat() if days else None


def search_events(results: list[dict], exam_name: str, today, exclude_domain: str = "") -> list[dict]:
    """Dated, labeled events read off Naver results (제목 + 요약) that name
    `exam_name` and are not on `exclude_domain`. The label is the clause
    right before each date ("…, 접수 11월 20일~27일" -> "접수")."""
    import dates as _dates  # fetch-page/dates.py

    sets = exam_token_sets(exam_name)
    out = []
    for it in results:
        link = it.get("언론사링크") or it.get("링크") or ""
        if exclude_domain and derive_base_domain(link) == exclude_domain:
            continue
        text = re.sub(r"\s+", " ", f"{it.get('제목', '')} {it.get('요약', '')}")
        if not sets or not all(any(a in _ws(text) for a in alts) for alts in sets):
            continue  # a snippet about another exam
        prev = 0
        for sp in _dates.parse_date_spans(text, False, today):
            label = re.split(r"[,.;·|)\]]", text[prev:sp.pos])[-1].strip()[-20:]
            prev = sp.end_pos
            start, end = _iso_nearest_year(sp.start, today), _iso_nearest_year(sp.end, today)
            if label and start:
                out.append({"exam_name": exam_name, "row": "", "label": label, "start": start,
                            "end": end or start, "source": link})
    return out


def compare_with_search(cand_events: list[dict], results: list[dict], exam_name: str, today,
                        exclude_domain: str = "") -> dict:
    """Like compare_sources against search snippets, but a different date is
    only "uncertain" (a news line can be old or about another round), never
    a conflict. Returns {"match", "uncertain", "incomparable"}."""
    r = compare_sources(cand_events, search_events(results, exam_name, today, exclude_domain), today)
    return {"match": r["match"], "uncertain": r["conflict"], "incomparable": r["incomparable"]}


def cross_source_matches(cand_events: list[dict], other_events: list[dict], today) -> list[str]:
    return compare_sources(cand_events, other_events, today)["match"]


def cross_source_conflicts(cand_events: list[dict], other_events: list[dict], today) -> list[str]:
    return compare_sources(cand_events, other_events, today)["conflict"]


def auto_register_decision(cand: dict, cfg: dict, tls_ok: bool, matches: list[str], denied: bool) -> tuple[bool, list[str]]:
    """(register?, reasons) for one not-yet-registered candidate row."""
    ar = cfg["auto_register"]
    why, ok = [], True

    def need(cond: bool, good: str, bad: str) -> None:
        nonlocal ok
        ok = ok and cond
        why.append(good if cond else bad)

    need(not denied, "denylist 아님", "denylist 해당")
    need(cand["success_days"] >= ar["min_success_days"],
         f"{cand['success_days']}일 성공", f"성공 {cand['success_days']}일 < {ar['min_success_days']}일")
    need(cand["score"] >= ar["min_score"], f"점수 {cand['score']}", f"점수 {cand['score']} < {ar['min_score']}")
    if ar.get("require_valid_tls", True):
        need(tls_ok, "TLS 인증서 정상", "TLS 인증서 오류")
    if ar.get("require_cross_source", True):
        need(bool(matches), f"다른 출처와 일치: {', '.join(matches[:3])}", "다른 출처와 일치하는 날짜 없음")
    return ok, why


def revoke_decision(cand: dict, cfg: dict, conflicts: list[str]) -> str | None:
    """Revocation reason for a registered domain, or None to keep it."""
    if conflicts:
        return "다른 출처와 날짜 충돌: " + "; ".join(conflicts[:3])
    if cand.get("consecutive_failures", 0) >= cfg["revoke_after_failures"]:
        return f"{cand['consecutive_failures']}회 연속 실패"
    return None


if __name__ == "__main__":  # self-check
    topcit = [{"text": "Schedule", "href": "/receipt/schedule.do"}]
    s, _ = official_score("www.topcit.or.kr", [{"topcit"}], "Home | TOPCIT", "TOPCIT 운영본부", topcit)
    assert s >= LIKELY_THRESHOLD, s
    s, _ = official_score("www.hackers.co.kr", [{"toeic", "토익"}], "해커스토익-대한민국 1위 영어사이트", "", topcit, search_rank=1)
    assert s < LIKELY_THRESHOLD, s
    s, _ = official_score("www.example.or.kr", [{"toeic", "토익"}], "TOEIC", "해커스 교재 순위", topcit, search_rank=1)
    assert s < LIKELY_THRESHOLD, s
    s, _ = official_score("toeic-exam-2026.com", [{"toeic", "토익"}], "TOEIC 시험 일정", "", topcit)
    assert s < LIKELY_THRESHOLD, s
    # Issuer domain without the exam name in it (config issuers).
    kca_title = "자격시험 > 자격시험일정 > 바리스타 2급 | (사)한국커피협회"
    s, why = official_score("www.kca-coffee.org", exam_token_sets("바리스타 2급"), kca_title, "바리스타", topcit)
    assert s >= LIKELY_THRESHOLD and "+3 시험 주관기관 도메인 (config issuers)" in why, (s, why)
    s, _ = official_score("www.coffee-shop.co.kr", exam_token_sets("바리스타 2급"), kca_title, "", topcit)
    assert s < LIKELY_THRESHOLD, s
    print("ok")
