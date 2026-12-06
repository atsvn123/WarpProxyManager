#!/usr/bin/env bash
set -euo pipefail

REPOSITORY="https://github.com/atsvn123/WarpProxyManager.git"
INSTALL_DIR="${WARP_MANAGER_DIR:-/opt/WarpProxyManager}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo bash setup.sh"
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y git ca-certificates curl

if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${UBUNTU_CODENAME:-$VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

if [[ -d "$INSTALL_DIR/.git" ]]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  if [[ -e "$INSTALL_DIR" ]]; then
    echo "Install path exists and is not a Git repository: $INSTALL_DIR" >&2
    exit 1
  fi
  git clone "$REPOSITORY" "$INSTALL_DIR"
fi

cd "$INSTALL_DIR"
bash ./install.sh
