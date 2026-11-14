#!/usr/bin/env bash
# Dify 대화 연결을 손으로 다시 여는 명령. 평소에는 부팅 때 systemd가 자동으로 켠다:
#   dify-gateway.service (gateway.py :8790) + dify-tunnel.service (cloudflared 임시 터널 → vercel-sync.sh가
#   Vercel DIFY_API_BASE 갱신·운영 재배포). 유닛 파일 원본: tools/systemd/ (~/.config/systemd/user/에 symlink)
# 사용: ~/career-copilot/tools/dify-gateway/tunnel-up.sh   로그: journalctl --user -u dify-tunnel -e
set -euo pipefail
systemctl --user restart dify-gateway.service dify-tunnel.service
echo "터널: $(cat "$HOME/.cache/dify-tunnel/url")"
echo "완료: https://career-copilot-api.vercel.app/ 에서 대화를 확인하세요"
