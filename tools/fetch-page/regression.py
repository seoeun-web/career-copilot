"""Regression-judging helpers shared by tests/run_sites.py (the CLI) and weekly_report.py.

Moved out of tests/ so production code doesn't import from the test folder.
Expects fetch-page/ on sys.path (label_kind imports server).
"""
from __future__ import annotations

import re
import urllib.parse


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
    if expect.get("notices"):  # Q-Net 공지사항: titles with a detail URL to pass back to fetch_page
        notices = result.get("notices") or []
        if not notices or not all(n.get("title") and n.get("url") for n in notices):
            reasons.append("공지 목록 없음")
    if expect.get("registration"):
        if not any("registration" in label_kind(ev.get("label")) for ev in events):
            reasons.append("접수 label 없음")
    return not reasons, ", ".join(reasons)


def short(url: str | None, n: int = 60) -> str:
    if not url:
        return ""
    u = re.sub(r"^https://", "", url)
    return u if len(u) <= n else u[: n - 1] + "…"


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
