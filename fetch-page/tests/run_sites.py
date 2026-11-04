#!/usr/bin/env python3
"""fetch-page regression run over tests/sites.yaml.

    run_sites.py                 # via the running server (FETCH_PAGE_URL, default http://127.0.0.1:8787/fetch)
    run_sites.py --fresh         # in-process, empty scratch DB (no learned routes) — tests exploration itself
    run_sites.py --only TOPIK    # one site (name substring), repeatable
    run_sites.py --record        # log newly failing / recovered sites to 변경 알림

Prints a markdown table per site: pass, chosen page, method, labeled
events, seconds, response size. Exit code 1 if any site failed.

--record compares with the previous recorded run (data/regression_last.json)
and adds one 변경 알림 entry per site whose pass/fail flipped, so a site
that stays broken isn't re-announced every day. Meant to run daily right
after schedule-watch (see fetch-page-regression.service).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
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


def load_sites(path: str) -> list[dict]:
    import yaml  # PyYAML (system python has it; the venv may not)

    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)["sites"]


def call_http(url: str, exam_name: str, endpoint: str) -> tuple[dict, int]:
    body = json.dumps({"url": url, "exam_name": exam_name}).encode()
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    return json.loads(raw), len(raw)


def make_inprocess():
    db = os.path.join(tempfile.mkdtemp(prefix="fp-regress-"), "cache.db")
    os.environ["SCHEDULE_CACHE_DB_PATH"] = db
    sys.path.insert(0, TOOL_DIR)
    import server  # noqa: E402

    def call(url: str, exam_name: str) -> tuple[dict, int]:
        r = server.fetch_page(url, exam_name=exam_name)
        return r, len(json.dumps(r, ensure_ascii=False).encode())

    return call


def judge(result: dict, expect: dict, today: str) -> tuple[bool, str]:
    if expect.get("unavailable"):
        ok = result.get("success") and result.get("상태") == "읽을 수 없음"
        return bool(ok), "" if ok else "사이트가 비어 있는데 일정을 반환함"
    if not result.get("success") or result.get("상태") != "읽음":
        return False, result.get("message") or result.get("상태") or "실패"
    events = result.get("events", [])
    reasons = []
    if expect.get("exam_matched", True) and result.get("exam_matched") is False:
        reasons.append("exam_name 불일치")
    if expect.get("upcoming_exam"):
        ok = any(
            "exam" in label_kind(ev.get("label")) and re.match(r"\d{4}-", ev.get("end") or "") and ev["end"] >= today
            for ev in events
        )
        if not ok:
            reasons.append("다가오는 시험일 없음")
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
    ap.add_argument("--endpoint", default=os.environ.get("FETCH_PAGE_URL", "http://127.0.0.1:8787/fetch"))
    args = ap.parse_args()

    sites = load_sites(args.sites)
    if args.only:
        sites = [s for s in sites if any(o in s["name"] for o in args.only)]
    call = make_inprocess() if args.fresh else (lambda u, e: call_http(u, e, args.endpoint))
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

    if args.record:
        record(rows)
    return 0 if passed == len(rows) else 1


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
    for r in rows:
        prev = last.get(r["name"])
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
        json.dump({r["name"]: r["ok"] for r in rows}, f, ensure_ascii=False)


if __name__ == "__main__":
    sys.exit(main())
