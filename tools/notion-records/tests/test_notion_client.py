"""Offline checks for tools/notion_client.py and the records.py split: `python3 tests/test_notion_client.py`."""
import io
import os
import sys
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import records  # noqa: E402  (puts tools/ on sys.path)
import notion_client as nc  # noqa: E402

# records.py must not pull in the HTTP server or home.py (that was the import cycle)
assert "server" not in sys.modules and "home" not in sys.modules and "home_dashboard" not in sys.modules

# token: explicit argument wins, else NOTION_TOKEN, else ConfigError
os.environ["NOTION_TOKEN"] = "env-token"
assert nc.get_notion_token() == "env-token" and nc.get_notion_token("arg-token") == "arg-token"
del os.environ["NOTION_TOKEN"]
try:
    nc.get_notion_token()
    raise AssertionError("expected ConfigError")
except nc.ConfigError:
    pass

sent = []


def fake_urlopen(code):
    def urlopen(req, timeout):
        sent.append((req.get_header("Authorization"), req.get_header("Notion-version"), req.full_url))
        if code:
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b"{}"))
        return io.BytesIO(b'{"ok": 1}')
    return urlopen


nc.urllib.request.urlopen = fake_urlopen(None)
assert nc.notion_request("t1", "GET", "/users/me") == {"ok": 1}
assert sent[-1] == ("Bearer t1", "2022-06-28", "https://api.notion.com/v1/users/me")
os.environ["NOTION_TOKEN"] = "env-token"
nc.notion_request(None, "GET", "/x", version="2025-09-03")
assert sent[-1][:2] == ("Bearer env-token", "2025-09-03")

# notion_request maps errors (notion-records); raw_request lets HTTPError through (schedule-watch)
for code, exc in ((404, PermissionError), (401, PermissionError), (500, RuntimeError)):
    nc.urllib.request.urlopen = fake_urlopen(code)
    try:
        nc.notion_request("t", "GET", "/x")
        raise AssertionError(f"expected {exc.__name__} for {code}")
    except exc:
        pass
    try:
        nc.raw_request("t", "GET", "/x")
        raise AssertionError("expected HTTPError")
    except urllib.error.HTTPError as e:
        assert e.code == code

# paginate follows cursors with whichever request function it is given
pages = {None: {"results": [1, 2], "has_more": True, "next_cursor": "c2"}, "c2": {"results": [3], "has_more": False}}
calls = []


def fake_request(token, method, path, body=None):
    calls.append((method, path, body))
    return pages[(body or {}).get("start_cursor")]


assert nc.paginate("t", "POST", "/search", {"q": 1}, request=fake_request) == [1, 2, 3]
assert calls[1][2] == {"q": 1, "page_size": 100, "start_cursor": "c2"}

# records exposes what home.py's gather_notion reads from it
for name in ("get_notion_token", "get_records_db_id", "list_schedule", "list_notes", "extract_page_id_from_url", "paginate"):
    assert callable(getattr(records, name)), name
print("ok")
