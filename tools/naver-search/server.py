#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /search.

Wraps the NAVER API HUB (Naver Cloud Platform) search API. kind="web"
(webkr) returns raw results; kind="news" and kind="blog" each fetch a
wider raw page from Naver and filter it server-side on their own terms
(see filter_news_items / filter_blog_items).

Run with `--serve`; listens on PORT (default 8789). Intended to be
registered as a Dify custom tool via openapi.yaml in this directory.
"""

from __future__ import annotations

import argparse
import difflib
import html
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import official_domains as _od  # ../official_domains.py: fetch_page와 같은 공식 기준

NAVER_API_BASE = "https://naverapihub.apigw.ntruss.com/search/v1"
KIND_ENDPOINTS = {"web": "webkr", "blog": "blog", "news": "news"}
DEFAULT_DISPLAY = 10
MAX_DISPLAY = 100
REQUEST_TIMEOUT = 10
KST = ZoneInfo("Asia/Seoul")

# kind="news" always fetches this many from Naver, filters server-side,
# and returns at most NEWS_MAX_RESULTS — see filter_news_items.
NEWS_RAW_DISPLAY = 50
NEWS_MAX_RESULTS = 15
NEWS_DEFAULT_DAYS = 30
NEWS_TITLE_SIMILARITY_THRESHOLD = 0.85

# kind="blog" always fetches this many from Naver, drops anything older
# than BLOG_DEFAULT_DAYS, and returns at most BLOG_MAX_RESULTS — see
# filter_blog_items. Ordered by relevance (sim), not date: a 공부법/후기
# post stays useful for years, so recency is the wrong primary sort here.
BLOG_RAW_DISPLAY = 50
BLOG_MAX_RESULTS = 15
BLOG_DEFAULT_DAYS = 1825  # 5 years
SUMMARY_MAX_CHARS = 80

# `queries` (multi-query mode): up to this many phrasings, searched in
# parallel and merged — see naver_multi_search.
MAX_QUERIES = 3
MULTI_MAX_RESULTS = 15
WEB_MULTI_RAW_DISPLAY = 30
# Naver's own entertainment/sports aggregator subdomains (e.g.
# m.entertain.naver.com, sports.news.naver.com) — not real news outlets.
EXCLUDED_NEWS_DOMAIN_RE = re.compile(r"(?:^|\.)(entertain|sports)\.")

TAG_RE = re.compile(r"<[^>]+>")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("naver_search")


class ConfigError(Exception):
    pass


def get_naver_credentials() -> tuple[str, str]:
    client_id = os.environ.get("NAVER_CLIENT_ID")
    client_secret = os.environ.get("NAVER_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise ConfigError("NAVER_CLIENT_ID/NAVER_CLIENT_SECRET environment variables are not set")
    return client_id, client_secret


def clean_text(s: str) -> str:
    return html.unescape(TAG_RE.sub("", s or "")).strip()


def bracket_safe(s: str) -> str:
    """[ ] -> 「 」 in a result title: "[토익 독학] 955점" as a markdown
    link label ("[[토익 독학] 955점](url)") would otherwise end the label
    at the first "]" and break the link."""
    return s.replace("[", "「").replace("]", "」")


def truncate_summary(s: str) -> str:
    """Caps a cleaned 요약/description at SUMMARY_MAX_CHARS, marking a cut
    with "…" so it's clear text was dropped — Naver's own description
    field often runs well past what's useful for a search-result list."""
    if len(s) <= SUMMARY_MAX_CHARS:
        return s
    return s[:SUMMARY_MAX_CHARS].rstrip() + "…"


TAVILY_URL = "https://api.tavily.com/search"
GLOBAL_DEFAULT_RESULTS, GLOBAL_MAX_RESULTS = 5, 10


