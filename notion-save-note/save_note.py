#!/usr/bin/env python3
"""Standalone HTTP tool server exposing POST /save_note.

Saves a note as a Notion sub-page under a fixed-category sub-page of a
single root page (NOTES_ROOT_PAGE_ID). The category sub-page is created
on first use and reused afterwards. Run with `--serve`; listens on PORT
(default 8000). Intended to be registered as a Dify custom tool via
openapi.yaml in this directory.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
MAX_CONTENT_LENGTH = 3000
RICH_TEXT_CHUNK_SIZE = 2000

ALLOWED_CATEGORIES = ("자격증 공부", "프로젝트", "어학", "취업 정보", "기타")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("save_note")


class ConfigError(Exception):
    pass


def get_notion_token() -> str:
    token = os.environ.get("NOTION_TOKEN")
    if not token:
        raise ConfigError("NOTION_TOKEN environment variable is not set")
    return token


def get_notes_root_page_id() -> str:
    root_page_id = os.environ.get("NOTES_ROOT_PAGE_ID")
    if not root_page_id:
        raise ConfigError("NOTES_ROOT_PAGE_ID environment variable is not set")
    return root_page_id


def chunk_text(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def build_children_blocks(content: str, date: str | None) -> list[dict]:
    blocks = []
    if date:
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"Date: {date}"}}]},
            }
        )
    for chunk in chunk_text(content, RICH_TEXT_CHUNK_SIZE):
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": chunk}}]},
            }
        )
    return blocks


def notion_request(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{NOTION_API_BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        logger.warning("notion API request failed with status %s", e.code)
        if e.code in (401, 403, 404):
            raise PermissionError("no access to the configured Notion page") from e
        raise RuntimeError(f"Notion API 오류 (status={e.code})") from e
    except urllib.error.URLError as e:
        raise RuntimeError("Notion API에 연결할 수 없습니다") from e


def find_category_page_id(token: str, root_page_id: str, category: str) -> str | None:
    cursor = None
    while True:
        path = f"/blocks/{root_page_id}/children?page_size=100"
        if cursor:
            path += f"&start_cursor={urllib.parse.quote(cursor)}"
        result = notion_request(token, "GET", path)
        for block in result.get("results", []):
            if block.get("type") == "child_page" and block.get("child_page", {}).get("title") == category:
                return block.get("id")
        if not result.get("has_more"):
            return None
        cursor = result.get("next_cursor")


def create_category_page(token: str, root_page_id: str, category: str) -> str:
    payload = {
        "parent": {"page_id": root_page_id},
        "properties": {"title": {"title": [{"type": "text", "text": {"content": category}}]}},
    }
    result = notion_request(token, "POST", "/pages", payload)
    return result["id"]


def get_or_create_category_page(token: str, root_page_id: str, category: str) -> str:
    existing = find_category_page_id(token, root_page_id, category)
    if existing:
        return existing
    return create_category_page(token, root_page_id, category)


def create_note_page(token: str, parent_page_id: str, title: str, content: str, date: str | None) -> dict:
    payload = {
        "parent": {"page_id": parent_page_id},
        "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}},
        "children": build_children_blocks(content, date),
    }
    return notion_request(token, "POST", "/pages", payload)


def save_note(category, title, content, date=None) -> dict:
    if not isinstance(category, str) or not category.strip():
        return {"success": False, "message": "저장 실패: category 값이 올바르지 않습니다"}
    if category not in ALLOWED_CATEGORIES:
        return {"success": False, "message": f"저장 실패: '{category}'는 등록되지 않은 분류입니다"}
    if not isinstance(title, str) or not title.strip():
        return {"success": False, "message": "저장 실패: title 값이 올바르지 않습니다"}
    if not isinstance(content, str) or not content:
        return {"success": False, "message": "저장 실패: content 값이 올바르지 않습니다"}
    if len(content) > MAX_CONTENT_LENGTH:
        return {"success": False, "message": f"저장 실패: content가 {MAX_CONTENT_LENGTH}자를 초과했습니다"}
    if date is not None and not isinstance(date, str):
        return {"success": False, "message": "저장 실패: date 값이 올바르지 않습니다"}

    try:
        token = get_notion_token()
        root_page_id = get_notes_root_page_id()
    except ConfigError as e:
        logger.error("configuration error: %s", e)
        return {"success": False, "message": "저장 실패: 서버 설정 오류"}

    try:
        category_page_id = get_or_create_category_page(token, root_page_id, category)
        result = create_note_page(token, category_page_id, title, content, date)
    except PermissionError:
        return {"success": False, "message": "저장 실패: 접근 권한이 없습니다"}
    except RuntimeError as e:
        return {"success": False, "message": f"저장 실패: {e}"}

    logger.info("note saved for category '%s'", category)
    return {"success": True, "category": category, "page_url": result.get("url", "")}


class SaveNoteHandler(BaseHTTPRequestHandler):
    server_version = "SaveNoteTool/1.0"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/save_note":
            self._send_json(404, {"success": False, "message": "저장 실패: 지원하지 않는 경로입니다"})
            return

        length = int(self.headers.get("Content-Length", 0) or 0)
        raw_body = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"success": False, "message": "저장 실패: 요청 본문이 올바른 JSON이 아닙니다"})
            return

        if not isinstance(data, dict):
            self._send_json(400, {"success": False, "message": "저장 실패: 요청 본문 형식이 올바르지 않습니다"})
            return

        result = save_note(
            category=data.get("category"),
            title=data.get("title"),
            content=data.get("content"),
            date=data.get("date"),
        )
        self._send_json(200, result)

    def log_message(self, fmt: str, *args) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    parser = argparse.ArgumentParser(description="save_note tool server")
    parser.add_argument("--serve", action="store_true", help="run the HTTP server")
    args = parser.parse_args()

    if not args.serve:
        parser.print_help()
        return

    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), SaveNoteHandler)
    logger.info("save_note tool server listening on port %s", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
