"""노트 확장: content 마크다운 → 노션 블록 변환, 나눠 보내기, 노트 읽기·부분 수정.

server.py에 의존하지 않는다 (순환 import 방지). 노션 호출은 server.notion_request와 같은
모양의 request(token, method, path, payload=None, version=...) 함수를 인자로 받는다.
블록 생성·수정은 2022-06-28, 데이터베이스 보기만 2026-03-11 (2022-06-28엔 보기 API가 없음).
"""

from __future__ import annotations

import re

VIEWS_VERSION = "2026-03-11"
MAX_CHILDREN = 100  # 노션: 한 요청의 children 최대 개수
TEXT_LIMIT = 2000  # 노션: rich_text 조각 하나의 최대 글자 수
MAX_DELETE = 20
PREVIEW = 60
MAX_DB_ROWS_IN_READ = 50

DEFAULT_ANNOTATIONS = {"bold": False, "italic": False, "strikethrough": False, "underline": False,
                       "code": False, "color": "default"}
CODE_LANGS = {
    "abap", "arduino", "bash", "basic", "c", "clojure", "coffeescript", "c++", "c#", "css", "dart", "diff",
    "docker", "elixir", "elm", "erlang", "flow", "fortran", "f#", "gherkin", "glsl", "go", "graphql", "groovy",
    "haskell", "html", "java", "javascript", "json", "julia", "kotlin", "latex", "less", "lisp", "livescript",
    "lua", "makefile", "markdown", "markup", "matlab", "mermaid", "nix", "objective-c", "ocaml", "pascal", "perl",
    "php", "plain text", "powershell", "prolog", "protobuf", "python", "r", "reason", "ruby", "rust", "sass",
    "scala", "scheme", "scss", "shell", "sql", "swift", "typescript", "vb.net", "verilog", "vhdl",
    "visual basic", "webassembly", "xml", "yaml"}
CODE_ALIASES = {"": "plain text", "text": "plain text", "txt": "plain text", "py": "python", "js": "javascript",
                "ts": "typescript", "sh": "shell", "zsh": "shell", "yml": "yaml", "cpp": "c++", "cs": "c#",
                "md": "markdown", "kt": "kotlin", "rb": "ruby", "golang": "go", "dockerfile": "docker",
                "tex": "latex", "jsx": "javascript", "tsx": "typescript"}
CALLOUTS = {"note": ("💡", "gray_background"), "info": ("ℹ️", "blue_background"), "tip": ("✅", "green_background"),
            "important": ("❗", "purple_background"), "warning": ("⚠️", "yellow_background"),
            "caution": ("🚨", "red_background")}
TEXT_TYPES = ("paragraph", "heading_1", "heading_2", "heading_3", "bulleted_list_item", "numbered_list_item",
              "to_do", "quote", "callout", "toggle")

_INLINE = re.compile(
    r"(?P<link>\[(?P<label>(?:[^\[\]]|\[[^\[\]]*\])+)\]\((?P<url>https?://[^\s)]+)\))"
    r"|(?P<code>`(?P<code_t>[^`]+)`)"
    r"|(?P<eq>(?<![\\$\w])\$(?P<eq_t>[^$\s](?:[^$]*[^$\s])?)\$(?![\w$]))"
    r"|(?P<bold>\*\*(?P<bold_t>.+?)\*\*)"
    r"|(?P<strike>~~(?P<strike_t>.+?)~~)"
    r"|(?P<italic>(?<![*\w])\*(?P<italic_t>[^*\s](?:[^*]*[^*\s])?)\*(?![*\w]))")