def web_search_global(query=None, max_results=GLOBAL_DEFAULT_RESULTS) -> dict:
    """해외 기관이 직접 운영하는 시험(AWS·PMI·ETS 등)용 웹 검색. Tavily API를 감싸 naver_search kind=web과
    같은 모양(제목·링크·요약·도메인)으로 돌려주고, 공식 표시는 응답 출구(mark_official)가 붙인다."""
    key = os.environ.get("TAVILY_API_KEY", "")
    if not key:
        return _fail("TAVILY_API_KEY가 설정되지 않았습니다")
    q = (query or "").strip() if isinstance(query, str) else ""
    if not q:
        return _fail("query가 필요합니다")
    try:
        n = max(1, min(int(max_results or GLOBAL_DEFAULT_RESULTS), GLOBAL_MAX_RESULTS))
    except (TypeError, ValueError):
        n = GLOBAL_DEFAULT_RESULTS
    req = urllib.request.Request(TAVILY_URL, data=json.dumps({"query": q, "max_results": n, "search_depth": "basic"}).encode(),
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT * 2) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return _fail(f"Tavily HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        return _fail(f"Tavily 호출 실패 ({type(e).__name__})")
    results = [{"제목": clean_text(it.get("title") or ""), "링크": it.get("url") or "",
                "요약": truncate_summary(clean_text(it.get("content") or "")),
                "도메인": urllib.parse.urlsplit(it.get("url") or "").hostname or ""}
               for it in data.get("results") or [] if it.get("url")]
    return {"success": True, "query": q, "kind": "global", "총건수": len(results), "results": results}


def mark_official(result: dict) -> dict:
    """결과마다 공식 여부(목록·정부 도메인 기준)를 붙이고, 비공식 결과가 있으면 쓰임 제한을 알린다."""
    items = result.get("results") if isinstance(result, dict) else None
    if not items:
        return result
    approved = _od.approved_domains()
    for it in items:
        host = it.get("도메인") or urllib.parse.urlsplit(it.get("링크") or "").hostname or ""
        it["공식"] = _od.is_official_host(host, approved)
    if not all(it["공식"] for it in items):
        result["공식_안내"] = "공식=false 결과는 " + _od.UNOFFICIAL_NOTE
        if result.get("kind") in ("web", "global"):  # 블로그·뉴스 검색은 공식 사이트 찾기가 아니라 후보 집계에서 뺀다
            _od.log_seen("web_search_global" if result["kind"] == "global" else "naver_search",
                         [it.get("도메인") or urllib.parse.urlsplit(it.get("링크") or "").hostname for it in items if not it["공식"]])
    return result


def _fail(reason: str) -> dict:
    return {"success": False, "message": f"검색 실패: {reason}"}


def build_result_item(item: dict) -> dict:
    """kind="web" result shape. blog and news each build their own (with
    작성일/발행일) inside their filter pipelines."""
    link = item.get("link", "")
    return {
        "제목": bracket_safe(clean_text(item.get("title", ""))),
        "링크": link,
        "요약": truncate_summary(clean_text(item.get("description", ""))),
        "도메인": urllib.parse.urlsplit(link).hostname or "",
    }


# --- kind="news" filtering pipeline ---------------------------------------


def parse_pub_date(s: str):
    try:
        return parsedate_to_datetime(s).astimezone(KST).date()
    except (TypeError, ValueError):
        return None


def extract_keywords(query: str) -> list[str]:
    return [t for t in re.split(r"\s+", query.strip()) if t]


def has_any_keyword(text: str, keywords: list[str]) -> bool:
    return any(kw in text for kw in keywords)


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", "", title).lower()


def titles_are_near_duplicates(a: str, b: str) -> bool:
    return difflib.SequenceMatcher(None, normalize_title(a), normalize_title(b)).ratio() >= NEWS_TITLE_SIMILARITY_THRESHOLD


def filter_news_items(raw_items: list[dict], query: str, days: int) -> list[dict]:
    keywords = extract_keywords(query)
    today = datetime.now(KST).date()
    cutoff = today - timedelta(days=days)

    candidates = []
    for item in raw_items:
        pub_date = parse_pub_date(item.get("pubDate", ""))
        if pub_date is None or not (cutoff <= pub_date <= today):
            continue

        title = clean_text(item.get("title", ""))
        summary = clean_text(item.get("description", ""))
        link = item.get("link", "")
        source_link = item.get("originallink") or link

        domain = urllib.parse.urlsplit(source_link).hostname or ""
        if EXCLUDED_NEWS_DOMAIN_RE.search(domain):
            continue
        if keywords and not (has_any_keyword(title, keywords) or has_any_keyword(summary, keywords)):
            continue

        candidates.append(
            {
                "제목": bracket_safe(title),
                "링크": link,
                "요약": truncate_summary(summary),
                "도메인": urllib.parse.urlsplit(link).hostname or "",
                "발행일": pub_date.isoformat(),
                "언론사링크": source_link,
            }
        )

    kept = []
    seen_dedup_keys = set()
    for c in candidates:
        key = c["언론사링크"]
        if key in seen_dedup_keys:
            continue
        if any(titles_are_near_duplicates(c["제목"], k["제목"]) for k in kept):
            continue
        seen_dedup_keys.add(key)
        kept.append(c)

    return kept


# --- kind="blog" filtering pipeline ---------------------------------------


def parse_post_date(s: str):
    """Naver's blog `postdate` is a bare YYYYMMDD string (no timezone, no
    separators). Returns a date, or None if it isn't that shape."""
    s = (s or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return None
    try:
        return datetime.strptime(s, "%Y%m%d").date()
    except ValueError:
        return None


def filter_blog_items(raw_items: list[dict], days: int) -> list[dict]:
    """Keeps posts written within the last `days`, in the order
    exactly as Naver returned it (sort=sim — relevance), and normalizes
    작성일 to YYYY-MM-DD. A post whose postdate can't be parsed is dropped
    rather than guessed at: the whole point of the window is that the
    caller can trust 작성일."""
    today = datetime.now(KST).date()
    cutoff = today - timedelta(days=days)

    kept = []
    for item in raw_items:
        post_date = parse_post_date(item.get("postdate", ""))
        if post_date is None or not (cutoff <= post_date <= today):
            continue
        link = item.get("link", "")
        kept.append(
            {
                "제목": bracket_safe(clean_text(item.get("title", ""))),
                "링크": link,
                "요약": truncate_summary(clean_text(item.get("description", ""))),
                "도메인": urllib.parse.urlsplit(link).hostname or "",
                "작성일": post_date.isoformat(),
            }
        )
    return kept


def call_naver_api(client_id: str, client_secret: str, endpoint: str, query: str, display: int, sort: str | None = None):
    """Returns (data, None) on success or (None, error_message) on failure."""
    params = {"query": query, "display": display, "format": "json"}
    if sort:
        params["sort"] = sort
    encoded = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{NAVER_API_BASE}/{endpoint}?{encoded}",
        headers={
            "X-NCP-APIGW-API-KEY-ID": client_id,
            "X-NCP-APIGW-API-KEY": client_secret,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except urllib.error.HTTPError as e:
        logger.warning("naver API request failed with status %s", e.code)
        if e.code in (401, 403):
            return None, (
                "접근 권한이 없습니다 — NAVER Cloud Platform 콘솔에서 해당 Application에 "
                "'검색' API 권한이 선택되어 있는지 확인하세요"
            )
        return None, f"Naver API 오류 (status={e.code})"
    except urllib.error.URLError as e:
        return None, f"연결 실패: {e.reason}"


def normalize_queries(queries) -> tuple[list[str] | None, str | None]:
    """`queries` → (deduplicated, stripped list, None) or (None, error)."""
    if not isinstance(queries, list) or not queries:
        return None, f"queries 값이 올바르지 않습니다 (문자열 1~{MAX_QUERIES}개 배열)"
    out = []
    for q in queries:
        if not isinstance(q, str) or not q.strip():
            return None, "queries 안에 빈 값이나 문자열이 아닌 값이 있습니다"
        if q.strip() not in out:
            out.append(q.strip())
    if len(out) > MAX_QUERIES:
        return None, f"queries는 최대 {MAX_QUERIES}개입니다"
    return out, None


def naver_search(query=None, kind="web", display=DEFAULT_DISPLAY, sort=None, days=None, queries=None) -> dict:
    """`sort` and `days` default per-kind, never globally: news is
    sort=date / 30 days, blog is sort=sim / 1825 days (5 years). They used
    to share one signature default, which quietly gave blog the news
    window.

    `queries` (1-3 phrasings) switches to naver_multi_search; `query` is
    then ignored. With only `query`, behaviour is exactly as before."""
    if queries is not None:
        queries, qerr = normalize_queries(queries)
        if qerr:
            return _fail(qerr)
    elif not isinstance(query, str) or not query.strip():
        return _fail("query 값이 올바르지 않습니다")

    endpoint = KIND_ENDPOINTS.get(kind)
    if not endpoint:
        return _fail(f"지원하지 않는 kind입니다 (가능한 값: {', '.join(KIND_ENDPOINTS)})")

    try:
        client_id, client_secret = get_naver_credentials()
    except ConfigError as e:
        logger.error("configuration error: %s", e)
        return _fail("서버 설정 오류")

    if kind in ("news", "blog"):
        if sort is not None and sort not in ("date", "sim"):
            return _fail("sort 값이 올바르지 않습니다 (date 또는 sim)")
        sort = sort or ("date" if kind == "news" else "sim")
        if days is None:
            days = NEWS_DEFAULT_DAYS if kind == "news" else BLOG_DEFAULT_DAYS
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            return _fail("days 값이 올바르지 않습니다 (1 이상의 정수)")

    if queries is not None:
        return naver_multi_search(queries, kind, sort, days, client_id, client_secret)

    if kind == "blog":
        data, err = call_naver_api(client_id, client_secret, endpoint, query, BLOG_RAW_DISPLAY, sort=sort)
        if err:
            return _fail(err)

        raw_items = data.get("items", [])
        filtered = filter_blog_items(raw_items, days)
        results = filtered[:BLOG_MAX_RESULTS]

        logger.info(
            "naver blog search completed (raw=%d filtered=%d returned=%d)",
            len(raw_items), len(filtered), len(results),
        )
        return {
            "success": True,
            "query": query,
            "kind": kind,
            "sort": sort,
            "days": days,
            "원본건수": len(raw_items),
            "필터후건수": len(filtered),
            "총건수": len(results),
            "results": results,
        }

    if kind == "news":

        data, err = call_naver_api(client_id, client_secret, endpoint, query, NEWS_RAW_DISPLAY, sort=sort)
        if err:
            return _fail(err)

        raw_items = data.get("items", [])
        filtered = filter_news_items(raw_items, query, days)
        results = filtered[:NEWS_MAX_RESULTS]

        logger.info(
            "naver news search completed (raw=%d filtered=%d returned=%d)",
            len(raw_items), len(filtered), len(results),
        )
        return {
            "success": True,
            "query": query,
            "kind": kind,
            "sort": sort,
            "days": days,
            "원본건수": len(raw_items),
            "필터후건수": len(filtered),
            "총건수": len(results),
            "results": results,
        }

    if not isinstance(display, int) or isinstance(display, bool) or not (1 <= display <= MAX_DISPLAY):
        return _fail(f"display 값이 올바르지 않습니다 (1~{MAX_DISPLAY})")

    data, err = call_naver_api(client_id, client_secret, endpoint, query, display)
    if err:
        return _fail(err)

    results = [build_result_item(item) for item in data.get("items", [])]

    logger.info("naver search completed (kind=%s, results=%d)", kind, len(results))
    return {"success": True, "query": query, "kind": kind, "총건수": len(results), "results": results}


def _search_one(client_id: str, client_secret: str, kind: str, query: str, sort, days) -> dict:
    """One query of a multi-query search, filtered by that kind's own
    existing rules (news relevance uses this query's own keywords).
    Returns {"query", "raw", "filtered", "error"}."""
    endpoint = KIND_ENDPOINTS[kind]
    if kind == "web":
        data, err = call_naver_api(client_id, client_secret, endpoint, query, WEB_MULTI_RAW_DISPLAY)
    else:
        raw_display = BLOG_RAW_DISPLAY if kind == "blog" else NEWS_RAW_DISPLAY
        data, err = call_naver_api(client_id, client_secret, endpoint, query, raw_display, sort=sort)
    if err:
        return {"query": query, "raw": 0, "filtered": [], "error": err}
    raw_items = data.get("items", [])
    if kind == "blog":
        filtered = filter_blog_items(raw_items, days)
    elif kind == "news":
        filtered = filter_news_items(raw_items, query, days)
    else:
        filtered = [build_result_item(item) for item in raw_items]
    return {"query": query, "raw": len(raw_items), "filtered": filtered, "error": None}


def naver_multi_search(queries: list[str], kind: str, sort, days, client_id: str, client_secret: str) -> dict:
    """Searches each phrasing in parallel, filters each with the kind's
    usual rules, merges by link (news: 언론사링크) and drops near-duplicate
    news titles. Order: hits found by more queries first; ties by best
    rank in any query (blog/web — Naver's own relevance order) or newest
    발행일 (news). Each result gets matched_query (every query that found
    it, in request order)."""
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        per_query = list(pool.map(lambda q: _search_one(client_id, client_secret, kind, q, sort, days), queries))

    if all(r["error"] for r in per_query):
        return _fail(per_query[0]["error"])

    merged: dict[str, dict] = {}
    for qi, r in enumerate(per_query):
        for rank, item in enumerate(r["filtered"]):
            key = item.get("언론사링크") or item["링크"]
            entry = merged.get(key)
            if entry is None:
                merged[key] = {"item": dict(item), "matched": [r["query"]], "best_rank": rank, "first_q": qi}
            else:
                if r["query"] not in entry["matched"]:
                    entry["matched"].append(r["query"])
                entry["best_rank"] = min(entry["best_rank"], rank)

    entries = list(merged.values())
    if kind == "news":
        entries.sort(key=lambda e: (-len(e["matched"]), _neg_date(e["item"].get("발행일")), e["best_rank"]))
        deduped = []
        for e in entries:
            dup = next((d for d in deduped if titles_are_near_duplicates(d["item"]["제목"], e["item"]["제목"])), None)
            if dup is None:
                deduped.append(e)
            else:
                for q in e["matched"]:
                    if q not in dup["matched"]:
                        dup["matched"].append(q)
        entries = deduped
    else:
        entries.sort(key=lambda e: (-len(e["matched"]), e["best_rank"], e["first_q"]))

    results = []
    for e in entries[:MULTI_MAX_RESULTS]:
        item = e["item"]
        item["matched_query"] = [q for q in queries if q in e["matched"]]
        results.append(item)

    per_query_report = []
    for r in per_query:
        row = {
            "query": r["query"],
            "원본건수": r["raw"],
            "필터후건수": len(r["filtered"]),
            "반환건수": sum(1 for it in results if r["query"] in it["matched_query"]),
        }
        if r["error"]:
            row["오류"] = r["error"]
        per_query_report.append(row)

    logger.info(
        "naver multi search completed (kind=%s queries=%d merged=%d returned=%d)",
        kind, len(queries), len(entries), len(results),
    )
    response = {
        "success": True,
        "queries": queries,
        "kind": kind,
        "검색어별": per_query_report,
        "합친후건수": len(entries),
        "총건수": len(results),
        "results": results,
    }
    if kind in ("news", "blog"):
        response["sort"] = sort
        response["days"] = days
    return response


KEEP_ITEM = ("제목", "링크", "요약", "공식", "발행일")  # 발행일: 뉴스만 있음 (최신 여부 판단에 필요)
KEEP_TOP = ("success", "kind", "총건수", "results", "공식_안내", "message", "error")


def slim(result: dict) -> dict:
    """모델에게 보낼 응답만 남긴다: 결과는 제목·링크·요약·공식(+뉴스 발행일). matched_query·검색어별 통계·도메인 등은 뺀다."""
    if not isinstance(result, dict):
        return result
    out = {k: result[k] for k in KEEP_TOP if k in result}
    if isinstance(result.get("results"), list):
        out["results"] = [{k: it[k] for k in KEEP_ITEM if k in it} for it in result["results"]]
        out.setdefault("총건수", len(out["results"]))
    return out


def _neg_date(iso: str | None) -> int:
    """Sort key: newest first (missing dates last)."""
    if not iso:
        return 0
    return -int(iso.replace("-", ""))


class SearchHandler(BaseHTTPRequestHandler):
    server_version = "NaverSearchTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        # Dify API 도구는 application/json 응답을 JSON 메시지와 텍스트 메시지로 두 번 넘겨 모델이 같은 결과를 두 번 본다
        # ("tool response: {...}.{...}"). Dify에는 같은 JSON을 text/plain으로 보내 한 번만 전달되게 한다 (fetch_page /fetch/text와 같은 방법).
        self.send_header("Content-Type", f"{'application/json' if self._full() else 'text/plain'}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _full(self) -> bool:
        """내부 호출(home.py·approve_domain.py)은 X-Full-Response: 1로 줄이지 않은 응답(언론사링크·도메인 등)을 받는다."""
        return self.headers.get("X-Full-Response") == "1"

    def _out(self, result: dict) -> dict:
        return result if self._full() else slim(result)

    def do_POST(self) -> None:
        if self.path not in ("/search", "/search/global"):
            self._send_json(404, {"success": False, "message": "지원하지 않는 경로입니다"})
            return

        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, _fail("요청 본문이 올바른 JSON이 아닙니다"))
            return
        if not isinstance(data, dict):
            self._send_json(400, _fail("요청 본문 형식이 올바르지 않습니다"))
            return

        if self.path == "/search/global":
            self._send_json(200, self._out(mark_official(web_search_global(data.get("query"), data.get("max_results", GLOBAL_DEFAULT_RESULTS)))))
            return
        self._send_json(
            200,
            self._out(mark_official(naver_search(
                query=data.get("query"),
                kind=data.get("kind", "web"),
                display=data.get("display", DEFAULT_DISPLAY),
                sort=data.get("sort"),
                days=data.get("days"),
                queries=data.get("queries"),
            ))),
        )

    def log_message(self, fmt: str, *args) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    parser = argparse.ArgumentParser(description="naver_search tool server")
    parser.add_argument("--serve", action="store_true", help="run the HTTP server")
    args = parser.parse_args()

    if not args.serve:
        parser.print_help()
        return

    port = int(os.environ.get("PORT", "8789"))
    server = ThreadingHTTPServer(("0.0.0.0", port), SearchHandler)
    logger.info("naver_search tool server listening on port %s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
