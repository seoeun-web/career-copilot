"""Template-based Notion pages: create from templates/*.json, read, edit.

Stdlib only, and every call takes the user's Notion token as an argument (no
env, no globals), so the same module runs on the local tool server and on
Vercel. Notion API version 2026-03-11 (views + data sources); the older
notion-records tools stay on 2022-06-28.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2026-03-11"
TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
TEXT_BLOCKS = ("paragraph", "heading_1", "heading_2", "heading_3", "bulleted_list_item",
               "numbered_list_item", "to_do", "quote", "callout", "toggle")
SHORT = {"p": "paragraph", "h1": "heading_1", "h2": "heading_2", "h3": "heading_3",
         "bullet": "bulleted_list_item", "number": "numbered_list_item", "todo": "to_do",
         "quote": "quote", "callout": "callout"}
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


class NotionError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class InputError(ValueError):
    """Bad caller input (unknown template, missing field, block not on the page...)."""


def request(token: str, method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        NOTION_API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION,
                 "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(min(float(e.headers.get("Retry-After") or 1), 5))
                continue
            try:
                err = json.loads(e.read())
            except ValueError:
                err = {}
            raise NotionError(e.code, err.get("code", ""), err.get("message", "")) from None
    raise AssertionError("unreachable")


def _paginate(token: str, method: str, path: str, body: dict | None = None) -> list[dict]:
    out, cursor = [], None
    while True:
        if method == "GET":
            sep = "&" if "?" in path else "?"
            data = request(token, "GET", path + (f"{sep}start_cursor={cursor}" if cursor else ""))
        else:
            data = request(token, method, path, {**(body or {}), **({"start_cursor": cursor} if cursor else {})})
        out += data.get("results", [])
        if not data.get("has_more"):
            return out
        cursor = data["next_cursor"]


def _norm_id(i: str | None) -> str:
    return (i or "").replace("-", "").lower()


def _rt(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": text[i:i + 2000]}} for i in range(0, len(text), 2000)] if text else []


def _plain(rich: list[dict] | None) -> str:
    return "".join(r.get("plain_text") or r.get("text", {}).get("content", "") for r in rich or [])


# --- templates --------------------------------------------------------------

def load_templates(directory: str = TEMPLATES_DIR) -> dict[str, dict]:
    out = {}
    for name in sorted(os.listdir(directory)):
        if name.endswith(".json"):
            with open(os.path.join(directory, name), encoding="utf-8") as f:
                t = json.load(f)
            out[t["id"]] = t
    return out


def list_templates(directory: str = TEMPLATES_DIR) -> list[dict]:
    """Gallery entries: id, name, description, icon, inputs, and a preview outline
    (headings and databases with their views, in page order)."""
    out = []
    for t in load_templates(directory).values():
        dbs = {d["key"]: d for d in t["databases"]}
        outline = []
        for b in t["page"]["blocks"]:
            if "database" in b:
                d = dbs[b["database"]]
                outline.append({"type": "database", "title": d["title"], "views": [v["type"] for v in d.get("views", [])]})
            elif any(k in b for k in ("h1", "h2", "h3")):
                outline.append({"type": "heading", "text": next(b[k] for k in ("h1", "h2", "h3") if k in b)})
        out.append({k: t[k] for k in ("id", "name", "description", "icon", "inputs")} | {"preview": outline})
    return out


def _fill(text: str, values: dict) -> str | None:
    """Placeholders filled; None when the text had a placeholder and every one was empty
    (so "목표: {goal}" without a goal is left out instead of written half-empty)."""
    names = _PLACEHOLDER.findall(text)
    if names and not any(values.get(n) for n in names):
        return None
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1)) or ""), text)


def resolve_inputs(template: dict, inputs: dict) -> dict:
    values = {}
    for field in template["inputs"]:
        v = inputs.get(field["name"])
        v = (v.strip() if isinstance(v, str) else v) or field.get("default", "")
        if field.get("required") and not v:
            raise InputError(f"'{field['label']}'({field['name']}) 값이 필요합니다")
        if v and field.get("type") == "date" and not (isinstance(v, str) and _DATE.match(v)):
            raise InputError(f"'{field['label']}'은 YYYY-MM-DD 형식이어야 합니다")
        values[field["name"]] = v
    unknown = set(inputs) - {f["name"] for f in template["inputs"]}
    if unknown:
        raise InputError(f"알 수 없는 입력값: {', '.join(sorted(unknown))}")
    return values


def _block(b: dict, values: dict) -> dict | None:
    (short, text), = b.items()
    text = _fill(text, values)
    if text is None:
        return None
    kind = SHORT[short]
    body: dict = {"rich_text": _rt(text)}
    if kind == "to_do":
        body["checked"] = False
    if kind == "callout":
        body["icon"] = {"type": "emoji", "emoji": "💡"}
    return {"type": kind, kind: body}


def _schema(prop: dict, data_sources: dict[str, str]) -> dict:
    t = prop["type"]
    if t in ("select", "multi_select"):
        return {t: {"options": [{"name": o} for o in prop.get("options", [])]}}
    if t == "relation":
        return {"relation": {"data_source_id": data_sources[prop["database"]], "type": "single_property",
                             "single_property": {}}}
    return {t: {}}


def _view_body(view: dict, database_id: str, ds_id: str, prop_ids: dict[str, str]) -> dict:
    body = {"database_id": database_id, "data_source_id": ds_id, "name": view["name"], "type": view["type"]}
    if view["type"] == "board":
        body["configuration"] = {"type": "board", "group_by": {
            "type": "select", "property_id": prop_ids[view["group_by"]], "sort": {"type": "manual"}}}
    elif view["type"] == "calendar" and view.get("date_property"):
        body["configuration"] = {"type": "calendar", "date_property_id": prop_ids[view["date_property"]]}
    return body


def create(token: str, template_id: str, inputs: dict, parent_page_id: str,
           templates: dict[str, dict] | None = None) -> dict:
    """Creates the template's page under parent_page_id. Blocks and inline
    databases are added in template order (an inline database lands at the end of
    the page when created, so blocks before it are appended first). A view the
    API refuses becomes a manual_steps entry instead of failing the whole page."""
    t = (templates or load_templates()).get(template_id)
    if t is None:
        raise InputError(f"알 수 없는 템플릿: {template_id}")
    values = resolve_inputs(t, inputs)
    dbs = {d["key"]: d for d in t["databases"]}
    page = request(token, "POST", "/pages", {
        "parent": {"type": "page_id", "page_id": parent_page_id},
        "icon": {"type": "emoji", "emoji": t["icon"]},
        "properties": {"title": {"title": _rt(_fill(t["page"]["title"], values) or t["name"])}}})
    page_id = page["id"]
    created: dict[str, dict] = {}
    manual_steps: list[str] = []
    pending: list[dict] = []

    def flush():
        if pending:
            request(token, "PATCH", f"/blocks/{page_id}/children", {"children": pending[:]})
            pending.clear()

    for b in t["page"]["blocks"]:
        if "database" not in b:
            blk = _block(b, values)
            if blk:
                pending.append(blk)
            continue
        flush()
        d = dbs[b["database"]]
        ds_ids = {k: v["data_source_id"] for k, v in created.items()}
        db = request(token, "POST", "/databases", {
            "parent": {"type": "page_id", "page_id": page_id}, "is_inline": True, "title": _rt(d["title"]),
            "initial_data_source": {"properties": {n: _schema(p, ds_ids) for n, p in d["properties"].items()}}})
        ds_id = db["data_sources"][0]["id"]
        created[d["key"]] = {"title": d["title"], "database_id": db["id"], "data_source_id": ds_id}
        if d.get("views"):
            prop_ids = {n: p["id"] for n, p in request(token, "GET", f"/data_sources/{ds_id}")["properties"].items()}
            for v in d["views"]:
                try:
                    request(token, "POST", "/views", _view_body(v, db["id"], ds_id, prop_ids))
                except NotionError as e:
                    kind = {"calendar": "달력", "board": "보드"}.get(v["type"], v["type"])
                    how = f" ('{v['date_property']}' 기준)" if v.get("date_property") else (
                        f" ('{v['group_by']}'로 묶기)" if v.get("group_by") else "")
                    manual_steps.append(f"'{d['title']}' 데이터베이스에 {kind} 보기 '{v['name']}' 추가{how}")
                    created[d["key"]].setdefault("view_errors", []).append(e.message)
        for row in d.get("rows", []):
            props = {}
            for name, raw in row.items():
                v = _fill(raw, values)
                if v:
                    props[name] = _prop_value(d["properties"][name]["type"], v)
            title_name = next(n for n, p in d["properties"].items() if p["type"] == "title")
            if title_name in props:  # a row without its title value (optional input left empty) is skipped
                request(token, "POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": ds_id},
                                                  "properties": props})
    flush()
    return {"page_id": page_id, "page_url": page.get("url"), "databases": created, "manual_steps": manual_steps}


# --- read -------------------------------------------------------------------

def _preview(block: dict, n: int = 80) -> str:
    t = block["type"]
    body = block.get(t) or {}
    if t == "child_database":
        return body.get("title", "")
    if t == "child_page":
        return body.get("title", "")
    text = _plain(body.get("rich_text"))
    if t == "to_do":
        text = ("[x] " if body.get("checked") else "[ ] ") + text
    return text[:n] + ("…" if len(text) > n else "")


def _simple(prop: dict):
    t = prop["type"]
    v = prop.get(t)
    if t in ("title", "rich_text"):
        return _plain(v)
    if t in ("select", "status"):
        return v and v.get("name")
    if t == "multi_select":
        return [o["name"] for o in v or []]
    if t == "date":
        return v and (v["start"] if not v.get("end") else {"start": v["start"], "end": v["end"]})
    if t == "relation":
        return [r["id"] for r in v or []]
    if t in ("checkbox", "number", "url", "email", "phone_number"):
        return v
    return None


def _data_source(token: str, database_id: str) -> str:
    sources = request(token, "GET", f"/databases/{database_id}").get("data_sources") or []
    if not sources:
        raise InputError("데이터베이스에 데이터 소스가 없습니다")
    return sources[0]["id"]


def read(token: str, page_id: str | None = None, database_id: str | None = None) -> dict:
    """Page → its top-level blocks {index, block_id, type, preview} (an inline
    database shows up as type child_database, block_id = its database_id).
    Database → its rows {index, row_id, values}."""
    if bool(page_id) == bool(database_id):
        raise InputError("page_id 또는 database_id 중 하나만 주세요")
    if page_id:
        blocks = _paginate(token, "GET", f"/blocks/{page_id}/children?page_size=100")
        return {"page_id": page_id, "blocks": [
            {"index": i, "block_id": b["id"], "type": b["type"], "preview": _preview(b)} for i, b in enumerate(blocks)]}
    ds_id = _data_source(token, database_id)
    rows = _paginate(token, "POST", f"/data_sources/{ds_id}/query", {"page_size": 100})
    return {"database_id": database_id, "rows": [
        {"index": i, "row_id": r["id"], "values": {n: _simple(p) for n, p in r["properties"].items()}}
        for i, r in enumerate(rows)]}


# --- edit -------------------------------------------------------------------

def _prop_value(t: str, v) -> dict:
    if t == "title":
        return {"title": _rt(str(v))}
    if t == "rich_text":
        return {"rich_text": _rt(str(v))}
    if t in ("select", "status"):
        return {t: {"name": str(v)} if v else None}
    if t == "multi_select":
        return {"multi_select": [{"name": str(x)} for x in (v if isinstance(v, list) else [v])]}
    if t == "date":
        if not v:
            return {"date": None}
        start, end = (v["start"], v.get("end")) if isinstance(v, dict) else (str(v), None)
        if not _DATE.match(start) or (end and not _DATE.match(end)):
            raise InputError(f"날짜는 YYYY-MM-DD 형식이어야 합니다: {v}")
        return {"date": {"start": start, **({"end": end} if end else {})}}
    if t == "checkbox":
        if not isinstance(v, bool):
            raise InputError(f"체크박스 값은 true/false여야 합니다: {v}")
        return {"checkbox": v}
    if t == "number":
        return {"number": v}
    if t == "relation":
        return {"relation": [{"id": x} for x in (v if isinstance(v, list) else [v])]}
    if t in ("url", "email", "phone_number"):
        return {t: v or None}
    raise InputError(f"이 속성 형식은 수정할 수 없습니다: {t}")


def _props_payload(token: str, ds_id: str, values: dict) -> tuple[dict, dict]:
    """(payload, schema types) for {property name: simple value}; unknown names are rejected."""
    schema = {n: p["type"] for n, p in request(token, "GET", f"/data_sources/{ds_id}")["properties"].items()}
    unknown = set(values) - set(schema)
    if unknown:
        raise InputError(f"없는 속성: {', '.join(sorted(unknown))} (있는 속성: {', '.join(schema)})")
    return {n: _prop_value(schema[n], v) for n, v in values.items()}, schema


def _own_block(token: str, page_id: str, block_id: str) -> dict:
    b = request(token, "GET", f"/blocks/{block_id}")
    parent = b.get("parent") or {}
    if parent.get("type") != "page_id" or _norm_id(parent.get("page_id")) != _norm_id(page_id) or b.get("in_trash"):
        raise InputError(f"이 페이지의 블록이 아닙니다: {block_id} (read 결과의 block_id만 쓸 수 있어요)")
    return b


def _own_row(token: str, database_id: str, row_id: str) -> dict:
    r = request(token, "GET", f"/pages/{row_id}")
    parent = r.get("parent") or {}
    if _norm_id(parent.get("database_id")) != _norm_id(database_id) or r.get("in_trash"):
        raise InputError(f"이 데이터베이스의 행이 아닙니다: {row_id} (read 결과의 row_id만 쓸 수 있어요)")
    return r


def _restorable(b: dict) -> dict:
    """The block as a children[] entry, for undo (re-adding it gives a new id)."""
    t = b["type"]
    body = {k: v for k, v in (b.get(t) or {}).items() if k in ("rich_text", "checked", "icon", "color", "language")}
    return {"type": t, t: body}


def edit(token: str, action: str, *, page_id: str | None = None, database_id: str | None = None,
         block_id: str | None = None, block_ids: list[str] | None = None, row_id: str | None = None,
         text: str | None = None, checked: bool | None = None, values: dict | None = None) -> dict:
    """update_block / delete_blocks (page_id) and add_row / update_row (database_id).
    Every block/row is checked to belong to the given page/database, and the
    content before the change comes back as "before" (undo)."""
    if action == "update_block":
        if not page_id or not block_id or (text is None and checked is None):
            raise InputError("update_block에는 page_id, block_id, text 또는 checked가 필요합니다")
        b = _own_block(token, page_id, block_id)
        t = b["type"]
        if t not in TEXT_BLOCKS:
            raise InputError(f"이 블록 형식은 글 수정이 안 됩니다: {t}")
        if checked is not None and t != "to_do":
            raise InputError("checked는 to_do 블록에만 쓸 수 있습니다")
        patch = {**({"rich_text": _rt(text)} if text is not None else {}),
                 **({"checked": checked} if checked is not None else {})}
        request(token, "PATCH", f"/blocks/{block_id}", {t: patch})
        return {"action": action, "block_id": block_id, "before": _restorable(b)}
    if action == "delete_blocks":
        ids = block_ids or ([block_id] if block_id else [])
        if not page_id or not ids:
            raise InputError("delete_blocks에는 page_id와 block_ids가 필요합니다")
        blocks = [_own_block(token, page_id, i) for i in ids]  # verify all before deleting any
        for i in ids:
            request(token, "DELETE", f"/blocks/{i}")
        return {"action": action, "deleted": ids, "before": [
            {"block_id": b["id"], "block": _restorable(b)} for b in blocks]}
    if action == "add_row":
        if not database_id or not values:
            raise InputError("add_row에는 database_id와 values가 필요합니다")
        ds_id = _data_source(token, database_id)
        payload, _ = _props_payload(token, ds_id, values)
        row = request(token, "POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": ds_id},
                                                "properties": payload})
        return {"action": action, "row_id": row["id"], "before": None}
    if action == "update_row":
        if not database_id or not row_id or not values:
            raise InputError("update_row에는 database_id, row_id, values가 필요합니다")
        r = _own_row(token, database_id, row_id)
        ds_id = (r.get("parent") or {}).get("data_source_id") or _data_source(token, database_id)
        payload, _ = _props_payload(token, ds_id, values)
        request(token, "PATCH", f"/pages/{row_id}", {"properties": payload})
        return {"action": action, "row_id": row_id,
                "before": {n: _simple(r["properties"][n]) for n in values}}
    raise InputError(f"알 수 없는 action: {action} (update_block, delete_blocks, add_row, update_row)")
