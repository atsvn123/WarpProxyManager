# Cloudflare WARP Manager

A lightweight Ubuntu panel for managing MicroWARP SOCKS5 instances. It provides a web UI and bearer-token REST API to create, list, check, rotate the configured WireGuard endpoint, and delete instances. SQLite and each tunnel's WireGuard identity persist across restarts.

## One-command installation

On a fresh Ubuntu 22.04/24.04 server, run this one-command bootstrap as root:

```bash
sudo bash -c 'apt-get update && apt-get install -y curl && curl -fsSL https://raw.githubusercontent.com/atsvn123/WarpProxyManager/main/setup.sh -o /tmp/warp-manager-setup.sh && bash /tmp/warp-manager-setup.sh'
```

Or, after cloning the repository, run `sudo bash setup.sh`. The bootstrap installs Git and Docker Engine if needed, clones or fast-forwards the repository at `/opt/WarpProxyManager`, generates a panel token, builds the panel, and starts it with Docker Compose restart policy. The panel binds to `127.0.0.1:8080` by default. Connect from your workstation with `ssh -L 8080:127.0.0.1:8080 user@server`, then visit http://127.0.0.1:8080. The token is printed during first install and stored in `/opt/WarpProxyManager/.env`.

To bind on all interfaces, set `PANEL_BIND=0.0.0.0` in `/opt/warp-manager/.env`, restrict port 8080 at the firewall, and put the panel behind HTTPS authentication/reverse proxy. SOCKS proxy ports are published on all interfaces; use strong credentials and firewall rules appropriate to your clients.

## API

Send `Authorization: Bearer <PANEL_TOKEN>` to API endpoints. `GET /api/config` returns configured endpoints.

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"edge-1","port":1080,"ipv6":true}' http://127.0.0.1:8080/api/proxies
curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies/warp-ID/check
curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies/warp-ID/rotate
curl -X DELETE -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies/warp-ID
```

Create body fields: `name`, required unique `port`, optional `username` and `password` (random strong credentials by default), `ipv6` (default true), and optional `endpoint` from the configured pool. Set `WARP_ENDPOINTS` in `.env` to customize that pool. OpenAPI docs are at `/docs`.

## Endpoint and address behavior

`ENDPOINT_IP` chooses a WireGuard peer address, not a guaranteed egress IP. Rotating it can improve reachability or vary the path, but Cloudflare may still assign the same public egress IPv4/IPv6. It cannot promise distinct IP ranges. The endpoint list is deliberately configurable; only use currently reachable, valid Cloudflare WARP endpoints. The check action queries `api.ipify.org` and `api6.ipify.org` through each SOCKS instance and looks up approximate IPv4 location/ASN through `ipapi.co`.

MicroWARP supports dual-stack tunnel egress. IPv6 client connectivity also depends on the Ubuntu host's IPv6 and Docker network configuration. SOCKS5 instances require credentials and do not enable unauthenticated proxy access.
