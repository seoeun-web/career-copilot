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
import html
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAVER_API_BASE = "https://naverapihub.apigw.ntruss.com/search/v1"
KIND_ENDPOINTS = {"web": "webkr", "blog": "blog", "news": "news"}
DEFAULT_DISPLAY = 10
MAX_DISPLAY = 100
REQUEST_TIMEOUT = 10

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
    elif kind == "news":
        result["발행일"] = item.get("pubDate", "")
        result["언론사링크"] = item.get("originallink", "")
    return result


def naver_search(query, kind="web", display=DEFAULT_DISPLAY) -> dict:
    if not isinstance(query, str) or not query.strip():
        return _fail("query 값이 올바르지 않습니다")

    endpoint = KIND_ENDPOINTS.get(kind)
    if not endpoint:
        return _fail(f"지원하지 않는 kind입니다 (가능한 값: {', '.join(KIND_ENDPOINTS)})")

    if not isinstance(display, int) or isinstance(display, bool) or not (1 <= display <= MAX_DISPLAY):
        return _fail(f"display 값이 올바르지 않습니다 (1~{MAX_DISPLAY})")

    try:
        client_id, client_secret = get_naver_credentials()
    except ConfigError as e:
        logger.error("configuration error: %s", e)
        return _fail("서버 설정 오류")

    params = urllib.parse.urlencode({"query": query, "display": display, "format": "json"})
    req = urllib.request.Request(
        f"{NAVER_API_BASE}/{endpoint}?{params}",
        headers={
            "X-NCP-APIGW-API-KEY-ID": client_id,
            "X-NCP-APIGW-API-KEY": client_secret,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        logger.warning("naver API request failed with status %s", e.code)
        if e.code in (401, 403):
            return _fail(
                "접근 권한이 없습니다 — NAVER Cloud Platform 콘솔에서 해당 Application에 "
                "'검색' API 권한이 선택되어 있는지 확인하세요"
            )
        return _fail(f"Naver API 오류 (status={e.code})")
    except urllib.error.URLError as e:
        return _fail(f"연결 실패: {e.reason}")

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
