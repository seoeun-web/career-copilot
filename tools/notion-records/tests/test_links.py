#!/usr/bin/env python3
"""[이름](URL) -> Notion rich_text links, and back: `python3 tests/test_links.py`."""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="nr-links-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402

rt = S.rich_text_with_links("접수 [공식 안내](https://exam.toeic.co.kr/a?b=1) 참고, [나쁜](javascript:alert(1))")
assert [r["text"]["content"] for r in rt] == ["접수 ", "공식 안내", " 참고, [나쁜](javascript:alert(1))"], rt
assert rt[1]["text"]["link"] == {"url": "https://exam.toeic.co.kr/a?b=1"} and "link" not in rt[0]["text"]
assert "link" not in rt[2]["text"]  # only http/https become links

# Notes: bold and links together; a label with one level of [...].
blocks = S.markdown_to_blocks("- **중요** [[토익] 후기](https://blog.example.com/1)")
runs = blocks[0]["bulleted_list_item"]["rich_text"]
assert runs[0]["annotations"]["bold"] and runs[0]["text"]["content"] == "중요"
assert runs[-1]["text"] == {"content": "[토익] 후기", "link": {"url": "https://blog.example.com/1"}}

# Round trip through what Notion returns (plain_text + href).
back = [{"plain_text": r["text"]["content"], "href": (r["text"].get("link") or {}).get("url")} for r in rt]
assert S.rich_text_to_md(back) == "접수 [공식 안내](https://exam.toeic.co.kr/a?b=1) 참고, [나쁜](javascript:alert(1))"
assert S.rich_text_to_md([{"plain_text": "https://x.kr", "href": "https://x.kr"}]) == "https://x.kr"

# 출처링크 is a url property: keep the URL.
assert S.source_url("[TOEIC 접수](https://exam.toeic.co.kr/r)") == "https://exam.toeic.co.kr/r"
assert S.source_url("https://exam.toeic.co.kr/r") == "https://exam.toeic.co.kr/r"
props = S.build_schedule_properties("t", "2026-11-18", None, "기타", "메모 [링크](https://a.kr)", "https://a.kr")
assert props["메모"]["rich_text"][1]["text"]["link"]["url"] == "https://a.kr"
print("ok")
