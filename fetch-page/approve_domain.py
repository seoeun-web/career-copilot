#!/usr/bin/env python3
"""The only way fetch-page's allowlist grows beyond ALLOWED_DOMAINS.

    approve_domain.py <domain>          # register manually (source="manual")
    approve_domain.py --revoke <domain> # revoke (reason "수동 해제")
    approve_domain.py --list            # candidates, registered, revoked
    approve_domain.py --auto            # daily, after schedule-watch (see README)

--auto registers a 공식 후보 when ALL of config/official.yaml's
auto_register conditions hold (success days, score, valid TLS, a date
also seen in another source: 보관함 rows from another domain, or Naver
search results not on that domain) and it isn't on config/denylist.txt;
it revokes a registered domain whose dates conflict with another source
or that failed `revoke_after_failures` times in a row. Neither the model
nor any HTTP API can do any of this.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import official  # noqa: E402
import schedule_cache_store as store  # noqa: E402

NAVER_SEARCH_URL = os.environ.get("NAVER_SEARCH_URL", "http://127.0.0.1:8789/search")
FULL_DATE_RE = re.compile(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})")
MD_RE = re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일")


base_domain = official.derive_base_domain


def normalize_stored_domains() -> int:
    """One-time-safe migration: merge rows saved under "www.x" (or any
    non-base host) into "x". Returns how many rows were merged."""
    n = 0
    for r in store.list_official_candidates(include_all=True):
        if base_domain(r["domain"]) != r["domain"]:
            store.merge_candidate_domain(r["domain"], base_domain(r["domain"]))
            n += 1
    return n


def tls_ok(domain: str) -> bool:
    """A full certificate + hostname verification against domain or www.domain."""
    ctx = ssl.create_default_context()
    for host in (domain, "www." + domain):
        try:
            with socket.create_connection((host, 443), timeout=10) as sock, ctx.wrap_socket(sock, server_hostname=host):
                return True
        except (OSError, ssl.SSLError):
            continue
    return False


def dates_in_text(text: str, cand_dates: set[str]) -> set[str]:
    """Candidate ISO dates that appear in `text` (YYYY.M.D, or M월 D일 matched by month/day)."""
    found = set()
    for y, m, d in FULL_DATE_RE.findall(text):
        found.add(f"{int(y):04d}-{int(m):02d}-{int(d):02d}")
    md = {(int(m), int(d)) for m, d in MD_RE.findall(text)}
    for iso in cand_dates:
        if (int(iso[5:7]), int(iso[8:10])) in md:
            found.add(iso)
    return found & cand_dates


def other_cache_events(exam_name: str, domain: str) -> list[dict]:
    """보관함 rows of the same exam (aliases included) from any other domain."""
    if not exam_name:
        return []
    return [r for r in store.list_cache_entries()
            if official.same_exam(r["exam_name"], exam_name) and base_domain(r.get("source") or "") != domain]


def search_matches(exam_name: str, domain: str, cand_dates: set[str]) -> list[str]:
    if not exam_name or not cand_dates:
        return []
    body = json.dumps({"queries": [f"{exam_name} 시험 일정", f"{exam_name} 접수 일정"], "kind": "news"}).encode()
    try:
        req = urllib.request.Request(NAVER_SEARCH_URL, data=body, method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            results = json.loads(resp.read()).get("results", [])
    except (OSError, ValueError):
        return []
    hits = set()
    for it in results:
        link = it.get("언론사링크") or it.get("링크") or ""
        if base_domain(link) == domain:
            continue
        hits |= dates_in_text(f"{it.get('제목', '')} {it.get('요약', '')}", cand_dates)
    return sorted(hits)


def run_auto(cfg: dict | None = None, tls_check=tls_ok, search=search_matches) -> dict:
    """One daily pass. Returns {"registered": [...], "revoked": [...]} (also in the DB)."""
    cfg = cfg or official.load_config()
    today = datetime.now(store.KST).date()
    deny = official.load_denylist()
    out = {"registered": [], "revoked": []}

    for cand in store.list_official_candidates():
        domain = cand["domain"]
        events = store.list_candidate_events(domain)
        denied = official.is_denied(domain, cand["title"], deny)
        if denied or cand["success_days"] < cfg["auto_register"]["min_success_days"]:
            continue  # cheap rejections first: no TLS/search calls
        matches = official.cross_source_matches(events, other_cache_events(cand["exam_name"], domain), today)
        if not matches:
            matches = [f"검색 {d}" for d in search(cand["exam_name"], domain, {e["start"] for e in events})]
        else:
            matches = [f"보관함 {d}" for d in matches]
        ok, why = official.auto_register_decision(cand, cfg, tls_check(domain), matches, denied)
        if ok:
            reasons = [x for x in cand["reasons"].split("; ") if x] + why
            store.register_official_domain(domain, "auto", reasons)
            out["registered"].append({"domain": domain, "exam_name": cand["exam_name"], "reasons": reasons})

    for reg in store.list_registered_domains():
        domain = reg["domain"]
        events = store.list_candidate_events(domain)
        latest = max((e["seen_at"] for e in events), default="")
        # Only the latest fetch's dates: an older, since-corrected date isn't a conflict.
        conflicts = official.cross_source_conflicts(
            [e for e in events if e["seen_at"] == latest], other_cache_events(reg["exam_name"], domain), today)
        reason = official.revoke_decision(reg, cfg, conflicts)
        if reason and store.revoke_official_domain(domain, reason):
            out["revoked"].append({"domain": domain, "exam_name": reg["exam_name"], "reason": reason})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("domain", nargs="?")
    g.add_argument("--revoke", metavar="DOMAIN")
    g.add_argument("--list", action="store_true")
    g.add_argument("--auto", action="store_true")
    args = ap.parse_args()
    normalize_stored_domains()

    if args.auto:
        print(json.dumps(run_auto(), ensure_ascii=False, indent=2))
        return 0
    if args.list:
        for r in store.list_official_candidates(include_all=True):
            state = "해제됨" if r["revoked_at"] else ("등록됨" if r["approved_at"] else "후보")
            extra = r["revoke_reason"] if r["revoked_at"] else (f"{r['source']} {r['approved_at']}" if r["approved_at"] else "")
            print(f"{state}\t{base_domain(r['domain'])}\t{r['exam_name']}\t점수 {r['score']}\t성공 {r['success_days']}일\t"
                  f"연속실패 {r['consecutive_failures']}\t{extra}")
        return 0
    if args.revoke:
        ok = store.revoke_official_domain(base_domain(args.revoke.strip()), "수동 해제")
        print("해제했습니다" if ok else "등록된 도메인이 아닙니다")
        return 0 if ok else 1
    domain = base_domain(args.domain.strip())
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", domain):
        print("도메인 형식이 올바르지 않습니다", file=sys.stderr)
        return 1
    store.register_official_domain(domain, "manual", ["수동 승인"])
    print(f"{domain} 등록 (source=manual)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
