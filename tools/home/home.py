#!/usr/bin/env python3
"""8080 첫 화면 대시보드 데이터 — no LLM anywhere.

    home.py interests   # daily after schedule-watch: data/interests.json "auto"
    home.py build       # daily 07:50 (+ POST /home/refresh): data/home.json

interests: keyword frequency over the bot's Notion notes (title + top-level
text) and the 일정 DB (제목·구분·메모). Exam names collapse into one 상위
분야 ("자격·어학"); stopwords, particles and number-ish tokens are dropped;
a keyword needs ≥2 mentions; top 5 become "auto". The user's "pinned" are
always in, "blocked" always out (see effective_interests).

build: per interest, naver-search news (3 queries, last 7 days, top 5,
deduped by 언론사링크), 2 shared 채용 트렌드 queries, 일정 DB events in the
next 30 days, unread 변경 알림 + the latest weekly report, and up to 3
rule-based 다음 행동 제안 (see suggest). Written 0600 with generated_at.
A section that fails is left empty and named in "errors".
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(HERE)
DATA_DIR = os.environ.get("HOME_DATA_DIR", os.path.join(TOOLS_DIR, "data"))
INTERESTS_PATH = os.path.join(DATA_DIR, "interests.json")
HOME_PATH = os.path.join(DATA_DIR, "home.json")
NAVER_SEARCH_URL = os.environ.get("NAVER_SEARCH_URL", "http://127.0.0.1:8789/search")
KST = ZoneInfo("Asia/Seoul")

MAX_AUTO = 5
MIN_MENTIONS = 2
MAX_NAME_LEN = 20
NEWS_PER_FIELD = 5
NEWS_DAYS = 7
SCHEDULE_DAYS = 30
REGISTRATION_SOON_DAYS = 14
NOTE_STALE_DAYS = 30
MAX_SUGGESTIONS = 3
TREND_QUERIES = ["청년 고용 형태 변화", "채용 트렌드"]
# 관심 분야 소식 tabs: category -> query suffix (one naver-search call per tab, so each hit carries its tab)
NEWS_CATEGORIES = {"기술": "신기술", "정책": "정책", "트렌드": "채용 동향"}
TIMELINE_WEEKS = 8
TIMELINE_MAX = 10
REG_EXCLUDE_RE = re.compile(r"취소|환불|변경|발표")
# Optional: job_api_test relay for 추천 훈련과정 (both unset → training stays empty with a note, not an error)
TRAINING_API_URL = os.environ.get("TRAINING_API_URL", "")
TRAINING_LIMIT = 5
SEARCH_TERMS = {"자격·어학": "자격증 어학"}  # a 상위 분야 searched by its member words

EXAM_GROUP = "자격·어학"
LANGUAGE_EXAMS = ("TOEIC", "토익", "TEPS", "텝스", "OPIc", "오픽", "TOEFL", "토플", "IELTS", "HSK", "JLPT", "JPT",
                  "TOPIK", "토픽", "TOEIC 스피킹", "토익스피킹", "G-TELP", "지텔프", "FLEX")
CERT_EXAMS = ("정보처리기사", "정보처리산업기사", "SQLD", "SQLP", "ADsP", "ADP", "ITQ", "GTQ", "컴퓨터활용능력", "컴활",
              "한국사능력검정", "한국사", "한자능력검정", "한자", "TOPCIT", "국가기술자격", "산업기사", "기능사",
              "KPC", "MOS", "DIAT", "빅데이터분석기사", "리눅스마스터", "네트워크관리사")

STOPWORDS = set("""
시험 접수 일정 기타 메모 정기 정기접수 특별추가 추가 응시 응시료 결제 원서 원서접수 내일 오늘 어제 예정 시간 마감 발표 결과
신청 제출 준비 정리 노트 기록 관련 내용 위해 대한 그리고 하기 하는 있는 없음 확인 원문 요약 계획 이번 다음 지난 오전 오후
공부 사용자 직접 입력 공식 안됨 날짜 출처 링크 페이지 하위 메인 기간 장소 방법 안내 참고 정보 사항 진행 완료 시작 종료
http https www com kr net org html
""".split())
PARTICLES = ("에서", "으로", "에게", "까지", "부터", "하고", "이랑", "은", "는", "이", "가", "을", "를", "의", "에", "로",
             "와", "과", "도", "만")
TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z][A-Za-z0-9+#.\-]*[A-Za-z0-9+#]|[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://\S+")
LINK_MD_RE = re.compile(r"\[([^\]]*)\]\(https?://[^)\s]+\)")

LANG_RE = re.compile("|".join(re.escape(x) for x in sorted(LANGUAGE_EXAMS, key=len, reverse=True)), re.I)
REG_LABEL_RE = re.compile(r"접수|원서|신청")
GOAL_RE = re.compile(r"목표")


# --- 관심 분야 ----------------------------------------------------------------


def _exam_re(exam_names) -> re.Pattern:
    names = {n for n in [*LANGUAGE_EXAMS, *CERT_EXAMS, *exam_names] if n and len(n) >= 2}
    return re.compile("|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)), re.I)


def _strip_particle(tok: str) -> str:
    for p in PARTICLES:
        if len(tok) - len(p) >= 2 and tok.endswith(p):
            return tok[: -len(p)]
    return tok


def extract_interests(texts: list[str], exam_names=(), limit: int = MAX_AUTO) -> list[str]:
    """Top `limit` keywords (≥ MIN_MENTIONS) across `texts`; every exam name
    counts as EXAM_GROUP. Ties keep first-seen order."""
    exam_re = _exam_re(exam_names)
    counts: Counter[str] = Counter()
    order: dict[str, int] = {}

    def add(word: str) -> None:
        counts[word] += 1
        order.setdefault(word, len(order))

    for text in texts:
        text = URL_RE.sub(" ", LINK_MD_RE.sub(r"\1", text or ""))
        for _ in exam_re.finditer(text):
            add(EXAM_GROUP)
        text = exam_re.sub(" ", text)
        for tok in TOKEN_RE.findall(text):
            tok = _strip_particle(tok)
            if re.search(r"\d", tok) and len(re.findall(r"[A-Za-z]", tok)) < 2:
                continue  # 584회, 2026년, 10시 …
            key = tok.lower() if tok.isascii() else tok
            if key in STOPWORDS or len(tok) < 2:
                continue
            add(tok.upper() if tok.isascii() and len(tok) <= 4 else tok)
    ranked = sorted((w for w, c in counts.items() if c >= MIN_MENTIONS), key=lambda w: (-counts[w], order[w]))
    return ranked[:limit]


def load_interests() -> dict:
    try:
        with open(INTERESTS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return {k: [x for x in data.get(k, []) if isinstance(x, str)] for k in ("auto", "pinned", "blocked")} | (
        {"updated_at": data["updated_at"]} if isinstance(data.get("updated_at"), str) else {})


def effective_interests(d: dict) -> list[str]:
    """pinned first (always), then auto; blocked never."""
    blocked = set(d.get("blocked", []))
    out = []
    for name in [*d.get("pinned", []), *d.get("auto", [])]:
        if name not in blocked and name not in out:
            out.append(name)
    return out


def apply_interest_action(d: dict, action: str, name: str) -> dict:
    """pin / unpin / block / unblock one name. Raises ValueError on bad input."""
    if action not in ("pin", "unpin", "block", "unblock"):
        raise ValueError("action 값이 올바르지 않습니다 (pin, unpin, block, unblock)")
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > MAX_NAME_LEN:
        raise ValueError(f"name은 1~{MAX_NAME_LEN}자여야 합니다")
    d = {k: list(d.get(k, [])) for k in ("auto", "pinned", "blocked")}
    for k in ("pinned", "blocked"):
        if name in d[k]:
            d[k].remove(name)
    if action == "pin":
        d["pinned"].append(name)
    elif action == "block":
        d["blocked"].append(name)
    return d


def write_600(path: str, obj) -> None:
    """Atomic write, created 0600 (never briefly world-readable)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save_interests(d: dict) -> None:
    write_600(INTERESTS_PATH, {"auto": d.get("auto", []), "pinned": d.get("pinned", []),
                               "blocked": d.get("blocked", []), "updated_at": datetime.now(KST).isoformat(timespec="seconds")})


