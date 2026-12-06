#!/usr/bin/env bash
set -euo pipefail

MIN="${PROXY_PORT_MIN:-10000}"
MAX="${PROXY_PORT_MAX:-20000}"
PANEL_PORT=8080

allow_rules() {
  local command="$1"
  local docker_chain="DOCKER-USER"

  if "$command" -nL "$docker_chain" >/dev/null 2>&1; then
    if ! "$command" -C "$docker_chain" -p tcp -m conntrack --ctorigdstport "$PANEL_PORT" -j ACCEPT 2>/dev/null; then
      "$command" -I "$docker_chain" 1 -p tcp -m conntrack --ctorigdstport "$PANEL_PORT" -j ACCEPT
    fi
    if ! "$command" -C "$docker_chain" -p tcp -m conntrack --ctorigdstport "${MIN}:${MAX}" -j ACCEPT 2>/dev/null; then
      "$command" -I "$docker_chain" 1 -p tcp -m conntrack --ctorigdstport "${MIN}:${MAX}" -j ACCEPT
    fi
  fi
}

allow_rules iptables
if command -v ip6tables >/dev/null 2>&1; then
  allow_rules ip6tables
fi
