#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /fetch.

Fetches a single HTTPS page from an allowlisted domain and extracts any
date/period mentions from its visible text. Never logs in, never follows
a redirect outside the allowlist, never evaluates JavaScript.

Run with `--serve`; listens on PORT (default 8787). Intended to be
registered as a Dify custom tool via openapi.yaml in this directory.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

# Domains this tool is allowed to fetch from. Empty by default — add real
# hostnames here, or extend at runtime via the ALLOWED_DOMAINS env var
# (comma-separated). A subdomain of an allowed domain is allowed too.
DEFAULT_ALLOW: list[str] = []

USER_AGENT = "fetch-page-tool/1.0"
FETCH_TIMEOUT = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
JS_ONLY_TEXT_THRESHOLD = 200  # heuristic: fewer non-whitespace chars than this looks like a JS shell

KST = ZoneInfo("Asia/Seoul")

DATE_PATTERN = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}월\s*\d{1,2}일")
LOGIN_URL_RE = re.compile(r"(?:^|[/.])(login|signin|sign-in|log-in)(?:[/?._-]|$)", re.IGNORECASE)

BLOCK_TAGS = {
    "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "header", "footer", "table", "ul", "ol", "blockquote",
}
SKIP_TAGS = {"script", "style", "noscript", "template"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("fetch_page")


# --- HTML text extraction -----------------------------------------------


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._skip_depth = 0
        self.has_password_input = False

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "input":
            attr_dict = dict(attrs)
            if (attr_dict.get("type") or "").lower() == "password":
                self.has_password_input = True
        if tag in BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag in BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_data(self, data):
        if self._skip_depth:
            return
        self.chunks.append(data)

    def get_text(self) -> str:
        return "".join(self.chunks)


def extract_text_and_login_flag(html_content: str) -> tuple[str, bool]:
    parser = TextExtractor()
    try:
        parser.feed(html_content)
    except Exception:
        pass
    return parser.get_text(), parser.has_password_input


def extract_events(text: str) -> list[dict]:
    events = []
    for raw_line in text.split("\n"):
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        matches = list(DATE_PATTERN.finditer(line))
        if not matches:
            continue
        i = 0
        while i < len(matches):
            m = matches[i]
            if i + 1 < len(matches) and "~" in line[m.end() : matches[i + 1].start()]:
                events.append({"start": m.group(), "end": matches[i + 1].group(), "text": line})
                i += 2
                continue
            events.append({"start": m.group(), "end": m.group(), "text": line})
            i += 1
    return events


def looks_like_login_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return bool(LOGIN_URL_RE.search(parsed.path)) or bool(LOGIN_URL_RE.search(parsed.netloc))


# --- allowlist / SSRF guards ----------------------------------------------


def get_allowed_domains() -> set[str]:
    allowed = {d.lower() for d in DEFAULT_ALLOW}
    for d in os.environ.get("ALLOWED_DOMAINS", "").split(","):
        d = d.strip().lower()
        if d:
            allowed.add(d)
    return allowed


def is_domain_allowed(hostname: str, allowed: set[str]) -> bool:
    hostname = (hostname or "").lower()
    return any(hostname == a or hostname.endswith("." + a) for a in allowed)


def unsafe_host_reason(hostname: str) -> str | None:
    try:
        infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return "도메인을 확인할 수 없습니다"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return "도메인을 확인할 수 없습니다"
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return "사설 IP 또는 로컬 주소로는 요청할 수 없습니다"
    return None


def validate_url_or_reason(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return "https만 허용됩니다"
    if not parsed.hostname:
        return "URL 형식이 올바르지 않습니다"
    allowed = get_allowed_domains()
    if not allowed:
        return "허용된 도메인이 설정되지 않았습니다"
    if not is_domain_allowed(parsed.hostname, allowed):
        return f"허용되지 않는 도메인입니다 (허용: {', '.join(sorted(allowed))})"
    return unsafe_host_reason(parsed.hostname)


# --- fetch orchestration ---------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def normalize_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/%")
    query = urllib.parse.quote(parts.query, safe="=&%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _result(status: str, source: str, message: str, events: list[dict] | None = None) -> dict:
    return {
        "success": True,
        "상태": status,
        "source": source,
        "fetchedAt": datetime.now(KST).isoformat(),
        "events": events or [],
        "message": message,
    }


def _fail(reason: str) -> dict:
    return {"success": False, "message": f"요청 실패: {reason}"}


def fetch_page(url) -> dict:
    if not isinstance(url, str) or not url.strip():
        return _fail("url 값이 올바르지 않습니다")

    current_url = normalize_url(url)
    opener = urllib.request.build_opener(_NoRedirect)

    for _ in range(MAX_REDIRECTS + 1):
        reason = validate_url_or_reason(current_url)
        if reason:
            return _fail(reason)

        if looks_like_login_url(current_url):
            return _result("로그인 필요", url, "로그인 페이지로 이동이 감지됐습니다")

        req = urllib.request.Request(current_url, headers={"User-Agent": USER_AGENT})
        try:
            resp = opener.open(req, timeout=FETCH_TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                location = e.headers.get("Location")
                if not location:
                    return _result("읽을 수 없음", url, f"리다이렉트 응답에 Location이 없습니다 (status={e.code})")
                current_url = normalize_url(urllib.parse.urljoin(current_url, location))
                continue
            return _result("읽을 수 없음", url, f"HTTP 오류 (status={e.code})")
        except TimeoutError:
            return _result("읽을 수 없음", url, "요청 시간이 초과되었습니다")
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                return _result("읽을 수 없음", url, "요청 시간이 초과되었습니다")
            return _result("읽을 수 없음", url, f"연결 실패: {e.reason}")

        with resp:
            content_type = resp.headers.get("Content-Type", "")
            if content_type and "html" not in content_type.lower() and "xml" not in content_type.lower():
                return _result("읽을 수 없음", url, f"HTML 응답이 아닙니다 (Content-Type: {content_type})")

            body = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return _result("읽을 수 없음", url, "응답 크기가 2MB를 초과했습니다")

            charset = resp.headers.get_content_charset() or "utf-8"
            try:
                html_text = body.decode(charset, errors="replace")
            except LookupError:
                html_text = body.decode("utf-8", errors="replace")

        text, has_password_input = extract_text_and_login_flag(html_text)
        if has_password_input:
            return _result("로그인 필요", url, "로그인 폼이 감지됐습니다")

        meaningful_len = len(re.sub(r"\s+", "", text))
        if meaningful_len < JS_ONLY_TEXT_THRESHOLD:
            return _result("읽을 수 없음", url, "자바스크립트 렌더링 페이지로 추정되어 본문을 읽을 수 없습니다")

        return _result("읽음", url, "", events=extract_events(text))

    return _fail("리다이렉트가 너무 많습니다")


# --- HTTP server --------------------------------------------------------


class FetchHandler(BaseHTTPRequestHandler):
    server_version = "FetchPageTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/fetch":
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

        logger.info("fetch request received")
        self._send_json(200, fetch_page(data.get("url")))

    def log_message(self, fmt: str, *args) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    parser = argparse.ArgumentParser(description="fetch_page tool server")
    parser.add_argument("--serve", action="store_true", help="run the HTTP server")
    args = parser.parse_args()

    if not args.serve:
        parser.print_help()
        return

    port = int(os.environ.get("PORT", "8787"))
    server = ThreadingHTTPServer(("0.0.0.0", port), FetchHandler)
    logger.info("fetch_page tool server listening on port %s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
