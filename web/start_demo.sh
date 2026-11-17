#!/usr/bin/env bash
set -euo pipefail

KEY_FILE="$HOME/.dify_key.env"
if [ ! -f "$KEY_FILE" ]; then
  echo "키 파일이 없습니다: $KEY_FILE" >&2
  exit 1
fi
source "$KEY_FILE"

if [ -z "${DIFY_API_KEY:-}" ] || [[ "$DIFY_API_KEY" == *"여기에"* ]]; then
  echo "DIFY_API_KEY가 아직 설정되지 않았습니다. $KEY_FILE 을 열어 발급받은 키로 채워주세요." >&2
  exit 1
fi

# Only the demo server: the tool servers are also "python3 server.py --serve".
pkill -f "^python3 server\.py$" 2>/dev/null || true
sleep 1

cd "$(dirname "$(readlink -f "$0")")"
nohup python3 server.py > "$HOME/server.log" 2>&1 &
disown

sleep 1
echo "서버 기동 완료. 상태 확인:"
curl -s http://localhost:8080/api/health
echo
echo "브라우저에서 http://localhost:8080 접속해서 테스트하세요."
