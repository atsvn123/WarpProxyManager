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
apt-get install -y git ca-certificates curl iptables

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
if [[ ! -f .env ]]; then
  cp .env.example .env
fi
sed -i 's/^PANEL_BIND=.*/PANEL_BIND=0.0.0.0/' .env
if grep -q '^PROXY_PORT_MIN=10000$' .env; then sed -i 's/^PROXY_PORT_MIN=.*/PROXY_PORT_MIN=1024/' .env; fi
if grep -q '^PROXY_PORT_MAX=20000$' .env; then sed -i 's/^PROXY_PORT_MAX=.*/PROXY_PORT_MAX=65535/' .env; fi
if ! grep -q '^PROXY_PORT_MIN=' .env; then echo 'PROXY_PORT_MIN=1024' >> .env; fi
if ! grep -q '^PROXY_PORT_MAX=' .env; then echo 'PROXY_PORT_MAX=65535' >> .env; fi
if grep -q '^WARP_TUNNEL_PROTOCOL=' .env; then sed -i 's/^WARP_TUNNEL_PROTOCOL=.*/WARP_TUNNEL_PROTOCOL=masque/' .env; else echo 'WARP_TUNNEL_PROTOCOL=masque' >> .env; fi
if grep -q '^MASQUE_PROXY_MODE=' .env; then sed -i 's/^MASQUE_PROXY_MODE=.*/MASQUE_PROXY_MODE=socks/' .env; else echo 'MASQUE_PROXY_MODE=socks' >> .env; fi
if grep -q '^MASQUE_HTTP2=' .env; then sed -i 's/^MASQUE_HTTP2=.*/MASQUE_HTTP2=1/' .env; else echo 'MASQUE_HTTP2=1' >> .env; fi
if ! grep -q '^TUN2SOCKS_IMAGE=' .env; then echo 'TUN2SOCKS_IMAGE=xjasonlyu/tun2socks:latest' >> .env; fi
sed -i '/^PANEL_TOKEN=/d' .env
install -m 0755 firewall.sh /usr/local/sbin/warp-manager-firewall
sed "s|/opt/WarpProxyManager/.env|${INSTALL_DIR}/.env|" warp-manager-firewall.service > /etc/systemd/system/warp-manager-firewall.service
chmod 0644 /etc/systemd/system/warp-manager-firewall.service
systemctl daemon-reload
systemctl enable warp-manager-firewall.service
systemctl restart warp-manager-firewall.service || systemctl start warp-manager-firewall.service
bash ./install.sh
systemctl restart warp-manager-firewall.service
