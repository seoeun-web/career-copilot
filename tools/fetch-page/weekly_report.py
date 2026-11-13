#!/usr/bin/env python3
"""Weekly 점검 report (Mondays 08:10, weekly-report.timer).

Writes tools/data/reports/weekly-YYYY-MM-DD.json and .md (mode 600, dir
700) for the 7 days before today (KST): auto-registered domains with their
reasons, revoked domains with the reason, the 5 unresolved 실패 사례
retried longest ago, retried now (in-process fetch_page, retry=True, real DB — a full success resolves
it), this week's resolved count, and the latest daily regression run
(data/regression_last_run.json, written by run_sites.py --record). Adds one
변경 알림 line pointing at the report; the report itself is served
read-only by notion-records GET /reports and shown in index.html's panel.

    weekly_report.py              # today's report
    weekly_report.py --no-retry   # skip the 실패 사례 retry (no network)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, time, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(HERE)
sys.path.insert(0, TOOLS_DIR)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))
import schedule_cache_store as store  # noqa: E402

REPORT_DIR = os.path.join(TOOLS_DIR, "data", "reports")
NOTICE_TITLE = "[주간 점검] 새 보고서가 있습니다 — 오른쪽 패널에서 확인"


def _split(x: str | None) -> list[str]:
    return [r for r in (x or "").split("; ") if r]


NOTION_SYNC_LOG = os.path.join(TOOLS_DIR, "data", "notion_sync.jsonl")


def notion_sync_summary(since: str, until: str, path: str = NOTION_SYNC_LOG) -> dict:
    """Daily Dify Notion re-sync runs (tools/notion-kb-sync, one JSON line each) in [since, until):
    run count and, per document that failed at least once, the failure count and latest reason."""
    runs = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    run = json.loads(line)
                except ValueError:
                    continue
                if since <= run.get("ran_at", "") < until:
                    runs.append(run)
    except OSError:
        pass
    failed: dict[str, dict] = {}
    for run in sorted(runs, key=lambda r: r["ran_at"]):
        for row in run.get("rows", []):
            if not row.get("ok"):
                f = failed.setdefault(row["name"], {"name": row["name"], "count": 0})
                f["count"] += 1
                f["why"], f["last_at"] = row.get("why", ""), run["ran_at"]
    return {"runs": len(runs), "failed": list(failed.values())}


def build(today, retry: bool = True) -> dict:
    start = datetime.combine(today - timedelta(days=7), time.min, store.KST)
    end = datetime.combine(today, time.min, store.KST)
    since, until = start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")
    changes = store.list_official_changes(since, until)

    import run_sites  # noqa: E402

    retried = []
    if retry:
        import server  # noqa: E402  (fetch-page, in-process, real DB)

        sites = run_sites.load_sites(os.path.join(HERE, "tests", "sites.yaml"))
        call = lambda u, e, retry=False: (server.fetch_page(u, exam_name=e, retry=retry), 0)  # noqa: E731
        retried = run_sites.retry_failures(store, sites, call, today.isoformat())
    else:
        retried = [{"exam_name": f["exam_name"], "start_url": f["start_url"], "count": f["count"], "cause": f["cause"],
                    "now": "재시도 안 함", "sites_yaml_후보": False, "kind": None, "unverifiable": False}
                   for f in store.list_failures_to_retry()[:5]]

    try:
        with open(os.path.join(TOOLS_DIR, "data", "regression_last_run.json"), encoding="utf-8") as f:
            reg = json.load(f)
        rows = run_sites.mark_unverifiable(reg.get("rows", []), "why", "name")
        regression = {"ran_at": reg.get("ran_at"), "passed": sum(r["ok"] for r in rows), "total": len(rows),
                      "failed": [{"name": r["name"], "why": r["why"], "kind": r["kind"]}
                                 for r in rows if not r["ok"] and not r["unverifiable"]],
                      "unverifiable": [{"name": r["name"], "why": r["why"], "kind": r["kind"]}
                                       for r in rows if r["unverifiable"]]}
    except (OSError, ValueError):
        regression = None

    report = {
        "date": today.isoformat(),
        "period": {"start": start.date().isoformat(), "end": (end - timedelta(days=1)).date().isoformat()},
        "auto_registered": [{"domain": r["domain"], "exam_name": r["exam_name"], "registered_at": r["approved_at"],
                             "reasons": _split(r["approve_reasons"])}
                            for r in changes["registered"] if r["source"] == "auto"],
        "revoked": [{"domain": r["domain"], "exam_name": r["exam_name"], "revoked_at": r["revoked_at"],
                     "reason": r["revoke_reason"]} for r in changes["revoked"]],
        "unresolved_total": len(store.list_failures_to_retry()),
        # exam_matched=false: the URL is another exam's page — not retried, needs a new source.
        "source_mismatch": [{"exam_name": f["exam_name"], "start_url": f["start_url"], "count": f["count"],
                             "last_seen": f["last_seen"]}
                            for f in store.list_fetch_failures(unresolved_only=True) if f["cause"] == "exam_matched=false"],
        "failures_top5": [f for f in retried if not f["unverifiable"]],
        "unverifiable": [f for f in retried if f["unverifiable"]],
        "resolved_this_week": store.count_resolved_failures(since, datetime.now(store.KST).isoformat(timespec="seconds")),
        "regression": regression,
        # Runs since the period start up to now, so a failure on report day itself shows up.
        "notion_sync": notion_sync_summary(since, datetime.now(store.KST).isoformat(timespec="seconds")),
    }
    reg_txt = "회귀 결과 없음"
    if regression:
        reg_txt = f"회귀 {regression['passed']}/{regression['total']}"
        if regression["unverifiable"]:
            reg_txt += f" (점검 불가 {len(regression['unverifiable'])})"
    report["summary"] = (f"자동 등록 {len(report['auto_registered'])} · 해제 {len(report['revoked'])} · "
                         f"미해결 실패 {report['unresolved_total']} (재시도 {len(retried)}, "
                         f"점검 불가 {len(report['unverifiable'])}) · 소스 교체 필요 {len(report['source_mismatch'])} · 해결 {report['resolved_this_week']} · {reg_txt} · "
                         f"Notion 동기화 실패 {len(report['notion_sync']['failed'])}")
    return report


def to_markdown(r: dict) -> str:
    out = [f"# 주간 점검 {r['date']}", "", f"기간: {r['period']['start']} ~ {r['period']['end']}", "",
           f"요약: {r['summary']}", "", "## 자동 등록 도메인"]
    out += [f"- {d['domain']} ({d['exam_name']}) — {', '.join(d['reasons'])}" for d in r["auto_registered"]] or ["- 없음"]
    out += ["", "## 해제된 도메인"]
    out += [f"- {d['domain']} ({d['exam_name']}) — {d['reason']}" for d in r["revoked"]] or ["- 없음"]
    def kind(f: dict) -> str:
        return f" [{f['kind']}]" if f.get("kind") else ""

    out += ["", f"## 미해결 실패 {r['unresolved_total']}건 중 재시도 결과 (링크 실패)"]
    out += [f"- {f['exam_name'] or '-'} {f['start_url']} (×{f['count']}, {f['cause']}) → {f['now']}{kind(f)}"
            + (" — sites.yaml 후보" if f["sites_yaml_후보"] else "") for f in r["failures_top5"]] or ["- 없음"]
    out += ["", f"## 소스 교체 필요 {len(r['source_mismatch'])}건 (다른 시험의 페이지 — 재시도하지 않음)"]
    out += [f"- {f['exam_name'] or '-'} {f['start_url']} (×{f['count']}, 마지막 {f['last_seen']})"
            for f in r["source_mismatch"]] or ["- 없음"]
    if r["unverifiable"]:
        out += ["", "## 점검 불가 (점검 환경 문제 — 링크 상태는 확인하지 못함, 다음 점검에서 다시 시도)"]
        out += [f"- {f['exam_name'] or '-'} {f['start_url']} → {f['now']}{kind(f)}" for f in r["unverifiable"]]
    out += ["", f"## 이번 주 해결: {r['resolved_this_week']}건", "", "## 회귀 테스트"]
    g = r["regression"]
    if g:
        out.append(f"- {g['passed']}/{g['total']} 통과 ({g['ran_at']})")
        out += [f"- 실패: {x['name']} — {x['why']}{kind(x)}" for x in g["failed"]]
        if g["unverifiable"]:
            out.append(f"- 점검 불가 {len(g['unverifiable'])}건 (점검 환경 문제): "
                       + ", ".join(f"{x['name']}{kind(x)}" for x in g["unverifiable"]))
    else:
        out.append("- 기록 없음")
    ns = r["notion_sync"]
    out += ["", "## Dify 지식베이스 Notion 동기화"]
    if not ns["runs"]:
        out.append("- 실행 기록 없음 (notion-kb-sync.timer 또는 Dify 컨테이너 확인)")
    else:
        out.append(f"- {ns['runs']}회 실행, 실패한 문서 {len(ns['failed'])}건")
        out += [f"- 실패: {f['name']} (×{f['count']}, 마지막 {f['last_at']}) — {f['why']}" for f in ns["failed"]]
    return "\n".join(out) + "\n"


def _write_600(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)  # an existing file keeps its old mode under O_CREAT


def write(report: dict, report_dir: str = REPORT_DIR) -> str:
    os.makedirs(report_dir, mode=0o700, exist_ok=True)
    os.chmod(report_dir, 0o700)
    base = os.path.join(report_dir, f"weekly-{report['date']}")
    _write_600(base + ".json", json.dumps(report, ensure_ascii=False, indent=2))
    _write_600(base + ".md", to_markdown(report))
    return base


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-retry", action="store_true")
    args = ap.parse_args()
    today = datetime.now(store.KST).date()
    base = write(build(today, retry=not args.no_retry))
    store.add_change_log_entry(exam_name="주간 점검", group="", row="", label="", title=NOTICE_TITLE,
                               status="주간 점검", new_text=os.path.basename(base))
    print(base + ".json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
