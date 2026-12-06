# Cloudflare WARP Manager

A lightweight Ubuntu panel for managing MicroWARP SOCKS5 instances. It provides a web UI and bearer-token REST API to create, list, check, rotate the configured WireGuard endpoint, and delete instances. SQLite and each tunnel's WireGuard identity persist across restarts.

## One-command installation

On a fresh Ubuntu 22.04/24.04 server, run this one-command bootstrap as root:

```bash
sudo bash -c 'apt-get update && apt-get install -y curl && curl -fsSL https://raw.githubusercontent.com/atsvn123/WarpProxyManager/main/setup.sh -o /tmp/warp-manager-setup.sh && bash /tmp/warp-manager-setup.sh'
```

Or, after cloning the repository, run `sudo bash setup.sh`. The bootstrap installs Git and Docker Engine if needed, clones or fast-forwards the repository at `/opt/WarpProxyManager`, generates a panel token, configures persistent IPv4/IPv6 Docker firewall rules, builds the panel, and starts it with Docker Compose restart policy. The panel listens on `0.0.0.0:8080`; the token is printed during first install and stored in `/opt/WarpProxyManager/.env`.

## Network binding

Both the panel and created SOCKS5 proxies bind on all interfaces by default:

- Panel: Docker publishes `0.0.0.0:8080` (IPv4).
- Proxy: Docker publishes each selected port as `0.0.0.0:<port>:1080` (IPv4). When the instance has `ipv6: true`, it also publishes `[::]:<port>:1080` (IPv6). With `ipv6: false`, only the IPv4 listener is published.
- Proxy ports are restricted to TCP `10000-20000` by default and opened in the persistent host Docker firewall rules by `setup.sh`.

This intentionally exposes the panel and authenticated proxies to the network. Restrict access to TCP 8080 and the proxy port range at your provider firewall/security group. The panel has no TLS termination built in; use an HTTPS reverse proxy if browser access crosses an untrusted network. Each proxy receives generated SOCKS credentials unless credentials are explicitly supplied.

## Update an existing installation

After the latest changes have been pushed to GitHub, run this on the Ubuntu server:

```bash
sudo bash /opt/WarpProxyManager/setup.sh
```

The setup script fast-forwards the repository, preserves the existing `.env` and proxy data, reapplies the IPv4/IPv6 firewall rules, then rebuilds and restarts the panel. The panel is available at `http://<server-ip>:8080` after it completes. Check the deployment with:

```bash
sudo docker compose -f /opt/WarpProxyManager/docker-compose.yml ps
sudo systemctl status warp-manager-firewall.service
```

The setup opens TCP 8080 and proxy ports TCP 10000-20000 in Docker's `DOCKER-USER` chain for IPv4 and IPv6 when available. The server provider's external firewall/security group must also permit those ports. Proxy creation only accepts ports in the configured range.

## API

Send `Authorization: Bearer <PANEL_TOKEN>` to API endpoints. `GET /api/config` returns configured endpoints.

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"edge-1","port":10080,"ipv6":true}' http://127.0.0.1:8080/api/proxies
curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies/warp-ID/check
curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies/warp-ID/rotate
curl -X DELETE -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/proxies/warp-ID
```

Create body fields: `name`, required unique `port`, optional `username` and `password` (random strong credentials by default), `ipv6` (default true), and optional `endpoint` from the configured pool. Set `WARP_ENDPOINTS` in `.env` to customize that pool. OpenAPI docs are at `/docs`.

## Endpoint and address behavior

`ENDPOINT_IP` chooses a WireGuard peer address, not a guaranteed egress IP. Rotating it can improve reachability or vary the path, but Cloudflare may still assign the same public egress IPv4/IPv6. It cannot promise distinct IP ranges. The endpoint list is deliberately configurable; only use currently reachable, valid Cloudflare WARP endpoints. The check action queries `api.ipify.org` and `api6.ipify.org` through each SOCKS instance and looks up approximate IPv4 location/ASN through `ipapi.co`.

MicroWARP supports dual-stack tunnel egress. IPv6 client connectivity also depends on the Ubuntu host's IPv6 and Docker network configuration. SOCKS5 instances require credentials and do not enable unauthenticated proxy access.
