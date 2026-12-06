# tools

Standalone HTTP tool servers meant to be registered as Dify custom tools
(see each tool's own `openapi.yaml`):

- `notion-records/` — `save_record`/`list_record` (port 8788, default)
- `fetch-page/` — `fetch_page` (port 8787, default)
- `naver-search/` — `naver_search` (port 8789, default)

Plus one one-shot script (not an HTTP server, run on a timer):

- `schedule-watch/` — daily exam-schedule change check; see its own
  README. Reuses `notion-records/.env` rather than keeping a second copy
  of the same credentials.

Each tool reads its own `.env` (gitignored) for secrets/config.

`schedule_cache_store.py` is a shared local SQLite module (시험 일정 보관함
cache, its 변경 알림 change-notification log, and its 학습된 경로 table,
all in `data/schedule_cache.db` — gitignored, 700/600 permissions, WAL +
busy_timeout) used by `fetch-page` (보관함/학습된 경로's primary writer —
see its own README for the read-fetch-headless-PDF pipeline that writes
them), `notion-records` (read-only, `list_record type="보관함"`/
`"변경 알림"`/`"학습 경로"`, plus marking 변경 알림 rows read), and
`schedule-watch` (writes 보관함 through the same function fetch-page uses,
is the only writer of 변경 알림, and tracks/deletes a 학습된 경로 that
fails across consecutive daily runs). The model has no save path into any
of the three stores at all. The same DB also holds fetch-page's 공식 후보 / 실패 사례
tables (`list_record type="공식 후보"/"실패 사례"`, read-only); only
`fetch-page/approve_domain.py` (shell; the daily `--auto` run is no longer
chained, see OFFICIAL_DOMAINS.md) changes the allowlist. notion-records also serves the
weekly reports (`tools/data/reports/`) read-only at `GET /reports`.

`fetch-page` additionally keeps its own `.venv` (playwright, pdfminer.six,
pyhwp + six, pyyaml — headless browser, PDF/HWP text, regression runner;
see its README) —
`start-tool-servers.sh` uses it automatically when present.

## 공유 모듈 설치 (한 번만)

`notion_client.py`, `schedule_cache_store.py`, `official_domains.py`는 `pyproject.toml`로 묶여 있어서, 각 도구가 `sys.path`를 고치지 않고 바로 import한다. 쓰는 인터프리터마다 한 번 설치한다:

```bash
cd ~/career-copilot/tools
uv pip install -e . --python fetch-page/.venv/bin/python3          # fetch-page venv
# 시스템 python3 (PEP 668이라 pip 설치 불가) — 사용자 site에 경로만 등록
echo "$PWD" > "$(python3 -c 'import site;print(site.getusersitepackages())')/career_copilot_tools.pth"
```

## Running them together

`start-tool-servers.sh` starts all three servers, each sourcing its own
`.env`, and supervises them (stopping the rest if any one exits):

```bash
./start-tool-servers.sh
```

Logs go to `${XDG_STATE_HOME:-$HOME/.local/state}/dify-notion-tools/`.

## Autostart on login (systemd --user)

A user service is installed at
`~/.config/systemd/user/dify-notion-tools.service` (outside this repo,
machine-specific — not tracked in git) with `ExecStart` pointing at
`start-tool-servers.sh`. It was enabled with:

```bash
systemctl --user daemon-reload
systemctl --user enable --now dify-notion-tools.service
```

`loginctl enable-linger <user>` was also run so the service starts at
boot even before the user logs in, not just on login.

Useful commands:

```bash
systemctl --user status dify-notion-tools.service
systemctl --user restart dify-notion-tools.service
systemctl --user disable --now dify-notion-tools.service   # to stop autostart
journalctl --user -u dify-notion-tools.service -f
```

`schedule-watch.timer`/`schedule-watch.service` run `schedule-watch/watch.py`
once daily at 07:40 (system local time, already Asia/Seoul) — see that
tool's own README.
