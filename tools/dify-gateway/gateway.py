#!/usr/bin/env python3
"""Dify 대화 API만 밖으로 여는 게이트웨이 (Cloudflare 터널 → 이 서버 → 로컬 Dify).

Dify 전체(관리 콘솔·로그인·설치 화면)를 터널로 열지 않기 위해 POST /v1/chat-messages 하나만
통과시킨다. 인증은 Dify가 한다 (요청의 Authorization: Bearer app-… 키). 127.0.0.1에만 열린다.
`python3 gateway.py [--port 8790] [--upstream http://localhost]`
"""
import argparse
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALLOWED = {("POST", "/v1/chat-messages")}
MAX_BODY = 32 * 1024
UPSTREAM = "http://localhost"


class Handler(BaseHTTPRequestHandler):
    def _deny(self, code: int, msg: str):
        body = ('{"message": "%s"}' % msg).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        if (self.command, self.path.split("?")[0]) not in ALLOWED:
            return self._deny(404, "not found")
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer app-"):
            return self._deny(401, "app key required")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._deny(413, "body too large or empty")
        req = urllib.request.Request(UPSTREAM + self.path, data=self.rfile.read(length), method="POST",
                                     headers={"Authorization": auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                status, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read()
        except (urllib.error.URLError, TimeoutError):
            return self._deny(502, "dify unreachable")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET = do_PUT = do_DELETE = do_PATCH = _handle

    def log_message(self, fmt, *args):  # 요청 본문·키는 남기지 않고 경로와 상태만
        print(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--upstream", default=UPSTREAM)
    a = ap.parse_args()
    UPSTREAM = a.upstream.rstrip("/")
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