_HEADING = re.compile(r"^(#{1,3})\s+(.*)$")
_DEEP_HEADING = re.compile(r"^#{4,}\s")
_TODO = re.compile(r"^[-*+]\s+\[([ xX])\]\s+(.*)$")
_BULLET = re.compile(r"^[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\d+[.)]\s+(.*)$")
_DIVIDER = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")
_FENCE = re.compile(r"^```\s*([\w+#.\- ]*?)\s*$")
_TABLE_ROW = re.compile(r"^\|(.+)\|$")
_TABLE_SEP = re.compile(r"^\|?[\s:|-]+\|?$")
_CALLOUT = re.compile(r"^\[!(\w+)\]\s*(.*)$")
_URL_LINE = re.compile(r"^<?(https?://\S+?)>?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.S)
_YOUTUBE = re.compile(r"^https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch|shorts/|embed/)|youtu\.be/)")
_MAPS = re.compile(r"^https?://(?:(?:www\.|maps\.)?google\.[a-z.]+/maps|maps\.google\.[a-z.]+|maps\.app\.goo\.gl/|goo\.gl/maps)")


# ---------------------------------------------------------------- inline

def _runs(text: str, ann: dict, url: str | None = None) -> list[dict]:
    return [{"type": "text", "text": {"content": text[i:i + TEXT_LIMIT], **({"link": {"url": url}} if url else {})},
             "annotations": {**DEFAULT_ANNOTATIONS, **ann}} for i in range(0, len(text), TEXT_LIMIT)]


def inline(text: str, ann: dict | None = None) -> list[dict]:
    """**굵게** *기울임* ~~취소선~~ `코드` $수식$ [이름](http URL) → rich_text."""
    ann = ann or {}
    out, pos = [], 0
    for m in _INLINE.finditer(text):
        out += _runs(text[pos:m.start()], ann)
        if m["link"]:
            out += _runs(m["label"], ann, m["url"])
        elif m["code"]:
            out += _runs(m["code_t"], {**ann, "code": True})
        elif m["eq"]:
            out.append({"type": "equation", "equation": {"expression": m["eq_t"]},
                        "annotations": {**DEFAULT_ANNOTATIONS, **ann}})
        else:
            key = next(k for k in ("bold", "strike", "italic") if m[k])
            out += inline(m[f"{key}_t"], {**ann, {"strike": "strikethrough"}.get(key, key): True})
        pos = m.end()
    out += _runs(text[pos:], ann)
    return out or _runs_empty(ann)


def _runs_empty(ann: dict) -> list[dict]:
    return [{"type": "text", "text": {"content": ""}, "annotations": {**DEFAULT_ANNOTATIONS, **ann}}]


def plain(rich: list[dict] | None) -> str:
    return "".join(r.get("plain_text") or (r.get("text") or {}).get("content", "")
                   or (r.get("equation") or {}).get("expression", "") for r in rich or [])


def _text_block(kind: str, text: str, **extra) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": inline(text), **extra}}


# ---------------------------------------------------------------- markdown → blocks

def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _table(rows: list[list[str]]) -> dict:
    width = max(len(r) for r in rows)
    return {"object": "block", "type": "table", "table": {
        "table_width": width, "has_column_header": True, "has_row_header": False,
        "children": [{"object": "block", "type": "table_row", "table_row": {
            "cells": [inline(c) for c in r + [""] * (width - len(r))]}} for r in rows]}}


def _url_block(url: str) -> dict:
    if _YOUTUBE.match(url):
        return {"object": "block", "type": "video", "video": {"type": "external", "external": {"url": url}}}
    if _MAPS.match(url):
        return {"object": "block", "type": "embed", "embed": {"url": url}}
    return {"object": "block", "type": "bookmark", "bookmark": {"url": url}}


def _is_date(v: str) -> bool:
    parts = [p.strip() for p in v.split("~")]
    return 1 <= len(parts) <= 2 and all(_DATE.match(p) for p in parts)


def _database_spec(title: str, rows: list[list[str]], warn) -> dict:
    """:::database 표 → 인라인 DB 정의. 첫 열 = 제목, "상태" 열 = select, 날짜 열 = date, 나머지 = 텍스트."""
    header, body = rows[0], rows[1:]
    names, seen = [], set()
    for i, h in enumerate(header):
        n = h or f"열{i + 1}"
        while n in seen:
            n += "_"
        if n != h:
            warn(f"데이터베이스 '{title}': 열 이름 '{h}'을 '{n}'(으)로 바꿨습니다 (비어 있거나 중복)")
        seen.add(n)
        names.append(n)
    cols = []
    for i, n in enumerate(names):
        vals = [r[i].strip() for r in body if i < len(r) and r[i].strip()]
        if i == 0:
            kind = "title"
        elif n == "상태":
            kind = "select"
        elif "날짜" in n or (vals and all(_is_date(v) for v in vals)):
            kind = "date"
        else:
            kind = "rich_text"
        cols.append({"name": n, "type": kind, "options": list(dict.fromkeys(vals)) if kind == "select" else None})
    out_rows = []
    for r in body:
        row = {}
        for i, c in enumerate(cols):
            v = r[i].strip() if i < len(r) else ""
            if not v:
                continue
            if c["type"] == "date" and not _is_date(v):
                warn(f"데이터베이스 '{title}': '{c['name']}' 값 '{v}'은 날짜(YYYY-MM-DD)가 아니라 비워 뒀습니다")
                continue
            row[c["name"]] = v
        if row:
            out_rows.append(row)
    views = []
    date_col = next((c["name"] for c in cols if c["type"] == "date"), None)
    if date_col:
        views.append({"name": "달력", "type": "calendar", "date_property": date_col})
    if any(c["name"] == "상태" for c in cols):
        views.append({"name": "보드", "type": "board", "group_by": "상태"})
    return {"title": title or "데이터베이스", "columns": cols, "rows": out_rows, "views": views}


def convert(md: str) -> tuple[list[dict], list[str]]:
    """content 마크다운 → (항목 목록, warnings). 항목은 노션 블록 dict 또는 {"_database": spec}(최상위만)."""
    warnings: list[str] = []
    items = _parse(md.replace("\r\n", "\n").expandtabs(4).split("\n"), 0, True, warnings)
    return items, warnings


def _parse(lines: list[str], offset: int, top: bool, warnings: list[str]) -> list[dict]:
    out: list[dict] = []
    i, n = 0, len(lines)

    def warn(msg: str, at: int | None = None):
        warnings.append(f"{offset + (i if at is None else at) + 1}번째 줄: {msg}")

    while i < n:
        line = lines[i]
        s = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if not s:
            i += 1
            continue

        m = _FENCE.match(s)
        if m:
            raw = m.group(1).strip().lower()
            lang = CODE_ALIASES.get(raw, raw)
            if lang not in CODE_LANGS:
                warn(f"코드 언어 '{raw}'은 노션에 없어 'plain text'로 넣었습니다")
                lang = "plain text"
            j = i + 1
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            if j >= n:
                warn("코드 블록이 ``` 로 닫히지 않아 끝까지를 코드로 넣었습니다")
            code = "\n".join(lines[i + 1:j])
            out.append({"object": "block", "type": "code", "code": {
                "rich_text": [{"type": "text", "text": {"content": code[k:k + TEXT_LIMIT]}}
                              for k in range(0, len(code), TEXT_LIMIT)] or [{"type": "text", "text": {"content": ""}}],
                "language": lang}})
            i = j + 1
            continue

        if s.startswith("$$"):
            if len(s) > 4 and s.endswith("$$"):
                expr, j = s[2:-2].strip(), i
            else:
                j = i + 1
                while j < n and lines[j].strip() != "$$":
                    j += 1
                expr = "\n".join([s[2:]] + lines[i + 1:j]).strip()
                if j >= n:
                    warn("수식이 $$ 로 닫히지 않아 끝까지를 수식으로 넣었습니다")
            out.append({"object": "block", "type": "equation", "equation": {"expression": expr}})
            i = j + 1
            continue

        if s.startswith(":::database"):
            title = s[len(":::database"):].strip()
            j = i + 1
            while j < n and lines[j].strip() != ":::":
                j += 1
            body = [x.strip() for x in lines[i + 1:j] if x.strip()]
            if j >= n:
                warn(":::database 가 ::: 로 닫히지 않아 끝까지를 데이터베이스 내용으로 읽었습니다")
            rows = [_cells(x) for k, x in enumerate(body) if _TABLE_ROW.match(x) and not (k == 1 and _TABLE_SEP.match(x))]
            if len(body) < 2 or not _TABLE_SEP.match(body[1]) or not rows:
                warn(f"데이터베이스 '{title}' 안에 마크다운 표(머리글 + |---| 줄)가 없어 문단으로 넣었습니다")
                out += [_text_block("paragraph", x) for x in body]
            elif not top:
                warn(f"데이터베이스 '{title}'은 토글·목록 안에 만들 수 없어 표로 넣었습니다")
                out.append(_table(rows))
            else:
                out.append({"_database": _database_spec(title, rows, lambda msg: warn(msg))})
            i = j + 1
            continue

        if s.lower().startswith("<details"):
            depth, j, chunk = 0, i, []
            while j < n:
                t = lines[j]
                depth += t.lower().count("<details") - t.lower().count("</details>")
                chunk.append(t)
                if depth <= 0:
                    break
                j += 1
            text = "\n".join(chunk)
            if depth > 0:
                warn("<details>가 </details>로 닫히지 않아 끝까지를 토글 안에 넣었습니다")
            sm = _SUMMARY.search(text)
            title = sm.group(1).strip() if sm else "토글"
            inner = text[sm.end():] if sm else re.sub(r"^\s*<details[^>]*>", "", text, flags=re.I)
            inner = re.sub(r"</details>\s*$", "", inner.rstrip(), flags=re.I)
            out.append({"object": "block", "type": "toggle", "toggle": {
                "rich_text": inline(title), "children": _parse(inner.split("\n"), offset + i, False, warnings)}})
            i = j + 1
            continue

        if s in ("[목차]", "[TOC]", "[toc]"):
            out.append({"object": "block", "type": "table_of_contents", "table_of_contents": {}})
            i += 1
            continue

        if _DIVIDER.match(s):
            out.append({"object": "block", "type": "divider", "divider": {}})
            i += 1
            continue

        m = _HEADING.match(s)
        if m:
            out.append(_text_block(f"heading_{len(m.group(1))}", m.group(2)))
            i += 1
            continue
        if _DEEP_HEADING.match(s):
            warn("'####' 이하 제목은 노션에 없어 문단으로 넣었습니다")
            out.append(_text_block("paragraph", s))
            i += 1
            continue

        if s.startswith(">"):
            quoted = []
            while i < n and lines[i].strip().startswith(">"):
                quoted.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            groups: list[list[str]] = []
            for q in quoted:  # "> [!type]" 줄에서 새 콜아웃이 시작된다
                if not groups or _CALLOUT.match(q):
                    groups.append([])
                groups[-1].append(q)
            for g in groups:
                cm = _CALLOUT.match(g[0])
                if cm:
                    kind = cm.group(1).lower()
                    if kind not in CALLOUTS:
                        warnings.append(f"{offset + i}번째 줄 근처: 콜아웃 종류 '[!{cm.group(1)}]'는 없어 note로 넣었습니다")
                        kind = "note"
                    emoji, color = CALLOUTS[kind]
                    text = "\n".join([cm.group(2)] + g[1:]).strip()
                    out.append(_text_block("callout", text, icon={"type": "emoji", "emoji": emoji}, color=color))
                else:
                    out.append(_text_block("quote", "\n".join(g)))
            continue

        m = _TODO.match(s) or _BULLET.match(s) or _NUMBERED.match(s)
        if m:
            if _TODO.match(s):
                block = _text_block("to_do", m.group(2), checked=m.group(1).lower() == "x")
            elif _BULLET.match(s):
                block = _text_block("bulleted_list_item", m.group(1))
            else:
                block = _text_block("numbered_list_item", m.group(1))
            j, kids = i + 1, []
            while j < n:  # 더 들여 쓴 줄 = 이 항목의 하위 내용
                t = lines[j]
                if t.strip() and len(t) - len(t.lstrip(" ")) <= indent:
                    break
                if not t.strip() and not any(x.strip() and len(x) - len(x.lstrip(" ")) > indent for x in lines[j + 1:j + 2]):
                    break
                kids.append(t)
                j += 1
            if kids:
                cut = min(len(t) - len(t.lstrip(" ")) for t in kids if t.strip())
                children = _parse([t[cut:] for t in kids], offset + i + 1, False, warnings)
                if children:
                    block[block["type"]]["children"] = children
            out.append(block)
            i = j
            continue

        if _TABLE_ROW.match(s) and i + 1 < n and _TABLE_SEP.match(lines[i + 1].strip()):
            rows = [_cells(s)]
            i += 2
            while i < n and _TABLE_ROW.match(lines[i].strip()):
                rows.append(_cells(lines[i].strip()))
                i += 1
            out.append(_table(rows))
            continue

        m = _URL_LINE.match(s)
        if m:
            out.append(_url_block(m.group(1)))
            i += 1
            continue

        if s.startswith("!["):
            warn("이미지(![...](...))는 지원하지 않아 문단으로 넣었습니다")
        elif re.match(r"^</?[a-zA-Z][^>]*>", s):
            warn(f"HTML 태그 '{s[:20]}'는 지원하지 않아 문단으로 넣었습니다")
        out.append(_text_block("paragraph", s))
        i += 1
    return out


def blocks_only(items: list[dict]) -> list[dict]:
    """호환용: 데이터베이스 항목 없이 블록만 (server.markdown_to_blocks)."""
    return [b for b in items if "_database" not in b]


# ---------------------------------------------------------------- write (100개 단위)

def _split_children(block: dict) -> tuple[dict, list[dict]]:
    """(지금 보낼 블록, 블록이 생긴 뒤 따로 붙일 자식들). 노션은 한 요청에 2단계 중첩·100개까지라,
    자식이 100개를 넘거나 자식에게 또 자식이 있으면 자식은 나중에 붙인다. 표 행은 표와 같이 보내야 한다."""
    t = block["type"]
    kids = block[t].get("children")
    if not kids:
        return block, []
    if t == "table":
        return {**block, t: {**block[t], "children": kids[:MAX_CHILDREN]}}, kids[MAX_CHILDREN:]
    if len(kids) <= MAX_CHILDREN and not any(k[k["type"]].get("children") for k in kids):
        return block, []
    return {**block, t: {k: v for k, v in block[t].items() if k != "children"}}, kids


def append_blocks(request, token: str, parent_id: str, blocks: list[dict]) -> int:
    """블록을 100개씩 나눠 붙인다. 붙인 최상위 블록 수를 돌려준다 (실패하면 예외에 saved 속성)."""
    done = 0
    for start in range(0, len(blocks), MAX_CHILDREN):
        chunk = [_split_children(b) for b in blocks[start:start + MAX_CHILDREN]]
        try:
            res = request(token, "PATCH", f"/blocks/{parent_id}/children", {"children": [b for b, _ in chunk]})
        except Exception as e:
            e.saved = done  # type: ignore[attr-defined]
            raise
        done += len(chunk)
        for made, (_, later) in zip(res.get("results", []), chunk):
            if later:
                try:
                    append_blocks(request, token, made["id"], later)
                except Exception as e:
                    e.saved = done  # type: ignore[attr-defined]
                    e.nested = True  # type: ignore[attr-defined]
                    raise
    return done


def _db_props(spec: dict) -> dict:
    out = {}
    for c in spec["columns"]:
        if c["type"] == "select":
            out[c["name"]] = {"select": {"options": [{"name": o[:100]} for o in c["options"]]}}
        else:
            out[c["name"]] = {c["type"]: {}}
    return out


def _db_value(kind: str, v: str) -> dict:
    if kind == "title":
        return {"title": inline(v)}
    if kind == "select":
        return {"select": {"name": v[:100]}}
    if kind == "date":
        a, _, b = (p.strip() for p in v.partition("~"))
        return {"date": {"start": a, **({"end": b} if b else {})}}
    return {"rich_text": inline(v)}


def create_database(request, token: str, page_id: str, spec: dict) -> dict:
    """인라인 데이터베이스 + 행 + 보기. 보기가 안 되면 manual_steps로 돌려준다."""
    db = request(token, "POST", "/databases", {
        "parent": {"type": "page_id", "page_id": page_id}, "is_inline": True,
        "title": [{"type": "text", "text": {"content": spec["title"][:TEXT_LIMIT]}}], "properties": _db_props(spec)})
    kinds = {c["name"]: c["type"] for c in spec["columns"]}
    for row in spec["rows"]:
        request(token, "POST", "/pages", {"parent": {"database_id": db["id"]},
                                          "properties": {k: _db_value(kinds[k], v) for k, v in row.items()}})
    manual = []
    if spec["views"]:
        try:
            ds_id = request(token, "GET", f"/databases/{db['id']}", version=VIEWS_VERSION)["data_sources"][0]["id"]
            ids = {n: p["id"] for n, p in request(token, "GET", f"/data_sources/{ds_id}", version=VIEWS_VERSION)["properties"].items()}
        except Exception:
            ds_id, ids = None, {}
        for v in spec["views"]:
            body = {"database_id": db["id"], "data_source_id": ds_id, "name": v["name"], "type": v["type"]}
            if v["type"] == "calendar":
                body["configuration"] = {"type": "calendar", "date_property_id": ids.get(v["date_property"])}
            else:
                body["configuration"] = {"type": "board", "group_by": {
                    "type": "select", "property_id": ids.get(v["group_by"]), "sort": {"type": "manual"}}}
            try:
                if not ds_id:
                    raise RuntimeError("data source 없음")
                request(token, "POST", "/views", body, version=VIEWS_VERSION)
            except Exception:
                label = "달력" if v["type"] == "calendar" else "보드"
                how = f"'{v['date_property']}' 기준" if v["type"] == "calendar" else f"'{v['group_by']}'로 묶기"
                manual.append(f"'{spec['title']}' 데이터베이스에 {label} 보기 추가 ({how})")
    return {"title": spec["title"], "database_id": db["id"], "rows": len(spec["rows"]), "manual_steps": manual}


def write(request, token: str, page_id: str, items: list[dict]) -> dict:
    """항목을 순서대로 저장. 인라인 DB는 만들 때 페이지 끝에 붙으므로 앞 블록을 먼저 보낸다.
    결과: saved_blocks / total_blocks, databases, manual_steps, 실패 시 error(어디까지 저장됐는지)."""
    out = {"saved_blocks": 0, "total_blocks": len(items), "databases": [], "manual_steps": []}
    pending: list[dict] = []

    def flush():
        if pending:
            try:
                out["saved_blocks"] += append_blocks(request, token, page_id, pending)
            except Exception as e:
                out["saved_blocks"] += getattr(e, "saved", 0)
                raise
            pending.clear()

    try:
        for item in items:
            if "_database" in item:
                flush()
                d = create_database(request, token, page_id, item["_database"])
                out["databases"].append({k: d[k] for k in ("title", "database_id", "rows")})
                out["manual_steps"] += d["manual_steps"]
                out["saved_blocks"] += 1
            else:
                pending.append(item)
        flush()
    except Exception as e:
        nested = getattr(e, "nested", False)
        out["error"] = (f"{out['saved_blocks']}번째 블록{'의 하위 내용' if nested else ''}까지 저장하고 "
                        f"{out['saved_blocks'] + (0 if nested else 1)}번째 블록에서 실패했습니다: {e}")
    return out


# ---------------------------------------------------------------- read

def _preview(block: dict) -> str:
    t = block["type"]
    body = block.get(t) or {}
    if t in ("child_database", "child_page"):
        text = body.get("title", "")
    elif t in ("bookmark", "embed", "link_preview"):
        text = body.get("url", "")
    elif t in ("video", "image", "file", "pdf"):
        text = (body.get("external") or body.get("file") or {}).get("url", "")
    elif t == "equation":
        text = body.get("expression", "")
    else:
        text = plain(body.get("rich_text"))
        if t == "to_do":
            text = ("[x] " if body.get("checked") else "[ ] ") + text
    return text[:PREVIEW] + ("…" if len(text) > PREVIEW else "")


def _simple(prop: dict):
    t = prop["type"]
    v = prop.get(t)
    if t in ("title", "rich_text"):
        return plain(v)
    if t in ("select", "status"):
        return v and v.get("name")
    if t == "multi_select":
        return [o["name"] for o in v or []]
    if t == "date":
        return v and (v["start"] if not v.get("end") else f"{v['start']}~{v['end']}")
    if t in ("checkbox", "number", "url", "email", "phone_number"):
        return v
    if t == "relation":
        return [r["id"] for r in v or []]
    return None


def _schema(db: dict) -> dict:
    return {n: ({"type": p["type"], "options": [o["name"] for o in p[p["type"]].get("options", [])]}
                if p["type"] in ("select", "multi_select", "status") else {"type": p["type"]})
            for n, p in db.get("properties", {}).items()}


def read_page(request, paginate, token: str, page_id: str) -> list[dict]:
    """최상위 블록 {index, block_id, type, preview}; 토글·단 안은 children, 인라인 DB는 속성과 행(최대 50)."""
    def entry(b: dict, idx: int) -> dict:
        e = {"index": idx, "block_id": b["id"], "type": b["type"], "preview": _preview(b)}
        t = b["type"]
        toggled = t == "toggle" or (t.startswith("heading_") and (b.get(t) or {}).get("is_toggleable"))
        if b.get("has_children") and (toggled or t in ("column_list", "column")):
            kids = paginate(token, "GET", f"/blocks/{b['id']}/children")
            e["children"] = [entry(k, i) for i, k in enumerate(kids)]
        if t == "child_database":
            try:
                db = request(token, "GET", f"/databases/{b['id']}")
                rows = request(token, "POST", f"/databases/{b['id']}/query", {"page_size": MAX_DB_ROWS_IN_READ})
                e["database_id"] = b["id"]
                e["properties"] = _schema(db)
                e["rows"] = [{"row_id": r["id"], "values": {n: _simple(p) for n, p in r["properties"].items()}}
                             for r in rows.get("results", [])]
                e["more_rows"] = bool(rows.get("has_more"))
            except Exception:
                e["rows_error"] = "이 데이터베이스는 읽을 수 없습니다 (통합에 공유되지 않았을 수 있음)"
        return e

    return [entry(b, i) for i, b in enumerate(paginate(token, "GET", f"/blocks/{page_id}/children"))]


# ---------------------------------------------------------------- edit

class EditError(Exception):
    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.message, self.extra = message, extra


def _nid(i: str | None) -> str:
    return (i or "").replace("-", "").lower()


def owned_block(request, token: str, page_id: str, block_id: str) -> dict:
    """block_id가 page_id 페이지 안(최상위 또는 토글·단 안, 4단계까지)의 블록인지 확인하고 블록을 돌려준다."""
    if not isinstance(block_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{32,36}", block_id):
        raise EditError(f"block_id 형식이 올바르지 않습니다: {block_id}")
    try:
        block = cur = request(token, "GET", f"/blocks/{block_id}")
        for _ in range(5):
            if cur.get("archived") or cur.get("in_trash"):
                raise EditError(f"이미 삭제된 블록입니다: {block_id}")
            parent = cur.get("parent") or {}
            if parent.get("type") == "page_id":
                if _nid(parent.get("page_id")) == _nid(page_id):
                    return block
                break
            if parent.get("type") != "block_id":
                break
            cur = request(token, "GET", f"/blocks/{parent['block_id']}")
    except PermissionError:
        pass
    raise EditError(f"이 페이지의 블록이 아닙니다: {block_id} (list_record type=\"노트 내용\" 결과의 block_id만 쓸 수 있어요)")


def _block_md(block: dict) -> str:
    t = block["type"]
    body = block.get(t) or {}
    if "rich_text" in body:
        return plain(body["rich_text"])
    return _preview(block)


def restorable(block: dict) -> dict:
    """되돌리기용: 같은 내용으로 다시 만들 수 있는 블록 (하위 블록은 포함하지 않음, 새 id로 생김)."""
    t = block["type"]
    keep = ("rich_text", "checked", "icon", "color", "language", "url", "expression", "is_toggleable",
            "caption", "type", "external")
    return {"type": t, t: {k: v for k, v in (block.get(t) or {}).items() if k in keep}}


def delete_blocks(request, token: str, page_id: str, block_ids) -> dict:
    if not isinstance(block_ids, list) or not block_ids or not all(isinstance(b, str) for b in block_ids):
        raise EditError("block_ids는 block_id 문자열 배열이어야 합니다")
    ids = list(dict.fromkeys(block_ids))
    if len(ids) > MAX_DELETE:
        raise EditError(f"한 번에 최대 {MAX_DELETE}개까지 삭제할 수 있습니다 ({len(ids)}개 요청)")
    blocks = [owned_block(request, token, page_id, b) for b in ids]  # 전부 확인한 뒤에 지운다
    deleted = []
    for b in blocks:
        try:
            request(token, "DELETE", f"/blocks/{b['id']}")
        except Exception as e:
            raise EditError(f"{len(deleted)}개 삭제 후 {b['id']}에서 실패했습니다: {e}", deleted_content=deleted)
        deleted.append({"block_id": b["id"], "type": b["type"], "text": _block_md(b),
                        "had_children": bool(b.get("has_children")), "restore_block": restorable(b)})
    return {"deleted_content": deleted}


def update_block(request, token: str, page_id: str, block_id, text, checked=None) -> dict:
    if text is None and checked is None:
        raise EditError("update_block에는 text(새 내용) 또는 checked가 필요합니다")
    if text is not None and not isinstance(text, str):
        raise EditError("text 값이 올바르지 않습니다")
    b = owned_block(request, token, page_id, block_id)
    t = b["type"]
    if t not in TEXT_TYPES and t != "code":
        raise EditError(f"이 블록 형식({t})은 글을 수정할 수 없습니다")
    if checked is not None and (t != "to_do" or not isinstance(checked, bool)):
        raise EditError("checked는 to_do 블록에 true/false로만 쓸 수 있습니다")
    patch = {}
    if text is not None:
        patch["rich_text"] = ([{"type": "text", "text": {"content": text[k:k + TEXT_LIMIT]}}
                               for k in range(0, len(text), TEXT_LIMIT)] if t == "code" else inline(text))
    if checked is not None:
        patch["checked"] = checked
    request(token, "PATCH", f"/blocks/{b['id']}", {t: patch})
    before = {"type": t, "text": _block_md(b)}
    if t == "to_do":
        before["checked"] = bool((b.get(t) or {}).get("checked"))
    return {"block_id": b["id"], "before": before}


def remove_original(request, paginate, token: str, page_id: str) -> dict:
    """최상위의 "원문" 토글(예전 노트 저장이 만든 것)만 지운다. append로 여러 개 생겼으면 모두."""
    hits = [b for b in paginate(token, "GET", f"/blocks/{page_id}/children")
            if b["type"] == "toggle" and plain(b["toggle"].get("rich_text")).strip() == "원문"]
    if not hits:
        return {"not_found": True}
    for b in hits:
        request(token, "DELETE", f"/blocks/{b['id']}")
    return {"removed": len(hits), "deleted_content": [{"block_id": b["id"], "type": "toggle", "text": "원문"} for b in hits]}


def _owned_database(request, token: str, page_id: str, database_id) -> dict:
    owned_block(request, token, page_id, database_id)  # 인라인 DB = 그 페이지의 child_database 블록
    return request(token, "GET", f"/databases/{database_id}")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s).casefold()


def _row_props(db: dict, values) -> dict:
    if not isinstance(values, dict) or not values:
        raise EditError("values는 {속성 이름: 값} 객체여야 합니다")
    schema = db.get("properties", {})
    unknown = [k for k in values if k not in schema]
    if unknown:
        raise EditError(f"없는 속성: {', '.join(unknown)}", allowed_properties=list(schema))
    out, bad = {}, {}
    for name, v in values.items():
        p = schema[name]
        t = p["type"]
        if t in ("select", "status", "multi_select"):
            opts = [o["name"] for o in p[t].get("options", [])]
            wanted = v if isinstance(v, list) else [v]
            if t != "multi_select" and isinstance(v, list):
                raise EditError(f"'{name}'에는 값 하나만 넣을 수 있습니다")
            matched = []
            for w in wanted:
                if w in (None, ""):
                    continue
                hit = next((o for o in opts if _norm(o) == _norm(str(w))), None)
                if hit is None:
                    bad[name] = opts
                matched.append(hit)
            if name not in bad:
                out[name] = ({"multi_select": [{"name": m} for m in matched]} if t == "multi_select"
                             else {t: {"name": matched[0]} if matched else None})
        elif t == "date":
            if v in (None, ""):
                out[name] = {"date": None}
            elif not isinstance(v, str) or not _is_date(v):
                raise EditError(f"'{name}'은 YYYY-MM-DD 또는 YYYY-MM-DD~YYYY-MM-DD 형식이어야 합니다")
            else:
                out[name] = _db_value("date", v)
        elif t == "checkbox":
            if isinstance(v, str) and v.lower() in ("true", "false"):
                v = v.lower() == "true"
            if not isinstance(v, bool):
                raise EditError(f"'{name}'은 true/false여야 합니다")
            out[name] = {"checkbox": v}
        elif t == "number":
            try:
                out[name] = {"number": None if v in (None, "") else float(v) if "." in str(v) else int(v)}
            except (TypeError, ValueError):
                raise EditError(f"'{name}'은 숫자여야 합니다")
        elif t in ("title", "rich_text"):
            out[name] = {t: inline(str(v or ""))}
        elif t in ("url", "email", "phone_number"):
            out[name] = {t: str(v) if v else None}
        else:
            raise EditError(f"'{name}' 속성({t})은 이 도구로 바꿀 수 없습니다")
    if bad:
        raise EditError("select 값은 기존 선택지 중 하나여야 합니다: " + ", ".join(bad), allowed_options=bad)
    return out


def add_row(request, token: str, page_id: str, database_id, values) -> dict:
    db = _owned_database(request, token, page_id, database_id)
    row = request(token, "POST", "/pages", {"parent": {"database_id": db["id"]}, "properties": _row_props(db, values)})
    return {"row_id": row["id"], "database_id": db["id"]}


def update_row(request, token: str, page_id: str, row_id, values) -> dict:
    if not isinstance(row_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{32,36}", row_id):
        raise EditError(f"row_id 형식이 올바르지 않습니다: {row_id}")
    try:
        row = request(token, "GET", f"/pages/{row_id}")
    except PermissionError:
        raise EditError(f"이 페이지의 데이터베이스 행이 아닙니다: {row_id}")
    db_id = (row.get("parent") or {}).get("database_id")
    if not db_id or row.get("archived") or row.get("in_trash"):
        raise EditError(f"이 페이지의 데이터베이스 행이 아닙니다: {row_id}")
    try:
        db = _owned_database(request, token, page_id, db_id)
    except EditError:
        raise EditError(f"이 페이지의 데이터베이스 행이 아닙니다: {row_id} (list_record type=\"노트 내용\" 결과의 row_id만 쓸 수 있어요)")
    props = _row_props(db, values)
    request(token, "PATCH", f"/pages/{row_id}", {"properties": props})
    return {"row_id": row["id"], "before": {n: _simple(row["properties"][n]) for n in props if n in row["properties"]}}
