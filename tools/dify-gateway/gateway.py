#!/usr/bin/env python3
"""Dify 대화 API만 밖으로 여는 게이트웨이 (Cloudflare 터널 → 이 서버 → 로컬 Dify).

Dify 전체(관리 콘솔·로그인·설치 화면)를 터널로 열지 않기 위해 POST /v1/chat-messages와
그 생성 중지(POST /v1/chat-messages/<task_id UUID>/stop)만 통과시킨다. 인증은 Dify가 한다 (요청의 Authorization: Bearer app-… 키). 127.0.0.1에만 열린다.
`python3 gateway.py [--port 8790] [--upstream http://localhost]`
"""
import argparse
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STOP = re.compile(r"/v1/chat-messages/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/stop")


def allowed(method: str, path: str) -> bool:
    path = path.split("?")[0]
    return method == "POST" and (path == "/v1/chat-messages" or STOP.fullmatch(path) is not None)


MAX_BODY = 128 * 1024  # 홈페이지 입력 한도 2만 자 × 한글 3바이트 + 노션 안내문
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
        if not allowed(self.command, self.path):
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
            with urllib.request.urlopen(req, timeout=120) as r:  # timeout은 읽기 한 번당 (스트리밍은 Dify가 10초마다 ping)
                if "text/event-stream" in r.headers.get("Content-Type", ""):
                    return self._stream(r)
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

    def _stream(self, r):
        """스트리밍 응답은 모으지 않고 바로 넘긴다: 터널(100초 무응답이면 끊음)에 ping이 흘러야 긴 답이 안 끊긴다.
        본문 끝은 연결 종료로 알린다 (HTTP/1.0)."""
        self.send_response(r.status)
        self.send_header("Content-Type", r.headers.get("Content-Type"))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            while chunk := r.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass  # 상대가 끊었거나 Dify가 멈춤: 여기서 끝낸다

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
