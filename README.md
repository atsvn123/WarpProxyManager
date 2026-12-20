# Cloudflare WARP Manager

A lightweight Ubuntu panel for managing MicroWARP SOCKS5 instances. It provides a web UI and REST API to create, list, check, and delete instances. SQLite and each tunnel's identity persist across restarts. New instances use the MASQUE tunnel with full SOCKS mode by default; WireGuard can be selected with `WARP_TUNNEL_PROTOCOL=wireguard`.

## One-command installation

On a fresh Ubuntu 22.04/24.04 server, run this one-command bootstrap as root:

```bash
sudo bash -c 'apt-get update && apt-get install -y curl && curl -fsSL https://raw.githubusercontent.com/atsvn123/WarpProxyManager/main/setup.sh -o /tmp/warp-manager-setup.sh && bash /tmp/warp-manager-setup.sh'
```

Or, after cloning the repository, run `sudo bash setup.sh`. The bootstrap installs Git and Docker Engine if needed, clones or fast-forwards the repository at `/opt/WarpProxyManager`, configures persistent IPv4/IPv6 Docker firewall rules, builds the panel, and starts it with Docker Compose restart policy. The panel listens on `0.0.0.0:8080`.

## Network binding

Both the panel and created SOCKS5 proxies bind on all interfaces by default:

- Panel: Docker publishes `0.0.0.0:8080` (IPv4).
- Proxy: Docker publishes each selected port as `0.0.0.0:<port>:1080` (IPv4). When the instance has `ipv6: true`, it also publishes `[::]:<port>:1080` (IPv6). With `ipv6: false`, only the IPv4 listener is published.
- Proxy ports from TCP `1024-65535` are accepted by the API and opened in the persistent host Docker firewall rules by `setup.sh`.

This intentionally exposes the panel and authenticated proxies to the network. The panel and its API have no login or API token. Restrict TCP 8080 to trusted IP addresses at your provider firewall/security group, or put it behind an authenticated HTTPS reverse proxy. Each SOCKS5 proxy receives generated credentials unless credentials are explicitly supplied. The provider firewall/security group must also permit the proxy ports clients need to reach.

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

The setup opens TCP 8080 and proxy ports TCP 1024-65535 in Docker's `DOCKER-USER` chain for IPv4 and IPv6 when available. The server provider's external firewall/security group must also permit the required ports. Proxy creation accepts ports from 1024 through 65535, inclusive. This broad range is necessary to support arbitrary user-selected ports; choose ports that are not already used by the host or another container.

If the panel reports `Docker CLI is unavailable in the panel container`, update and rebuild the panel image so the Docker CLI is included:

```bash
sudo bash /opt/WarpProxyManager/setup.sh
sudo docker compose -f /opt/WarpProxyManager/docker-compose.yml exec panel docker version
```

The panel container must also have `/var/run/docker.sock` mounted from the host; Compose configures this mount. Check panel startup details with `sudo docker compose -f /opt/WarpProxyManager/docker-compose.yml logs --tail=100 panel`.

## API

The API does not require a token. `GET /api/config` returns configured endpoints.

```bash
curl http://127.0.0.1:8080/api/proxies
curl -X POST -H 'Content-Type: application/json' \
  -d '{"name":"edge-1","port":10080,"ipv6":true,"warp_license":"YOUR_WARP_PLUS_LICENSE"}' http://127.0.0.1:8080/api/proxies
curl -X PUT -H 'Content-Type: application/json' \
  -d '{"name":"edge-renamed","port":10081,"ipv6":true,"warp_license":"NEW_LICENSE"}' http://127.0.0.1:8080/api/proxies/warp-ID
curl -X POST http://127.0.0.1:8080/api/proxies/warp-ID/check
curl -X POST http://127.0.0.1:8080/api/proxies/warp-ID/rotate
curl -X DELETE http://127.0.0.1:8080/api/proxies/warp-ID
```

Create body fields: `name`, required unique `port` (`1024-65535`), optional `username` and `password` (random strong credentials by default), optional `warp_license`, optional `upstream_proxy`, optional `force_masque_quic` (default false), `ipv6` (default true), and optional `endpoint` from the configured pool. For MASQUE, the panel applies a supplied WARP+ license using `usque account set <KEY>` after the identity is registered, and fails the create/update operation if binding fails. Upstream accepts `socks5://` or `socks5h://` URLs, with optional URL-encoded credentials. When configured, the panel creates a `warp-<id>-tun2socks` sidecar using `TUN2SOCKS_IMAGE` and shares its network namespace with the MicroWARP container. The sidecar routes the container's IP traffic through the SOCKS5 upstream; firewall connection marks keep replies to the public SOCKS listener on the Docker interface and out of the TUN. WARP registration and license API calls, plus the MASQUE connection, therefore use the same upstream route. DNS uses the tun2socks container's configured resolver and remains subject to the upstream's connectivity. The upstream URL and credentials are stored per proxy and never returned by the API; the dashboard only displays its scheme, host, and port. Set `WARP_ENDPOINTS` in `.env` to customize that pool. OpenAPI docs are at `/docs`. Invalid input returns HTTP 422 with field-level validation details; Docker failures return an HTTP error with Docker's message.

