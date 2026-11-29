#!/usr/bin/env bash
# Ubuntu 22.04/24.04 VPS 초기 설정 (도커 방식). 저장소를 clone한 뒤 bb-trend-bot 폴더에서 실행.
set -euo pipefail
sudo timedatectl set-ntp true                      # 서명 요청은 시각이 맞아야 함
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
fi
[ -f .env ] || { cp .env.example .env; chmod 600 .env; echo ".env 생성됨 — 값 채운 뒤 다시 실행"; exit 0; }
mkdir -p data && sudo chown 1000:1000 data       # 컨테이너 안 bot 사용자(uid 1000)가 쓸 수 있게
sudo docker compose up -d --build
sudo docker compose logs -f --tail 50
