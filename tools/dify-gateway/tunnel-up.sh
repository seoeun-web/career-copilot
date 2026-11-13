#!/usr/bin/env bash
# Dify 대화 연결 복구: 게이트웨이 확인 → 임시 터널 새로 열기 → Vercel DIFY_API_BASE 갱신 → 재배포 → 대화 확인.
# 임시 터널(trycloudflare)은 재부팅·만료 때마다 주소가 바뀌어 홈페이지 대화가 끊긴다. 그때 이것 하나만 실행.
# 사용: ~/dify/tools/dify-gateway/tunnel-up.sh
set -euo pipefail
LOG_DIR="$HOME/.cache/dify-tunnel"; mkdir -p "$LOG_DIR"
APP_DIR="$HOME/job_api_test"; VERCEL="npx -y vercel@65.14.0"

if ! ss -ltn | grep -q "127.0.0.1:8790"; then
  echo "게이트웨이 시작"
  nohup python3 "$(dirname "$0")/gateway.py" --port 8790 >/dev/null 2>&1 &
  sleep 1
fi

pkill -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8790" || true
nohup "$HOME/.local/bin/cloudflared" tunnel --no-autoupdate --url http://127.0.0.1:8790 > "$LOG_DIR/tunnel.log" 2>&1 &
URL=""
for _ in $(seq 1 40); do
  URL=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG_DIR/tunnel.log" | head -1 || true)
  [ -n "$URL" ] && [ "$(curl -s -o /dev/null -w '%{http_code}' -m 8 -X POST "$URL/v1/chat-messages" -d '{}')" = "401" ] && break
  sleep 3
done
[ -n "$URL" ] || { echo "터널 주소를 받지 못했어요: $LOG_DIR/tunnel.log 확인"; exit 1; }
echo "$URL" > "$LOG_DIR/url"
echo "터널: $URL"

cd "$APP_DIR"
$VERCEL env rm DIFY_API_BASE production --yes >/dev/null 2>&1 || true
printf '%s' "$URL/v1" | $VERCEL env add DIFY_API_BASE production >/dev/null
$VERCEL --prod --yes 2>&1 | grep -E "Aliased|Error" || true
rm -f .env.local
echo "완료: https://career-copilot-api.vercel.app/ 에서 대화를 확인하세요"