# --- 다음 행동 제안 ------------------------------------------------------------


def _d(s) -> date | None:
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def _field_terms(field: str, exam_names) -> list[str]:
    return [*LANGUAGE_EXAMS, *CERT_EXAMS, *exam_names] if field == EXAM_GROUP else [field]


def suggest(today: date, schedule: list[dict], notes: list[dict], cache: list[dict], interests: list[str],
            exam_names=(), limit: int = MAX_SUGGESTIONS) -> list[dict]:
    """Rule-based, one suggestion per rule (in this order), at most `limit`:
      1. 보관함 접수 starting within 14 days, exam not in the 일정 DB
      2. an interest with no related note
      3. a 어학 exam in the 일정 DB with no 목표 in its memo
      4. no note written in the last 30 days
    schedule: [{title, memo, start}], notes: [{title, text, created_time}],
    cache: 보관함 rows [{exam_name, label, start}]."""
    out = []
    sched_hay = " ".join(_norm(r.get("title")) for r in schedule)
    note_hay = " ".join(_norm(f"{n.get('title', '')} {n.get('text', '')}") for n in notes)

    soon = sorted(
        (r for r in cache if REG_LABEL_RE.search(r.get("label") or "")
         and (d := _d(r.get("start"))) and today <= d <= today + timedelta(days=REGISTRATION_SOON_DAYS)
         and _norm(r.get("exam_name")) not in sched_hay),
        key=lambda r: r["start"])
    if soon:
        r = soon[0]
        out.append({"rule": "registration", "title": f"{r['exam_name']} 접수 일정 저장하기",
                    "reason": f"{r['start'][5:].replace('-', '/')}부터 {r['label']}",
                    "prompt": f"{r['exam_name']} {r['label']} 일정({r['start']}부터)을 내 일정에 저장해줘."})

    for field in interests:
        if not any(_norm(t) in note_hay for t in _field_terms(field, exam_names)):
            out.append({"rule": "activity", "title": f"{field} 관련 활동 기록 남기기",
                        "reason": "관심 분야인데 관련 노트가 없어요",
                        "prompt": f"{field} 관련해서 최근에 한 활동을 노트로 남기고 싶어. 어떤 항목으로 정리하면 좋을지 알려주고 같이 기록해줘."})
            break

    for r in schedule:
        m = LANG_RE.search(r.get("title") or "")
        if m and not GOAL_RE.search(r.get("memo") or ""):
            out.append({"rule": "goal", "title": "목표 점수 정하기", "reason": f"{r['title']} 일정에 목표 점수 메모가 없어요",
                        "prompt": f"{m.group(0)} 목표 점수를 정하고 싶어. 내 일정에 맞춰 현실적인 목표를 같이 정하고 일정 메모에 남겨줘."})
            break

    last = max((d for n in notes if (d := _d(n.get("created_time")))), default=None)
    if last is None or (today - last).days > NOTE_STALE_DAYS:
        out.append({"rule": "recap", "title": "최근 활동 정리하기",
                    "reason": "30일 넘게 새 노트가 없어요" if last else "아직 작성한 노트가 없어요",
                    "prompt": "최근 한 달 동안 한 활동을 정리해서 노트로 남기고 싶어. 질문하면서 같이 정리해줘."})
    return out[:limit]


