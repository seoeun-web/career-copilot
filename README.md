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