Upstream input also accepts `host:port`, `user:password@host:port`, and `host:port:user:password`; these are normalized to `socks5://` URLs automatically for create, edit, and bulk operations. This detects the input format; it does not probe the server's protocol. Use brackets around IPv6 hosts, for example `[2001:db8::1]:1080`. Provider-style `host:port:user:password` treats credentials as literal text and URL-encodes them; URL-style credentials should already be URL-encoded. Existing `socks5://` and `socks5h://` URLs remain supported. Bulk lists can mix the supported formats, one upstream per line.

The **Force MASQUE QUIC / HTTP/3** checkbox sets `MASQUE_HTTP2=0` for the proxy. It is available when creating one proxy, creating in bulk, or editing. If a SOCKS5 upstream is configured, it must support UDP relay (`UDP ASSOCIATE`) and be able to reach the Cloudflare QUIC endpoint. With the checkbox off, upstream proxies receive `MASQUE_HTTP2=1`, and direct proxies use the server's `MASQUE_HTTP2` setting. Bulk creation accepts the same `force_masque_quic` boolean and applies it to every proxy in the request.

The dashboard's edit action updates proxy name, public port, IPv6, WARP+ license, and SOCKS5 upstream, then recreates the container on the same persistent tunnel volume. Leave the license or upstream field empty to keep the saved value; select the corresponding clear checkbox to remove it. If container recreation fails, the API attempts to restore the previous container configuration.

Set `PUBLIC_HOST` in `.env` to the public IPv4 address or DNS name users should connect to. If unset, the panel detects the server's public IPv4 at startup and uses the incoming public host when available. The dashboard displays each SOCKS5 URL with its resolved host and has a copy fallback for browsers without Clipboard API access.

MASQUE is the default because it avoids the WireGuard UDP transport. Defaults are `MASQUE_PROXY_MODE=socks` (full TCP+UDP SOCKS), `MASQUE_HTTP2=1` (HTTP/2 fallback), and `USQUE_DEVICE_NAME` set per instance to its configured proxy name. When binding or removing WARP+, the panel updates the saved HTTP/2 endpoint to the account-type pool before restarting usque (WARP: `162.159.198.2` / `2606:4700:103::2`; WARP+: `162.159.199.2` / `2606:4700:104::2`). MASQUE uses more memory than WireGuard. Existing instances are recreated automatically with the configured tunnel protocol when the panel starts, preserving their named `/etc/wireguard` volumes. With MASQUE enabled, endpoint rotation is disabled because `ENDPOINT_IP` is a WireGuard setting. **Reset IP** restarts the client/container while preserving the existing identity and license. **Deep Reset** creates a fresh identity volume, registers a new device, and waits for working IPv4 egress before reporting the old/new address. Cloudflare may rate-limit new registrations and may assign the same egress IPv4 again. The old identity is retained and the old proxy restored if the new container fails to provide IPv4 egress.

The proxy list supports per-instance selection and select-all, with bulk editing, Reset IP, Deep Reset, test, copy, and delete. Bulk create, edit, Reset IP, and Deep Reset share a worker pool with 16 concurrent operations by default. Set `PROXY_BATCH_CONCURRENCY` to a positive integer in `.env` to adjust it. The dashboard streams progress for each proxy and lets you reselect failed proxies after bulk edit or reset. Bulk edit assigns name suffixes and upstreams in ascending port order.

`POST /api/proxies/bulk` accepts `name_prefix`, `start_port`, `count` (1–100), and optional proxy settings, and returns the result for each port. The dashboard uses NDJSON progress streams at `POST /api/proxies/bulk/stream`, `POST /api/proxies/bulk/edit`, `POST /api/proxies/bulk/reconnect`, and `POST /api/proxies/bulk/reset-keys`. Edit and reset requests accept an `ids` array.

Example bulk request with multiple upstreams. Entries are assigned round-robin, keeping instance counts per upstream balanced to within one:

```bash
curl -X POST http://127.0.0.1:8080/api/proxies/bulk \
  -H 'Content-Type: application/json' \
  -d '{"name_prefix":"edge","start_port":10800,"count":5,"ipv6":true,"upstream_proxy":"socks5h://user:password@proxy-a.example:1080\nsocks5://user:password@proxy-b.example:1080"}'
```

If a proxy has an upstream configured, its tun2socks sidecar and WARP container are recreated together during edit, reset, and startup reconciliation. The deployment host must expose `/dev/net/tun` to Docker and permit the tun2socks image to create a TUN device (`NET_ADMIN`). The panel uses the official `xjasonlyu/tun2socks` image by default; override it with `TUN2SOCKS_IMAGE` if needed.

## Tunnel behavior

With WireGuard, `ENDPOINT_IP` chooses a peer address, not a guaranteed egress IP. Rotating it cannot promise distinct IP ranges. With MASQUE, endpoint selection is handled by MicroWARP/usque. The check action queries `api.ipify.org` and `api6.ipify.org` through each SOCKS instance and returns per-family connection errors when a check fails. Reset IP reconnects without changing identity; Deep Reset registers an identity using a fresh persistent volume. Cloudflare may rate-limit new registrations, and a different egress IP is not guaranteed.

MicroWARP supports dual-stack tunnel egress. IPv6 client connectivity also depends on the Ubuntu host's IPv6 and Docker network configuration. SOCKS5 instances require credentials and do not enable unauthenticated proxy access.
