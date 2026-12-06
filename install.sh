#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${WARP_MANAGER_DIR:-/opt/warp-manager}"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo bash install.sh"
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  apt-get update
  apt-get install -y ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${UBUNTU_CODENAME:-$VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

mkdir -p "$INSTALL_DIR"
cp -a "$SOURCE_DIR"/. "$INSTALL_DIR"/
cd "$INSTALL_DIR"
if [[ ! -f .env ]]; then
  cp .env.example .env
  TOKEN="$(openssl rand -hex 32)"
  sed -i "s/^PANEL_TOKEN=.*/PANEL_TOKEN=${TOKEN}/" .env
  echo "Generated panel token: ${TOKEN}"
fi
docker compose up -d --build
echo
echo "WARP Manager is running at http://127.0.0.1:8080"
echo "Use an SSH tunnel to access remotely: ssh -L 8080:127.0.0.1:8080 <user>@<server>"
echo "Manage service: cd ${INSTALL_DIR} && docker compose logs -f"
