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
cd "$APP_DIR"
$VERCEL env rm DIFY_API_BASE production --yes >/dev/null 2>&1 || true
printf '%s' "$URL/v1" | $VERCEL env add DIFY_API_BASE production >/dev/null
if ! out=$($VERCEL --prod --yes 2>&1) || ! grep -q "Aliased" <<<"$out"; then
  echo "Vercel 재배포 실패:" >&2; tail -5 <<<"$out" >&2; exit 1
fi
rm -f .env.local
echo "$URL" > "$STATE/synced"
echo "Vercel DIFY_API_BASE → $URL/v1 (운영 재배포 완료)"