def upcoming_schedule(rows: list[dict], today: date, days: int = SCHEDULE_DAYS) -> list[dict]:
    """일정 DB rows starting within `days`, or still running today."""
    out = []
    for r in rows:
        start, end = _d((r.get("date") or {}).get("start")), _d((r.get("date") or {}).get("end"))
        if start is None or (end or start) < today or start > today + timedelta(days=days):
            continue
        out.append({"title": r.get("title") or "", "start": start.isoformat(), "end": end.isoformat() if end else None,
                    "category": r.get("category"), "d_day": (start - today).days, "source": r.get("source")})
    return sorted(out, key=lambda x: x["start"])


# --- data sources ------------------------------------------------------------


def _notion_server():
    """notion-records/server.py, for its Notion helpers (env: NOTION_* from its .env)."""
    spec = importlib.util.spec_from_file_location("notion_records_server", os.path.join(TOOLS_DIR, "notion-records", "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _block_text(block: dict) -> str:
    body = block.get(block.get("type", ""), {}) or {}
    return "".join(t.get("plain_text", "") for t in body.get("rich_text", []) or [])


def gather_notion() -> tuple[list[dict] | None, list[dict] | None, dict]:
    """(일정 DB rows, bot notes with text, errors) — None for a part that failed."""
    errors = {}
    try:
        ns = _notion_server()
        token = ns.get_notion_token()
    except Exception as e:
        return None, None, {"notion": f"Notion 설정 오류: {e}"}
    schedule = None
    try:
        r = ns.list_schedule(token, ns.get_records_db_id())
        if r.get("success"):
            schedule = r["rows"]
        else:
            errors["schedule"] = r.get("message", "일정 조회 실패")
    except Exception as e:
        errors["schedule"] = str(e)
    notes = None
    try:
        r = ns.list_notes(token)
        if not r.get("success"):
            raise RuntimeError(r.get("message", "노트 조회 실패"))
        notes = []
        for row in r["rows"]:
            text = ""
            pid = ns.extract_page_id_from_url(row.get("page_url"))
            if pid:
                try:
                    text = "\n".join(_block_text(b) for b in ns.paginate(token, "GET", f"/blocks/{pid}/children"))
                except Exception:
                    text = ""
            notes.append({"title": row.get("title") or "", "text": text, "created_time": row.get("created_time")})
    except Exception as e:
        errors["notes"] = str(e)
    return schedule, notes, errors


def registration_timeline(cache: list[dict], today: date, weeks: int = TIMELINE_WEEKS, limit: int = TIMELINE_MAX) -> list[dict]:
    """보관함 접수/원서/신청 periods overlapping [today, today + weeks), one row per exam holding its periods
    (a weekly-round exam would otherwise fill the board); rows ordered by their earliest period end."""
    horizon = today + timedelta(weeks=weeks)
    rows: dict[str, dict] = {}
    for r in cache:
        s, e = _d(r.get("start")), _d(r.get("end")) or _d(r.get("start"))
        label = r.get("label") or ""
        if not (s and e and REG_LABEL_RE.search(label) and not REG_EXCLUDE_RE.search(label) and r.get("year_known", True)):
            continue
        if e < today or s >= horizon or e < s:
            continue
        row = rows.setdefault(r.get("exam_name") or "", {"exam": r.get("exam_name") or "", "source": r.get("source") or "", "periods": []})
        p = {"label": label, "start": s.isoformat(), "end": e.isoformat()}
        if all((q["start"], q["end"]) != (p["start"], p["end"]) for q in row["periods"]):
            row["periods"].append(p)
    for row in rows.values():  # overlapping/adjacent rounds (weekly 접수) read as one open stretch
        merged: list[dict] = []
        for p in sorted(row["periods"], key=lambda p: (p["start"], p["end"])):
            if merged and _d(p["start"]) <= _d(merged[-1]["end"]) + timedelta(days=1):
                merged[-1]["end"] = max(merged[-1]["end"], p["end"])
            else:
                merged.append(dict(p))
        row["periods"] = merged
    return sorted(rows.values(), key=lambda r: (min(p["end"] for p in r["periods"]), r["exam"]))[:limit]


def training_courses(keyword: str) -> list[dict]:
    """추천 훈련과정 via the job_api_test relay (GET /training/search). Contact fields are left out on purpose."""
    url = TRAINING_API_URL.rstrip("/") + "/training/search?" + urllib.parse.urlencode({"keyword": keyword, "limit": TRAINING_LIMIT})
    req = urllib.request.Request(url, headers={"X-API-Key": os.environ.get("TRAINING_API_KEY", "")})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read())
    if data.get("status") not in ("ok", "no_result"):
        raise RuntimeError(data.get("reason") or "훈련과정 조회 실패")
    keep = ("title", "institution", "address", "start_date", "end_date", "delivery", "seats_left_estimate", "detail_url")
    return [{k: it.get(k) for k in keep} for it in data.get("items") or []]


def _exam_names() -> list[str]:
    sys.path.insert(0, TOOLS_DIR)
    import schedule_cache_store as store  # noqa: E402

    return sorted({r["exam_name"] for r in store.list_cache_entries(None)})


def naver_news(queries: list[str], days: int = NEWS_DAYS) -> list[dict]:
    body = json.dumps({"queries": queries, "kind": "news", "days": days}).encode()
    req = urllib.request.Request(NAVER_SEARCH_URL, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        data = json.loads(resp.read())
    if not data.get("success"):
        raise RuntimeError(data.get("message") or "뉴스 검색 실패")
    return data.get("results", [])


def news_items(results: list[dict], seen: set[str], limit: int = NEWS_PER_FIELD, terms=()) -> list[dict]:
    """Top `limit`, deduped by 언론사링크 across the whole page (`seen`).
    With `terms`, the title or summary must name one of them (naver-search
    keeps a hit that matches any one query word — "채용" alone is too loose)."""
    out = []
    for r in results:
        url = r.get("언론사링크") or r.get("링크") or ""
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        if terms and not any(_norm(t) in _norm(f"{r.get('제목')} {r.get('요약')}") for t in terms):
            continue
        seen.add(url)
        press = (urllib.parse.urlsplit(url).hostname or "").removeprefix("www.")
        out.append({"title": r.get("제목") or "", "url": url, "press": press, "date": r.get("발행일")})
        if len(out) >= limit:
            break
    return out


# --- commands ----------------------------------------------------------------


def cmd_interests() -> dict:
    schedule, notes, errors = gather_notion()
    if schedule is None and notes is None:
        raise SystemExit(f"Notion을 읽지 못해 관심 분야를 갱신하지 않았습니다: {errors}")
    texts = [f"{n['title']}\n{n['text']}" for n in notes or []]
    texts += [f"{r.get('title') or ''} {r.get('category') or ''} {r.get('memo') or ''}" for r in schedule or []]
    d = load_interests()
    d["auto"] = extract_interests(texts, _exam_names())
    save_interests(d)
    return d


def cmd_build() -> dict:
    sys.path.insert(0, TOOLS_DIR)
    import schedule_cache_store as store  # noqa: E402

    now = datetime.now(KST)
    today = now.date()
    errors: dict[str, str] = {}
    schedule, notes, n_err = gather_notion()
    errors.update(n_err)
    idata = load_interests()
    interests = effective_interests(idata)

    try:
        cache = store.list_cache_entries(None)
    except Exception as e:
        cache = []
        errors["cache"] = str(e)
    exam_names = sorted({r["exam_name"] for r in cache})

    seen: set[str] = set()
    news: dict[str, list[dict]] = {}
    for field in interests:
        q = SEARCH_TERMS.get(field, field)
        terms = [*q.split(), *(_field_terms(field, exam_names) if field == EXAM_GROUP else [])]
        news[field] = []
        try:
            for cat, suffix in NEWS_CATEGORIES.items():
                news[field] += [{**it, "category": cat} for it in news_items(naver_news([f"{q} {suffix}"]), seen, terms=terms)]
        except Exception as e:
            errors[f"news:{field}"] = str(e)
    try:
        trends = news_items(naver_news(TREND_QUERIES), seen)
    except Exception as e:
        trends = []
        errors["trends"] = str(e)

    training, training_note = [], ""
    if not TRAINING_API_URL:
        training_note = "추천 훈련과정 연결이 설정되지 않았어요 (TRAINING_API_URL)"
    elif not interests:
        training_note = "관심 분야를 정하면 맞는 훈련과정을 찾아 드려요"
    else:
        try:
            training = training_courses(interests[0])
            if not training:
                training_note = f"'{interests[0]}' 관련 모집 중인 과정이 없어요"
        except Exception as e:
            errors["training"] = str(e)

    suggestions = []
    if schedule is not None and notes is not None:
        suggestions = suggest(today, schedule, notes, cache, interests, exam_names)
    else:
        errors["suggestions"] = "Notion을 읽지 못해 제안을 만들지 못했습니다"

    alerts = {"change_log": [], "report": None}
    try:
        alerts["change_log"] = [
            {"title": r["title"], "label": r["label"], "old": r["old_text"] or "", "new": r["new_text"] or "",
             "status": r.get("status"), "occurred_at": r["occurred_at"]}
            for r in store.list_unread_change_log()[:5]
        ]
    except Exception as e:
        errors["change_log"] = str(e)
    reports_dir = os.path.join(DATA_DIR, "reports")
    try:
        names = sorted((n for n in os.listdir(reports_dir) if re.fullmatch(r"weekly-\d{4}-\d{2}-\d{2}\.json", n)), reverse=True)
    except OSError:
        names = []
    if names:
        day = names[0][len("weekly-"):-len(".json")]
        try:
            with open(os.path.join(reports_dir, names[0]), encoding="utf-8") as f:
                summary = json.load(f).get("summary", "")
            alerts["report"] = {"date": day, "summary": summary, "new": (today - date.fromisoformat(day)).days <= 7}
        except (OSError, ValueError) as e:
            errors["report"] = str(e)

    home = {
        "generated_at": now.isoformat(timespec="seconds"),
        "interests": interests,
        "interests_detail": {k: idata.get(k, []) for k in ("auto", "pinned", "blocked")},
        "schedule": upcoming_schedule(schedule, today) if schedule is not None else [],
        "timeline": registration_timeline(cache, today),
        "training": training,
        "training_note": training_note,
        "suggestions": suggestions,
        "news": news,
        "trends": trends,
        "alerts": alerts,
        "errors": errors,
    }
    write_600(HOME_PATH, home)
    return home


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("interests", "build"):
        print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
        return 2
    if argv[1] == "interests":
        d = cmd_interests()
        print(json.dumps({"auto": d["auto"], "effective": effective_interests(d)}, ensure_ascii=False))
    else:
        h = cmd_build()
        print(json.dumps({"generated_at": h["generated_at"], "interests": h["interests"],
                          "news": {k: len(v) for k, v in h["news"].items()}, "trends": len(h["trends"]),
                          "schedule": len(h["schedule"]), "suggestions": [s["title"] for s in h["suggestions"]],
                          "errors": h["errors"], "bytes": os.path.getsize(HOME_PATH)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
