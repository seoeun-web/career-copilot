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
DEPLOY=$($VERCEL inspect career-copilot-api.vercel.app </dev/null 2>&1 | awk '$1 == "id" && !f {print $2; f = 1}')  # awk가 끝까지 읽어야 함: 파이프를 먼저 닫으면 vercel이 메모리 폭주로 죽음
[ -n "$DEPLOY" ] || { echo "운영 배포를 찾지 못했어요 (vercel inspect)" >&2; exit 1; }
# 새 배포 ID를 JSON으로 받고 inspect --wait로 완료를 확인한다 (출력은 끝까지 변수로 받아 파이프를 일찍 닫지 않음)
out=$($VERCEL redeploy "$DEPLOY" --environment production --no-wait --json </dev/null 2>&1) || {
  echo "Vercel 재배포 시작 실패:" >&2; tail -5 <<<"$out" >&2; exit 1; }
NEW=$(grep -oE 'dpl_[A-Za-z0-9]+' <<<"$out" | grep -vx "$DEPLOY" | head -1)
[ -n "$NEW" ] || { echo "새 배포 ID를 읽지 못했어요:" >&2; tail -5 <<<"$out" >&2; exit 1; }
if ! out=$($VERCEL inspect "$NEW" --wait --timeout 5m </dev/null 2>&1); then
  echo "Vercel 재배포 실패 ($NEW):" >&2; tail -5 <<<"$out" >&2; exit 1
fi
echo "$URL" > "$STATE/synced"
echo "Vercel DIFY_API_BASE → $URL/v1 (운영 배포 $DEPLOY → $NEW 다시 빌드)"
