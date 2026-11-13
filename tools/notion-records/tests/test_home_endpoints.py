#!/usr/bin/env python3
"""GET /home payload and the 3-a-day POST /home/refresh limit: `python3 tests/test_home_endpoints.py`."""

import json
import os
import subprocess
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="nr-home-")
os.environ["HOME_DATA_DIR"] = tmp
os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tmp, "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dashboard as S  # noqa: E402  (the /home endpoints live here)

status, body = S.home_payload()
assert status == 404 and body["refresh_left"] == 3 and body["interests"]["effective"] == []

runs = []


def fake_run(cmd, **kw):  # stands in for `home.py build`
    runs.append(cmd)
    S.home_mod.write_600(S.home_mod.HOME_PATH, {"generated_at": "2026-11-05T07:50:00+09:00"})
    return subprocess.CompletedProcess(cmd, 0, "", "")


S.subprocess.run = fake_run
for left in (2, 1, 0):
    status, body = S.home_refresh()
    assert status == 200 and body["home"]["generated_at"] and body["refresh_left"] == left, (status, body)
status, body = S.home_refresh()
assert status == 429 and len(runs) == 3, (status, body)
assert oct(os.stat(os.path.join(tmp, "home_refresh.json")).st_mode & 0o777) == "0o600"

status, body = S.home_set_interest({"action": "pin", "name": "데이터분석"})
assert status == 200 and body["interests"]["effective"] == ["데이터분석"]
assert S.home_set_interest({"action": "pin", "name": ""})[0] == 400
with open(os.path.join(tmp, "interests.json"), encoding="utf-8") as f:
    assert json.load(f)["pinned"] == ["데이터분석"]
print("ok")
