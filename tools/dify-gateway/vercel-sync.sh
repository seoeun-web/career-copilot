#!/usr/bin/env bash
# 현재 임시 터널 주소를 Vercel DIFY_API_BASE에 넣고 운영 재배포. dify-tunnel.service가 cloudflared를
# 켤 때마다 실행한다 (ExecStartPost) — 임시 터널은 켤 때마다 주소가 바뀌기 때문.
# 주소는 cloudflared metrics의 /quicktunnel에서 읽고, Dify까지 닿는지(키 없이 401) 확인한 뒤에만 반영한다.
set -euo pipefail
METRICS="${TUNNEL_METRICS:-127.0.0.1:20241}"
STATE="$HOME/.cache/dify-tunnel"; mkdir -p "$STATE"
APP_DIR="$HOME/job_api_test"; VERCEL="npx -y vercel@65.14.0"

URL=""
for _ in $(seq 1 60); do  # 새 trycloudflare 주소는 DNS가 퍼질 때까지 수십 초 걸린다
  host=$(curl -s -m 3 "http://$METRICS/quicktunnel" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("hostname", ""))' 2>/dev/null || true)
  if [ -n "$host" ] && [ "$(curl -s -o /dev/null -w '%{http_code}' -m 8 -X POST "https://$host/v1/chat-messages" -d '{}')" = "401" ]; then
    URL="https://$host"; break
  fi
  sleep 3
done
[ -n "$URL" ] || { echo "터널이 Dify까지 연결되지 않았어요 (metrics $METRICS, gateway 8790 확인)" >&2; exit 1; }
echo "$URL" > "$STATE/url"

if [ "$(cat "$STATE/synced" 2>/dev/null || true)" = "$URL" ]; then
  echo "Vercel은 이미 $URL 을 쓰고 있어요"; exit 0
fi
# 로컬 파일은 올리지 않는다: 운영 환경변수만 바꾸고, 지금 운영 배포(GitHub에서 빌드된 것)를 그대로 다시 빌드한다.
# APP_DIR로 들어가는 것은 .vercel/project.json(어느 프로젝트인지)을 읽기 위해서뿐.
cd "$APP_DIR"
$VERCEL env rm DIFY_API_BASE production --yes >/dev/null 2>&1 || true
printf '%s' "$URL/v1" | $VERCEL env add DIFY_API_BASE production >/dev/null
# vercel inspect는 systemd(TTY 없음) 아래서 V8 메모리 한도(~4GB)까지 불어나 죽는다 → REST API로 대신.
# 토큰은 CLI 것을 빌린다: 바로 위 env add가 만료된 토큰을 갱신해 둔다.
TOKEN=$(jq -r .token "$HOME/.local/share/com.vercel.cli/auth.json")
TEAM=$(jq -r .orgId .vercel/project.json)
api() { curl -sf -m 15 -H "Authorization: Bearer $TOKEN" "https://api.vercel.com/v13/deployments/$1?teamId=$TEAM"; }
DEPLOY=$(api career-copilot-api.vercel.app | jq -r '.id // empty') || true
[ -n "$DEPLOY" ] || { echo "운영 배포를 찾지 못했어요 (Vercel API)" >&2; exit 1; }
# 새 배포 ID를 JSON으로 받고 API로 완료를 기다린다 (출력은 끝까지 변수로 받아 파이프를 일찍 닫지 않음)
out=$($VERCEL redeploy "$DEPLOY" --environment production --no-wait --json </dev/null 2>&1) || {
  echo "Vercel 재배포 시작 실패:" >&2; tail -5 <<<"$out" >&2; exit 1; }
NEW=$(grep -oE 'dpl_[A-Za-z0-9]+' <<<"$out" | grep -vx "$DEPLOY" | head -1)
[ -n "$NEW" ] || { echo "새 배포 ID를 읽지 못했어요:" >&2; tail -5 <<<"$out" >&2; exit 1; }
state=""
for _ in $(seq 1 60); do  # 최대 5분
  state=$(api "$NEW" | jq -r '.readyState // empty') || true
  case "$state" in READY|ERROR|CANCELED) break ;; esac
  sleep 5
done
[ "$state" = "READY" ] || { echo "Vercel 재배포 실패 ($NEW): ${state:-응답 없음}" >&2; exit 1; }
echo "$URL" > "$STATE/synced"
echo "Vercel DIFY_API_BASE → $URL/v1 (운영 배포 $DEPLOY → $NEW 다시 빌드)"
