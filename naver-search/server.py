#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /search.

Wraps the NAVER API HUB (Naver Cloud Platform) search API. Only
kind="web" (the webkr / web-document search endpoint) is implemented for
now; KIND_ENDPOINTS is structured so adding another kind (news, blog,
...) later is a one-line change.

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
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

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


def _fail(reason: str) -> dict:
    return {"success": False, "message": f"검색 실패: {reason}"}


def build_result_item(kind: str, item: dict) -> dict:
    link = item.get("link", "")
    result = {
        "제목": clean_text(item.get("title", "")),
        "링크": link,
        "요약": clean_text(item.get("description", "")),
        "도메인": urllib.parse.urlsplit(link).hostname or "",
    }
    if kind == "blog":
        result["작성일"] = item.get("postdate", "")
    return result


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
                "제목": title,
                "링크": link,
                "요약": summary,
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


def naver_search(query, kind="web", display=DEFAULT_DISPLAY, sort=None, days=NEWS_DEFAULT_DAYS) -> dict:
    if not isinstance(query, str) or not query.strip():
        return _fail("query 값이 올바르지 않습니다")

    endpoint = KIND_ENDPOINTS.get(kind)
    if not endpoint:
        return _fail(f"지원하지 않는 kind입니다 (가능한 값: {', '.join(KIND_ENDPOINTS)})")

    try:
        client_id, client_secret = get_naver_credentials()
    except ConfigError as e:
        logger.error("configuration error: %s", e)
        return _fail("서버 설정 오류")

    if kind == "news":
        if sort is not None and sort not in ("date", "sim"):
            return _fail("sort 값이 올바르지 않습니다 (date 또는 sim)")
        sort = sort or "date"
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            return _fail("days 값이 올바르지 않습니다 (1 이상의 정수)")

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

    results = [build_result_item(kind, item) for item in data.get("items", [])]

    logger.info("naver search completed (kind=%s, results=%d)", kind, len(results))
    return {"success": True, "query": query, "kind": kind, "총건수": len(results), "results": results}


class SearchHandler(BaseHTTPRequestHandler):
    server_version = "NaverSearchTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/search":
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

        self._send_json(
            200,
            naver_search(
                query=data.get("query"),
                kind=data.get("kind", "web"),
                display=data.get("display", DEFAULT_DISPLAY),
                sort=data.get("sort"),
                days=data.get("days", NEWS_DEFAULT_DAYS),
            ),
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
