#!/usr/bin/env python3
"""fetch-page regression run over tests/sites.yaml.

    run_sites.py                 # via the running server (FETCH_PAGE_URL, default http://127.0.0.1:8787/fetch)
    run_sites.py --fresh         # in-process, empty scratch DB (no learned routes) — tests exploration itself
    run_sites.py --only TOPIK    # one site (name substring), repeatable
    run_sites.py --record        # log newly failing / recovered sites to 변경 알림

Prints a markdown table per site: pass, chosen page, method, labeled
events, seconds, response size. Exit code 1 if any site failed.

After the sites, the 5 unresolved 실패 사례 retried longest ago
(data/schedule_cache.db, not already in sites.yaml) are retried — a retry
stamps last_retry and never bumps the failure count; one that now comes back complete
and exam-matched is marked resolved and listed as a sites.yaml 후보.
--no-failures skips that.

--record compares with the previous recorded run (data/regression_last.json)
and adds one 변경 알림 entry per site whose pass/fail flipped, so a site
that stays broken isn't re-announced every day. Meant to run daily right
after schedule-watch (see fetch-page-regression.service).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL_DIR = os.path.dirname(HERE)
TOOLS_DIR = os.path.dirname(TOOL_DIR)
KST = ZoneInfo("Asia/Seoul")

sys.path.insert(0, TOOL_DIR)


def label_kind(label: str) -> set[str]:
    """The server's own exam/registration label rules (server._label_kind),
    so the test judges exactly what fetch-page means by 시험일/접수."""
    import server  # noqa: E402  (pure function; importing is cheap)

    return server._label_kind(label or "")


ENV_KINDS = ("DNS 실패", "연결 실패")


def failure_kind(text: str | None) -> str:
    """DNS 실패 / 시간 초과 / 4xx / 5xx / 연결 실패 / 기타, from fetch-page's (or urllib's) message text."""
    t = text or ""
    if "도메인을 확인할 수 없습니다" in t or "name resolution" in t or "Name or service not known" in t:
        return "DNS 실패"
    if "시간이 초과" in t or "timed out" in t:
        return "시간 초과"
    m = re.search(r"(?:status=|HTTP )([45])\d\d", t)
    if m:
        return f"{m.group(1)}xx"
    if "Connection refused" in t or "연결 실패" in t:
        return "연결 실패"
    return "기타"


def mark_unverifiable(rows: list[dict], text_key: str, target_key: str) -> list[dict]:
    """Sets "kind" on every failed row (r["ok"] false). When one environment-type
    kind (DNS 실패 / 연결 실패) hits 2+ different targets in the same run, those
    rows get "unverifiable" (점검 불가): the checker's network or local server
    was down, which says nothing about the links themselves."""
    for r in rows:
        r["kind"] = None if r["ok"] else failure_kind(r[text_key])
        r["unverifiable"] = False
    for k in ENV_KINDS:
        hit = [r for r in rows if r["kind"] == k]
        if len({r[target_key] for r in hit}) >= 2:
            for r in hit:
                r["unverifiable"] = True
    return rows


def load_sites(path: str) -> list[dict]:
    import yaml  # PyYAML (system python has it; the venv may not)

    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)["sites"]


def call_http(url: str, exam_name: str, endpoint: str, retry: bool = False) -> tuple[dict, int]:
    body = json.dumps({"url": url, "exam_name": exam_name, "retry": retry}).encode()
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    return json.loads(raw), len(raw)


def make_inprocess():
    db = os.path.join(tempfile.mkdtemp(prefix="fp-regress-"), "cache.db")
    os.environ["SCHEDULE_CACHE_DB_PATH"] = db
    sys.path.insert(0, TOOL_DIR)
    import server  # noqa: E402

    def call(url: str, exam_name: str, retry: bool = False) -> tuple[dict, int]:
        r = server.fetch_page(url, exam_name=exam_name, retry=retry)
        return r, len(json.dumps(r, ensure_ascii=False).encode())

    return call


def judge(result: dict, expect: dict, today: str) -> tuple[bool, str]:
    if expect.get("unavailable"):
        if not result.get("success"):  # the call itself failed — report that, not "returned a schedule"
            return False, result.get("message") or "실패"
        ok = result.get("상태") == "읽을 수 없음"
        return bool(ok), "" if ok else "사이트가 비어 있는데 일정을 반환함"
    if not result.get("success") or result.get("상태") != "읽음":
        return False, result.get("message") or result.get("상태") or "실패"
    events = result.get("events", [])
    reasons = []
    if expect.get("exam_matched", True) and result.get("exam_matched") is False:
        reasons.append("exam_name 불일치")
    has_upcoming = lambda: any(  # noqa: E731
        "exam" in label_kind(ev.get("label")) and re.match(r"\d{4}-", ev.get("end") or "") and ev["end"] >= today
        for ev in events
    )
    if expect.get("upcoming_or_unannounced"):
        unannounced = result.get("status") == "다음 회차 미공고" and bool((result.get("last_round") or {}).get("date"))
        if not (unannounced or has_upcoming()):
            reasons.append("다음 회차 미공고도 아니고 다가오는 시험일도 없음")
    if expect.get("upcoming_exam"):
        if not has_upcoming():
            reasons.append("다가오는 시험일 없음")
    if expect.get("visited") and not any(expect["visited"] in v.get("url", "") for v in result.get("visited", [])):
        reasons.append(f"{expect['visited']} 미방문")
    if expect.get("source_kind") and result.get("source_kind") != expect["source_kind"]:
        reasons.append(f"source_kind={result.get('source_kind')}")
    if expect.get("upcoming_exam_rows"):
        bare = [ev for ev in events if "exam" in label_kind(ev.get("label")) and re.match(r"\d{4}-", ev.get("end") or "")
                and ev["end"] >= today and not ev.get("row")]
        if bare:
            reasons.append(f"회차 없는 시험일 {len(bare)}건")
    if expect.get("registration_period"):
        if not any("registration" in label_kind(ev.get("label")) and ev.get("start") != ev.get("end") for ev in events):
            reasons.append("접수 기간 없음")
    if expect.get("registration"):
        if not any("registration" in label_kind(ev.get("label")) for ev in events):
            reasons.append("접수 label 없음")
    return not reasons, ", ".join(reasons)


def short(url: str | None, n: int = 60) -> str:
    if not url:
        return ""
    u = re.sub(r"^https://", "", url)
    return u if len(u) <= n else u[: n - 1] + "…"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sites", default=os.path.join(HERE, "sites.yaml"))
    ap.add_argument("--fresh", action="store_true", help="in-process with an empty scratch DB")
    ap.add_argument("--only", action="append", default=[])
    ap.add_argument("--record", action="store_true", help="log pass/fail flips to 변경 알림")
    ap.add_argument("--no-failures", action="store_true", help="don't retry the top 실패 사례")
    ap.add_argument("--endpoint", default=os.environ.get("FETCH_PAGE_URL", "http://127.0.0.1:8787/fetch"))
    args = ap.parse_args()

    sites = load_sites(args.sites)
    # The real store, loaded before --fresh points SCHEDULE_CACHE_DB_PATH at a scratch DB.
    real_store = None if args.no_failures or args.only else load_real_store()
    if args.only:
        sites = [s for s in sites if any(o in s["name"] for o in args.only)]
    call = make_inprocess() if args.fresh else (lambda u, e, retry=False: call_http(u, e, args.endpoint, retry))
    today = datetime.now(KST).date().isoformat()

    rows = []
    for s in sites:
        t0 = time.monotonic()
        try:
            result, size = call(s["url"], s.get("exam_name"))
        except Exception as e:  # server down, timeout…
            result, size = {"success": False, "message": f"호출 실패: {e}"}, 0
        secs = time.monotonic() - t0
        ok, why = judge(result, s.get("expect", {}), today)
        labeled = sum(1 for ev in result.get("events", []) if ev.get("label"))
        rows.append({
            "name": s["name"], "ok": ok, "why": why,
            "page": result.get("final_url") or (s["url"] if result.get("상태") == "읽음" else ""),
            "method": result.get("method", ""), "labeled": labeled, "total": result.get("total_events", 0),
            "complete": result.get("complete"), "secs": secs, "size": size,
            "visited": len(result.get("visited", [])),
        })
        print(f"[{'PASS' if ok else 'FAIL'}] {s['name']} ({secs:.1f}s) {why}", file=sys.stderr, flush=True)

    print("| 사이트 | 통과 | 고른 페이지 | method | label 이벤트 | complete | 방문 | 시간(s) | 응답(KB) | 실패 이유 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(
            f"| {r['name']} | {'✅' if r['ok'] else '❌'} | {short(r['page'])} | {r['method']} | "
            f"{r['labeled']}/{r['total']} | {r['complete']} | {r['visited']} | {r['secs']:.1f} | "
            f"{r['size'] / 1024:.1f} | {r['why']} |"
        )
    passed = sum(r["ok"] for r in rows)
    print(f"\n{passed}/{len(rows)} 통과")

    if real_store is not None:
        retry_failures(real_store, sites, call, today)

    if args.record:
        record(rows)
    return 0 if passed == len(rows) else 1


def load_real_store():
    spec = importlib.util.spec_from_file_location("real_schedule_cache_store", os.path.join(TOOLS_DIR, "schedule_cache_store.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def retry_failures(store, sites: list[dict], call, today: str, limit: int = 5) -> list[dict]:
    """Re-run the unresolved 실패 사례 retried longest ago (not already in
    sites.yaml); a full success is marked resolved (= sites.yaml 후보).
    Prints a markdown table and returns its rows."""
    import server  # noqa: E402
    known = {(s.get("exam_name") or "", s["url"]) for s in sites}
    cases = [f for f in store.list_failures_to_retry() if (f["exam_name"], f["start_url"]) not in known][:limit]
    out, called = [], []
    for f in cases:
        try:
            r, _ = call(f["start_url"], f["exam_name"] or None, retry=True)
            called.append(True)
        except Exception as e:
            r = {"success": False, "message": f"호출 실패: {e}"}
            called.append(False)
        ok, why = judge(r, {"upcoming_exam": True, "registration": True}, today)
        solved = ok and r.get("complete") is True
        normal = r.get("success") and r.get("상태") == "읽음" and r.get("status") in server.NORMAL_STATUSES
        if normal:  # right exam, nothing upcoming: not a failure any more
            why = f"정상: {r['status']}"
        out.append({"exam_name": f["exam_name"], "start_url": f["start_url"], "count": f["count"],
                    "cause": f["cause"], "now": "해결" if solved else (why or r.get("상태") or "실패"),
                    "sites_yaml_후보": solved, "ok": solved or normal,
                    "host": urllib.parse.urlsplit(f["start_url"]).hostname or f["start_url"]})
    mark_unverifiable(out, "now", "host")
    for o, was_called in zip(out, called):
        # 점검 불가 rows keep their place at the front of the retry queue.
        if was_called and not o["unverifiable"]:
            store.mark_fetch_retry(o["exam_name"], o["start_url"])  # --fresh: the call wrote a scratch DB
            if o["ok"]:
                store.resolve_fetch_failure(o["exam_name"], o["start_url"])
        del o["ok"], o["host"]
    if not out:
        print("\n실패 사례: 다시 시도할 항목 없음")
        return out
    print("\n### 실패 사례 재시도 (가장 오래전에 재시도한 5건)\n")
    print("| 시험명 | 시작 주소 | 횟수 | 이전 원인 | 지금 결과 | 분류 | sites.yaml 후보 |")
    print("|---|---|---|---|---|---|---|")
    for o in out:
        kind = "점검 불가" if o["unverifiable"] else (o["kind"] or "")
        print(f"| {o['exam_name']} | {short(o['start_url'])} | {o['count']} | {o['cause']} | {o['now']} | {kind} | "
              f"{'✅' if o['sites_yaml_후보'] else ''} |")
    return out



def record(rows: list[dict]) -> None:
    """One 변경 알림 entry per site whose pass/fail changed since the last
    recorded run (first run: every failing site)."""
    sys.path.insert(0, TOOLS_DIR)
    import schedule_cache_store as cache_store  # noqa: E402

    state_path = os.path.join(TOOLS_DIR, "data", "regression_last.json")
    try:
        with open(state_path, encoding="utf-8") as f:
            last = json.load(f)
    except (OSError, json.JSONDecodeError):
        last = {}
    mark_unverifiable(rows, "why", "name")
    for r in rows:
        prev = last.get(r["name"])
        if r["unverifiable"]:  # 점검 불가: not a pass/fail flip, keep the previous state
            continue
        if prev is None and r["ok"]:
            continue
        if prev is not None and prev == r["ok"]:
            continue
        status = "확인 실패" if not r["ok"] else "정상"
        cache_store.add_change_log_entry(
            exam_name=r["name"], group="", row="", label="fetch-page 회귀 테스트",
            title=f"{r['name']} 일정 자동 확인 {'실패' if not r['ok'] else '복구'}",
            status=status, old_text=None if prev is None else ("통과" if prev else "실패"),
            new_text=r["why"] or "통과",
        )
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump({r["name"]: last[r["name"]] if r["unverifiable"] else r["ok"]
                   for r in rows if not r["unverifiable"] or r["name"] in last}, f, ensure_ascii=False)
    # Full last run, for the weekly report (weekly_report.py).
    with open(os.path.join(TOOLS_DIR, "data", "regression_last_run.json"), "w", encoding="utf-8") as f:
        json.dump({"ran_at": datetime.now(KST).isoformat(timespec="seconds"),
                   "rows": [{"name": r["name"], "ok": r["ok"], "why": r["why"]} for r in rows]}, f, ensure_ascii=False)


if __name__ == "__main__":
    sys.exit(main())
