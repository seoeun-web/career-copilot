#!/usr/bin/env python3
"""게이트웨이 경로 허용 자체 점검: `python3 tools/dify-gateway/test_gateway.py`."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway import allowed  # noqa: E402

T = "1c7e55fb-1ba2-4e10-81b5-30addcbddc45"
assert allowed("POST", "/v1/chat-messages") and allowed("POST", "/v1/chat-messages?x=1")
assert allowed("POST", f"/v1/chat-messages/{T}/stop")
for m, p in [("GET", f"/v1/chat-messages/{T}/stop"), ("POST", "/v1/chat-messages/abc/stop"),
             ("POST", f"/v1/chat-messages/{T.upper()}/stop"), ("POST", f"/v1/chat-messages/{T}/stop/x"),
             ("POST", f"/v1/chat-messages/../{T}/stop"), ("POST", "/console/api/setup"), ("POST", "/v1/messages"),
             ("POST", f"/v1/chat-messages/{T}/../../console/api/x/stop"), ("POST", f"/v1/workflows/tasks/{T}/stop")]:
    assert not allowed(m, p), (m, p)
print("ok gateway")
