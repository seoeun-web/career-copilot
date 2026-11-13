#!/usr/bin/env bash
# Starts the notion-records (8788), fetch-page (8787), and naver-search
# (8789) tool servers together, each reading its own .env. Runs in the
# foreground as a supervisor: if any child exits, the rest are stopped
# and this script exits too. Intended both for manual use and as the
# ExecStart of a systemd --user service (see ../README or the unit file).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/dify-notion-tools"
mkdir -p "$STATE_DIR"

declare -A DEFAULT_PORTS=(
  [notion-records]=8788
  [fetch-page]=8787
  [naver-search]=8789
)

PIDS=()

cleanup() {
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT
trap 'cleanup; exit 143' TERM
trap 'cleanup; exit 130' INT

for name in "${!DEFAULT_PORTS[@]}"; do
  dir="$SCRIPT_DIR/$name"
  if [ ! -f "$dir/server.py" ]; then
    echo "skipping $name: $dir/server.py not found" >&2
    continue
  fi
  (
    cd "$dir" || exit 1
    set -a
    [ -f .env ] && . .env
    set +a
    : "${PORT:=${DEFAULT_PORTS[$name]}}"
    export PORT
    # Use this tool's own venv (e.g. fetch-page's playwright/pdfminer) when
    # present; other tools have no deps of their own and fall back to the
    # system python3 as before.
    PYTHON="$dir/.venv/bin/python3"
    [ -x "$PYTHON" ] || PYTHON=python3
    exec "$PYTHON" server.py --serve
  ) >> "$STATE_DIR/$name.log" 2>&1 &
  pid=$!
  PIDS+=("$pid")
  echo "$name: started (pid $pid) -> $STATE_DIR/$name.log" >&2
done

if [ "${#PIDS[@]}" -eq 0 ]; then
  echo "no tool servers were started" >&2
  exit 1
fi

wait -n "${PIDS[@]}"
exit_code=$?
echo "a tool server exited (code $exit_code); stopping the rest" >&2
exit "$exit_code"
