"""Shared low-level Notion client (API 2022-06-28) for notion-records and schedule-watch.

notion-templates keeps its own client on purpose (API 2026-03-11, 429 retry, NotionError).
Every token argument may be None: the NOTION_TOKEN environment variable is used then,
so callers can later pass a per-user token instead.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
PAGE_ID_TRAIL_RE = re.compile(r"([0-9a-fA-F]{32})$")

logger = logging.getLogger("notion_records")  # same logger name the warnings always used


class ConfigError(Exception):
    pass


def get_notion_token(token: str | None = None) -> str:
    """The given token, else NOTION_TOKEN from the environment."""
    if token is not None:
        return token
    token = os.environ.get("NOTION_TOKEN")
    if not token:
        raise ConfigError("NOTION_TOKEN environment variable is not set")
    return token


def raw_request(token: str | None, method: str, path: str, payload: dict | None = None,
                version: str = NOTION_VERSION) -> dict:
    """One Notion API call; urllib's HTTPError/URLError propagate unchanged (schedule-watch relies on that)."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{NOTION_API_BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {get_notion_token(token)}",
            "Notion-Version": version,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def notion_request(token: str | None, method: str, path: str, payload: dict | None = None,
                   version: str = NOTION_VERSION) -> dict:
    """raw_request with errors mapped the way notion-records reports them:
    401/403/404 -> PermissionError, other HTTP/network failures -> RuntimeError."""
    try:
        return raw_request(token, method, path, payload, version)
    except urllib.error.HTTPError as e:
        logger.warning("notion API request failed with status %s", e.code)
        if e.code in (401, 403, 404):
            raise PermissionError("no access to the configured Notion resource") from e
        raise RuntimeError(f"Notion API 오류 (status={e.code})") from e
    except urllib.error.URLError as e:
        raise RuntimeError("Notion API에 연결할 수 없습니다") from e


def paginate(token: str | None, method: str, path: str, payload: dict | None = None, request=None) -> list[dict]:
    """All results of a paginated endpoint. request defaults to notion_request (pass raw_request for raw errors)."""
    request = request or notion_request
    results: list[dict] = []
    cursor = None
    while True:
        if method == "GET":
            sep = "&" if "?" in path else "?"
            full_path = f"{path}{sep}page_size=100"
            if cursor:
                full_path += f"&start_cursor={urllib.parse.quote(cursor)}"
            page = request(token, "GET", full_path)
        else:
            body = dict(payload or {})
            body["page_size"] = 100
            if cursor:
                body["start_cursor"] = cursor
            page = request(token, method, path, body)
        results.extend(page.get("results", []))
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
    return results


def extract_page_id_from_url(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    path = url.split("?", 1)[0].rstrip("/")
    segment = path.rsplit("/", 1)[-1]
    m = PAGE_ID_TRAIL_RE.search(segment)
    if not m:
        return None
    hexid = m.group(1).lower()
    return f"{hexid[0:8]}-{hexid[8:12]}-{hexid[12:16]}-{hexid[16:20]}-{hexid[20:32]}"


def fallback_page_url(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"
