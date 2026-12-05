#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

echo "[azure_setup] Preparing Ubuntu VM in $PROJECT_DIR..."

# 1. Create 2GB swapfile on low-RAM VMs (e.g. Azure B1s 1GB RAM) if no swap active
TOTAL_RAM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
SWAP_ACTIVE=$(swapon --show --noheadings | wc -l)
if [ "$TOTAL_RAM_MB" -lt 3000 ] && [ "$SWAP_ACTIVE" -eq 0 ] && [ ! -f /swapfile ]; then
  echo "[azure_setup] RAM is ${TOTAL_RAM_MB}MB (<3GB); creating 2GB /swapfile for Chromium..."
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
fi

# 2. Install Docker Engine & Docker Compose plugin if missing
if ! command -v docker >/dev/null 2>&1; then
  echo "[azure_setup] Installing Docker..."
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER" || true
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "[azure_setup] Installing docker-compose-plugin..."
  sudo apt-get update && sudo apt-get install -y docker-compose-plugin
fi

# 3. Create persistent host data directories owned by container UID/GID 1000 (node)
mkdir -p ./data/freellmapi ./data/selenium-profile ./data/tmp
sudo chown -R 1000:1000 ./data

# 4. Verify .env and ensure ENCRYPTION_KEY exists
if [ ! -f .env ]; then
  cp .env.example .env
  echo "[azure_setup] Created .env from .env.example. Fill in TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_CHAT_IDS, and WHATSAPP_GROUP_NAMES, then re-run."
  exit 1
fi

if ! grep -q '^ENCRYPTION_KEY=' .env || grep -q '^ENCRYPTION_KEY=$' .env; then
  if command -v openssl >/dev/null 2>&1; then
    ENC_KEY=$(openssl rand -hex 32)
  else
    ENC_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
  fi
  printf '\nENCRYPTION_KEY=%s\n' "$ENC_KEY" >> .env
  echo "[azure_setup] Added generated ENCRYPTION_KEY to .env."
fi

# 5. Build and launch stack
echo "[azure_setup] Building and starting Docker Compose stack..."
if docker info >/dev/null 2>&1; then
  docker compose up -d --build
  docker compose ps
else
  sudo docker compose up -d --build
  sudo docker compose ps
fi

echo "[azure_setup] Done! View logs with: docker compose logs -f"
