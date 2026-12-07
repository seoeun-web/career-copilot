#!/usr/bin/env python3
"""Minimal local demo server that wraps a Dify Chatflow app.

- Serves only index.html, calendar.js and the mascot images (STATIC_FILES) on 127.0.0.1.
- GET  /api/health  -> {"ok": true, "key_set": bool}
- POST /api/chat    -> proxies to Dify's /chat-messages endpoint in
                       streaming mode and relays the SSE bytes straight
                       through to the browser as they arrive.

The Dify API key is read ONLY from the DIFY_API_KEY environment variable.
It is never written to a file, logged, or echoed back to the client.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import requests

DIFY_API_BASE = os.environ.get("DIFY_API_BASE", "http://localhost/v1").rstrip("/")
DIFY_API_KEY = os.environ.get("DIFY_API_KEY", "")
STATIC_DIR = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8080"))

STATIC_FILES = {"index.html", "calendar.js"} | {
    f"assets/mascot/{n}.svg" for n in ("greet", "alert", "thinking", "sleepy", "avatar")
} | {"assets/mascot/cat-mascot.png", "assets/mascot/cat-head.png"}
HOST = "127.0.0.1"  # local demo only — never reachable from the network

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "DifyChatDemo/1.0"
    # HTTP/1.1 so we can declare Transfer-Encoding: chunked for the SSE
    # proxy response. Without a declared length or chunked encoding, some
    # HTTP clients (e.g. urllib3's non-chunked read path) buffer the whole
    # body until the connection closes instead of delivering it as it
    # arrives, which defeats streaming.
    protocol_version = "HTTP/1.1"

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- static file serving ----
    def _serve_static(self, url_path):
        if url_path == "/":
            url_path = "/index.html"
        # STATIC_DIR is the home directory (.env files, shell history, dify/):
        # only these exact files are ever served, everything else is 404.
        name = url_path.lstrip("/")
        if name not in STATIC_FILES:
            self.send_error(404, "Not Found")
            return
        file_path = STATIC_DIR / name
        if not file_path.is_file():
            self.send_error(404, "Not Found")
            return
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type", CONTENT_TYPES.get(file_path.suffix, "application/octet-stream")
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/health":
            self._send_json(200, {"ok": True, "key_set": bool(DIFY_API_KEY)})
            return
        if parsed.path == "/api/params":
            self._handle_params()
            return
        self._serve_static(parsed.path)

    # Read-only passthrough of Dify's /parameters (app's start-node input
    # schema). Useful for the demo UI/ops to know what `inputs` the chat
    # API expects; the response never includes the API key.
    def _handle_params(self):
        if not DIFY_API_KEY:
            self._send_json(500, {"error": "DIFY_API_KEY is not set on the server"})
            return
        try:
            upstream = requests.get(
                f"{DIFY_API_BASE}/parameters",
                headers={"Authorization": f"Bearer {DIFY_API_KEY}"},
                timeout=10,
            )
        except requests.RequestException as exc:
            self._send_json(502, {"error": f"upstream connection failed: {exc}"})
            return
        body = upstream.content
        self.send_response(upstream.status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- chat proxy ----
    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/chat":
            self.send_error(404, "Not Found")
            return

        if not DIFY_API_KEY:
            self._send_json(500, {"error": "DIFY_API_KEY is not set on the server"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON body"})
            return

        dify_payload = {
            "inputs": payload.get("inputs") or {},
            "query": payload.get("query", ""),
            "response_mode": "streaming",
            "conversation_id": payload.get("conversation_id") or "",
            "user": payload.get("user") or "demo-user",
        }

        try:
            upstream = requests.post(
                f"{DIFY_API_BASE}/chat-messages",
                headers={
                    "Authorization": f"Bearer {DIFY_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=dify_payload,
                stream=True,
                timeout=(10, 120),
            )
        except requests.RequestException as exc:
            self._send_json(502, {"error": f"upstream connection failed: {exc}"})
            return

        if upstream.status_code != 200:
            body = upstream.content
            self.send_response(upstream.status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            upstream.close()
            return

        # Explicit chunked Transfer-Encoding so clients know this is a
        # framed, incrementally-readable body (not "read until the
        # connection closes"). Each upstream chunk becomes one HTTP chunk,
        # flushed immediately so the browser sees it as soon as Dify sends it.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        try:
            for chunk in upstream.iter_content(chunk_size=None):
                if not chunk:
                    continue
                self.wfile.write(b"%x\r\n" % len(chunk))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            upstream.close()


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Serving on http://localhost:{PORT}  (DIFY_API_KEY set: {bool(DIFY_API_KEY)})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
