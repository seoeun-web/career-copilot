#!/usr/bin/env python3
"""노트 확장 (no network): markdown → blocks, 100개 나눠 보내기·중간 실패, 읽기·수정 소속 검증.
`python3 tests/test_note_blocks.py`"""

import os
import sys
import tempfile

os.environ["SCHEDULE_CACHE_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="nr-notes-"), "c.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notes_ext as N  # noqa: E402
import server as S  # noqa: E402

MD = """# 제목
#### 너무 깊은 제목
> 인용 첫 줄
> 둘째 줄
> [!warning] 마감 주의
> 접수는 **금요일**까지
> [!foo] 이상한 콜아웃
***
- [ ] 할 일
- [x] 끝낸 일
- 상위
  - 하위 *기울임* ~~취소~~ `코드` $a^2$
1. 번호
<details><summary>펼치기</summary>
- 안쪽 항목
</details>
```py
print(1)
```
```klingon
x
```
| a | b |
|---|---|
| 1 | 2 |
$$
E=mc^2
$$
$$x+y$$
가격은 $5 and $10
https://www.youtube.com/watch?v=abc
https://www.google.com/maps/place/Sogang
https://www.q-net.or.kr
[목차]
![그림](https://x.kr/a.png)
<b>굵게</b>
:::database 학습 계획
| 할 일 | 상태 | 날짜 | 메모 |
|---|---|---|---|
| 기출 1회 | 진행 중 | 2026-11-20 | 어려움 |
| 기출 2회 | 예정 | 내일 | |
:::
"""
items, warns = N.convert(MD)
types = [i["type"] if "type" in i else "DB" for i in items]
assert types == ["heading_1", "paragraph", "quote", "callout", "callout", "divider", "to_do", "to_do",
                 "bulleted_list_item", "numbered_list_item", "toggle", "code", "code", "table", "equation", "equation",
                 "paragraph", "video", "embed", "bookmark", "table_of_contents", "paragraph", "paragraph", "DB"], types
assert N.plain(items[2]["quote"]["rich_text"]) == "인용 첫 줄\n둘째 줄"
assert items[3]["callout"]["icon"]["emoji"] == "⚠️" and N.plain(items[3]["callout"]["rich_text"]) == "마감 주의\n접수는 금요일까지"
assert items[6]["to_do"]["checked"] is False and items[7]["to_do"]["checked"] is True
kid = items[8]["bulleted_list_item"]["children"][0]["bulleted_list_item"]["rich_text"]
ann = {r.get("text", {}).get("content") or r.get("equation", {}).get("expression"): r["annotations"] for r in kid}
assert ann["기울임"]["italic"] and ann["취소"]["strikethrough"] and ann["코드"]["code"] and "a^2" in ann, ann
assert items[10]["toggle"]["children"][0]["type"] == "bulleted_list_item" and N.plain(items[10]["toggle"]["rich_text"]) == "펼치기"
assert items[11]["code"]["language"] == "python" and items[12]["code"]["language"] == "plain text"
assert items[14]["equation"]["expression"] == "E=mc^2" and items[15]["equation"]["expression"] == "x+y"
assert all(r["type"] == "text" for r in items[16]["paragraph"]["rich_text"]), "달러 금액은 수식이 아님"
db = items[23]["_database"]
assert [(c["name"], c["type"]) for c in db["columns"]] == [("할 일", "title"), ("상태", "select"), ("날짜", "date"), ("메모", "rich_text")]
assert db["columns"][1]["options"] == ["진행 중", "예정"] and db["rows"][1] == {"할 일": "기출 2회", "상태": "예정"}
assert [v["type"] for v in db["views"]] == ["calendar", "board"]
for needle in ("'####'", "[!foo]", "klingon", "이미지", "HTML", "'내일'"):
    assert any(needle in w for w in warns), (needle, warns)

# 기존 호환: markdown_to_blocks는 블록만, 굵게+링크 그대로
assert S.markdown_to_blocks("| a |\n|---|\n:::database x\n| t |\n|---|\n| 1 |\n:::")[0]["type"] == "table"


class Fake:
    """노션 흉내: 블록 붙이기 / DB 생성 / 보기 / 소속(parent) 체인."""

    def __init__(self, fail_on_call=None, views_ok=True):
        self.calls, self.n, self.fail_on_call, self.views_ok = [], 0, fail_on_call, views_ok
        self.blocks = {}

    def __call__(self, token, method, path, payload=None, version=S.NOTION_VERSION):
        self.calls.append((method, path, payload, version))
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("Notion API 오류 (status=400)")
        if method == "PATCH" and path.endswith("/children"):
            out = []
            for _ in payload["children"]:
                self.n += 1
                out.append({"id": f"b{self.n}"})
            return {"results": out}
        if path == "/databases":
            return {"id": "db1"}
        if path == "/views" and not self.views_ok:
            raise RuntimeError("no views")
        if path.startswith("/databases/") and version != S.NOTION_VERSION:
            return {"data_sources": [{"id": "ds1"}]}
        if path.startswith("/data_sources/"):
            return {"properties": {"날짜": {"id": "d"}, "상태": {"id": "s"}}}
        if method == "GET" and path.startswith("/blocks/"):
            return self.blocks[path.split("/")[2]]
        return {"id": "x"}


# 250개 문단 → 100/100/50 세 번
f = Fake()
w = N.write(f, "t", "page", N.convert("\n".join(f"줄{i}" for i in range(250)))[0])
assert [len(c[2]["children"]) for c in f.calls] == [100, 100, 50] and w["saved_blocks"] == 250 and "error" not in w

# 두 번째 묶음에서 실패 → 100개까지 저장됐다고 알림
f = Fake(fail_on_call=2)
w = N.write(f, "t", "page", N.convert("\n".join(f"줄{i}" for i in range(250)))[0])
assert w["saved_blocks"] == 100 and "100번째 블록까지 저장하고 101번째 블록에서 실패" in w["error"], w

# 토글 안 150개 → 토글은 자식 없이 만들고, 자식은 토글 id에 100+50으로
f = Fake()
md = "<details><summary>많음</summary>\n" + "\n".join(f"- {i}" for i in range(150)) + "\n</details>"
N.write(f, "t", "page", N.convert(md)[0])
assert "children" not in f.calls[0][2]["children"][0]["toggle"]
assert [(c[1], len(c[2]["children"])) for c in f.calls[1:]] == [("/blocks/b1/children", 100), ("/blocks/b1/children", 50)]

# DB 앞 블록이 먼저 붙고, 보기 실패는 manual_steps
f = Fake(views_ok=False)
w = N.write(f, "t", "page", N.convert("앞 문단\n:::database 계획\n| 일 | 상태 | 날짜 |\n|---|---|---|\n| a | 예정 | 2026-11-20 |\n:::\n뒤 문단")[0])
order = [c[1] for c in f.calls if c[0] in ("PATCH", "POST")]
assert order[:2] == ["/blocks/page/children", "/databases"] and order[-1] == "/blocks/page/children", order
assert any(c[3] == N.VIEWS_VERSION for c in f.calls if c[1] == "/views")
assert w["manual_steps"] == ["'계획' 데이터베이스에 달력 보기 추가 ('날짜' 기준)", "'계획' 데이터베이스에 보드 보기 추가 ('상태'로 묶기)"], w
assert w["databases"] == [{"title": "계획", "database_id": "db1", "rows": 1}] and w["saved_blocks"] == 3

# 소속 검증: 토글 안 블록은 OK, 다른 페이지 블록·삭제된 블록·이상한 id는 거부
P, OTHER = "11111111111111111111111111111111", "22222222222222222222222222222222"
f = Fake()
f.blocks = {
    "a" * 32: {"id": "a" * 32, "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "안쪽"}]}, "parent": {"type": "block_id", "block_id": "b" * 32}},
    "b" * 32: {"id": "b" * 32, "type": "toggle", "toggle": {}, "parent": {"type": "page_id", "page_id": P}},
    "c" * 32: {"id": "c" * 32, "type": "paragraph", "paragraph": {}, "parent": {"type": "page_id", "page_id": OTHER}},
    "d" * 32: {"id": "d" * 32, "type": "paragraph", "paragraph": {}, "parent": {"type": "page_id", "page_id": P}, "archived": True},
}
assert N.owned_block(f, "t", P, "a" * 32)["id"] == "a" * 32
for bad in ("c" * 32, "d" * 32, "../users"):
    try:
        N.owned_block(f, "t", P, bad)
        raise AssertionError(bad)
    except N.EditError:
        pass
r = N.update_block(f, "t", P, "a" * 32, "새 **내용**")
assert r["before"] == {"type": "paragraph", "text": "안쪽"}
try:
    N.delete_blocks(f, "t", P, ["a" * 32, "c" * 32])  # 하나라도 남의 블록이면 아무것도 지우지 않는다
    raise AssertionError
except N.EditError:
    assert not [c for c in f.calls if c[0] == "DELETE"]
try:
    N.delete_blocks(f, "t", P, [f"{i:032x}" for i in range(21)])
    raise AssertionError
except N.EditError as e:
    assert "최대 20개" in e.message

# select는 기존 선택지만, 없으면 allowed_options
db = {"id": "db", "properties": {"상태": {"type": "select", "select": {"options": [{"name": "예정"}, {"name": "완료"}]}},
                                 "완료": {"type": "checkbox", "checkbox": {}}, "날짜": {"type": "date", "date": {}}}}
assert N._row_props(db, {"상태": " 완 료 ", "완료": "true", "날짜": "2026-11-20~2026-11-21"}) == {
    "상태": {"select": {"name": "완료"}}, "완료": {"checkbox": True}, "날짜": {"date": {"start": "2026-11-20", "end": "2026-11-21"}}}
try:
    N._row_props(db, {"상태": "보류"})
    raise AssertionError
except N.EditError as e:
    assert e.extra == {"allowed_options": {"상태": ["예정", "완료"]}}, e.extra

# 노트 action: 모르는 action은 거부, action="create"는 그냥 저장으로
S.get_notion_token = lambda: "t"
S.get_notes_root_page_id = lambda: P
assert "노트 action 값이 올바르지 않습니다" in S.save_record({"type": "노트", "action": "explode", "page_url": "https://x"})["message"]
assert S.save_record({"type": "노트", "action": "create", "content": ""})["message"] == "저장 실패: content 값이 올바르지 않습니다"
assert {t["id"] for t in S.list_record({"type": "템플릿"})["rows"]} == {"cert-prep", "project-retro", "exam-schedule", "weekly-plan"}
print("ok")
