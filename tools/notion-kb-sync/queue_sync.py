# Fed to `flask shell` in the Dify api container (notion-kb-sync.service, daily 07:30).
# Checks each enabled notion_import document's page with Dify's own Notion credential, then queues
# Dify's re-sync for the readable ones (that task re-indexes only pages whose last_edited_time changed).
# Prints one NOTION_SYNC_JSON line; the unit appends it to tools/data/notion_sync.jsonl for the weekly report.
import json, datetime, httpx
from sqlalchemy import select
from extensions.ext_database import db
from models.dataset import Document
from services.datasource_provider_service import DatasourceProviderService
from tasks.document_indexing_sync_task import document_indexing_sync_task

rows = []
docs = db.session.scalars(select(Document).where(
    Document.data_source_type == "notion_import", Document.enabled.is_(True), Document.archived.is_(False))).all()
for d in docs:
    info = d.data_source_info_dict or {}
    row = {"name": d.name, "ok": False, "why": ""}
    try:
        cred = DatasourceProviderService().get_datasource_credentials(
            tenant_id=d.tenant_id, credential_id=info.get("credential_id"),
            provider="notion_datasource", plugin_id="langgenius/notion_datasource")
        if not cred:
            row["why"] = "Dify Notion 인증 정보 없음 (데이터 소스 재연결 필요)"
        else:
            r = httpx.get("https://api.notion.com/v1/pages/" + info["notion_page_id"], timeout=20,
                          headers={"Authorization": "Bearer " + cred["integration_secret"], "Notion-Version": "2022-06-28"})
            if r.status_code == 200:
                row["ok"] = True
                document_indexing_sync_task.delay(str(d.dataset_id), str(d.id))
            elif r.status_code == 404:
                row["why"] = "HTTP 404: Dify 통합이 이 페이지에 연결되어 있지 않음 (Notion 페이지 ⋯ → 연결)"
            elif r.status_code == 401:
                row["why"] = "HTTP 401: Dify Notion 키가 유효하지 않음"
            else:
                row["why"] = f"HTTP 오류 (status={r.status_code})"
    except Exception as e:
        row["why"] = f"{type(e).__name__}: {e}"
    rows.append(row)

out = {"ran_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).isoformat(timespec="seconds"), "rows": rows}
print("NOTION_SYNC_JSON " + json.dumps(out, ensure_ascii=False))

