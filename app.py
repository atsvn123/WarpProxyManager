import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import time
from threading import Lock
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager, contextmanager
from functools import wraps
from pathlib import Path
from weakref import WeakValueDictionary

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DATA = Path(os.getenv("DATA_DIR", "/data"))
DB = DATA / "proxies.sqlite3"
IMAGE = os.getenv("MICROWARP_IMAGE", "ghcr.io/ccbkkb/microwarp:latest")
TUN2SOCKS_IMAGE = os.getenv("TUN2SOCKS_IMAGE", "xjasonlyu/tun2socks:latest")
ENDPOINTS = [x.strip() for x in os.getenv("WARP_ENDPOINTS", "162.159.192.1:2408,162.159.193.1:2408,188.114.96.1:2408,188.114.97.1:2408").split(",") if x.strip()]
PROXY_PORT_MIN = int(os.getenv("PROXY_PORT_MIN", "1024"))
PROXY_PORT_MAX = int(os.getenv("PROXY_PORT_MAX", "65535"))
PUBLIC_HOST = os.getenv("PUBLIC_HOST", "").strip()
DETECTED_PUBLIC_HOST = ""
TUNNEL_PROTOCOL = os.getenv("WARP_TUNNEL_PROTOCOL", "masque").strip().lower()
MASQUE_PROXY_MODE = os.getenv("MASQUE_PROXY_MODE", "socks").strip().lower()
MASQUE_HTTP2 = os.getenv("MASQUE_HTTP2", "1").strip().lower()
PROXY_OPERATIONS = {}
PROXY_OPERATIONS_LOCK = Lock()
PROXY_CHANGE_LOCKS = WeakValueDictionary()
PROXY_CHANGE_LOCKS_GUARD = Lock()
PROXY_BATCH_WORKERS = ThreadPoolExecutor(
    max_workers=int(os.getenv("PROXY_BATCH_CONCURRENCY", "16")),
    thread_name_prefix="proxy-batch",
)


@contextmanager
def proxy_change_lock(proxy_id):
    with PROXY_CHANGE_LOCKS_GUARD:
        lock = PROXY_CHANGE_LOCKS.setdefault(proxy_id, Lock())
    with lock:
        yield


def serialize_proxy_changes(function):
    @wraps(function)
    def run(proxy_id, *args, **kwargs):
        with proxy_change_lock(proxy_id):
            return function(proxy_id, *args, **kwargs)

    return run


def ignore_progress(_message, **_details):
    pass


def run_proxy_batch(targets, task, report, *, success_message="Hoàn tất"):
    def run(index, target):
        label = f"{target['name']} · cổng {target['port']}" if "port" in target else target["id"]
        report(f"{label} — Bắt đầu")

        def report_stage(message):
            report(f"{label} — {message}")

        try:
            result = task(index, target, report_stage if report is not ignore_progress else ignore_progress)
        except HTTPException as exc:
            result = {"status": "error", "error": exc.detail}
        except Exception:
            logger.exception("Batch operation failed for %s", label)
            result = {"status": "error", "error": "Lỗi máy chủ. Xem log của panel để biết chi tiết."}
        return label, {**target, **result}

    total = len(targets)
    report(f"Đã nhận {total} proxy", completed=0, total=total)
    pending = {PROXY_BATCH_WORKERS.submit(run, index, target): index for index, target in enumerate(targets)}
    results = [None] * total
    for completed, future in enumerate(as_completed(pending), start=1):
        label, result = future.result()
        results[pending[future]] = result
        if result["status"] == "error":
            report(f"{label} — {result['error']}", level="error", completed=completed, total=total)
        else:
            message = result.get("message", success_message)
            report(f"{label} — {message}", level="success", completed=completed, total=total)
    return results


def stream_operation(operation):
    async def events():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()

        def publish(event):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, event)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        def report(message, *, level="info", completed=None, total=None):
            event = {"type": "log", "message": message, "level": level, "completed": completed, "total": total}
            publish(event)

        def run():
            try:
                event = {"type": "result", "result": operation(report)}
            except HTTPException as exc:
                event = {"type": "error", "message": str(exc.detail)}
            except Exception:
                logger.exception("Proxy operation failed")
                event = {"type": "error", "message": "Lỗi máy chủ. Xem log của panel để biết chi tiết."}
            publish(event)

        worker = asyncio.create_task(asyncio.to_thread(run))
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=10)
            except TimeoutError:
                event = {"type": "heartbeat"}
            yield json.dumps(event, ensure_ascii=False) + "\n"
            if event["type"] in {"result", "error"}:
                await worker
                return

    return StreamingResponse(events(), media_type="application/x-ndjson", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


@contextmanager
def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def docker(*args, check=True):
    try:
        return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, timeout=90)
    except FileNotFoundError as exc:
        raise HTTPException(503, "Docker CLI is unavailable in the panel container") from exc
    except subprocess.CalledProcessError as exc:
        raise HTTPException(502, exc.stderr.strip() or exc.stdout.strip() or "Docker command failed") from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "Docker operation timed out") from exc


@asynccontextmanager
async def lifespan(_app):
    global DETECTED_PUBLIC_HOST
    DATA.mkdir(parents=True, exist_ok=True)
    if not PUBLIC_HOST:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=5) as response:
                DETECTED_PUBLIC_HOST = response.read().decode().strip()
        except Exception as exc:
            logger.warning("Could not detect public server IP: %s", exc)
    if not Path("/var/run/docker.sock").exists():
        logger.error("Docker socket is not mounted at /var/run/docker.sock")
    try:
        docker("version", "--format", "{{.Client.Version}}/{{.Server.Version}}")
    except HTTPException as exc:
        logger.error("Docker is unavailable during startup: %s", exc.detail)
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS proxies (id TEXT PRIMARY KEY, name TEXT NOT NULL, port INTEGER UNIQUE NOT NULL, username TEXT NOT NULL, password TEXT NOT NULL, endpoint TEXT NOT NULL, ipv6 INTEGER NOT NULL DEFAULT 1, volume TEXT, warp_license TEXT, upstream_proxy TEXT, force_masque_quic INTEGER NOT NULL DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(proxies)")}
        if "ipv6" not in columns:
            conn.execute("ALTER TABLE proxies ADD COLUMN ipv6 INTEGER NOT NULL DEFAULT 1")
        if "volume" not in columns:
            conn.execute("ALTER TABLE proxies ADD COLUMN volume TEXT")
        if "warp_license" not in columns:
            conn.execute("ALTER TABLE proxies ADD COLUMN warp_license TEXT")
        if "upstream_proxy" not in columns:
            conn.execute("ALTER TABLE proxies ADD COLUMN upstream_proxy TEXT")
        if "force_masque_quic" not in columns:
            conn.execute("ALTER TABLE proxies ADD COLUMN force_masque_quic INTEGER NOT NULL DEFAULT 0")
    reconcile_tunnel_protocol()
    yield


app = FastAPI(title="Cloudflare WARP Manager", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
logger = logging.getLogger("warp-manager")


@app.exception_handler(sqlite3.Error)
async def sqlite_error_handler(_request: Request, exc: sqlite3.Error):
    logger.exception("Database request failed", exc_info=exc)
    return JSONResponse(status_code=503, content={"detail": f"Database error: {exc}"})


@app.exception_handler(Exception)
async def unexpected_error_handler(_request: Request, exc: Exception):
    logger.exception("Unhandled request error", exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Unexpected server error; inspect the panel logs"})


class CreateProxy(BaseModel):
    name: str = Field(default="WARP proxy", min_length=1, max_length=48)
    port: int = Field(ge=PROXY_PORT_MIN, le=PROXY_PORT_MAX)
    username: str | None = Field(default=None, min_length=1, max_length=64)
    password: str | None = Field(default=None, min_length=12, max_length=128)
    ipv6: bool = True
    endpoint: str | None = None
    warp_license: str | None = Field(default=None, max_length=128)
    upstream_proxy: str | None = Field(default=None, max_length=2048)
    force_masque_quic: bool = False


class BulkCreate(BaseModel):
    name_prefix: str = Field(default="WARP", min_length=1, max_length=40)
    start_port: int = Field(ge=PROXY_PORT_MIN, le=PROXY_PORT_MAX)
    count: int = Field(ge=1, le=100)
    ipv6: bool = True
    endpoint: str | None = None
    warp_license: str | None = Field(default=None, max_length=128)
    upstream_proxy: str | None = Field(default=None, max_length=100000)
    force_masque_quic: bool = False


class ProxyChanges(BaseModel):
    ipv6: bool | None = None
    warp_license: str | None = Field(default=None, max_length=128)
    clear_warp_license: bool = False
    upstream_proxy: str | None = Field(default=None, max_length=2048)
    clear_upstream_proxy: bool = False
    force_masque_quic: bool | None = None


class EditProxy(ProxyChanges):
    name: str = Field(min_length=1, max_length=48)
    port: int = Field(ge=PROXY_PORT_MIN, le=PROXY_PORT_MAX)
    ipv6: bool


class ProxySelection(BaseModel):
    ids: list[str] = Field(min_length=1)


class BulkEdit(ProxyChanges, ProxySelection):
    name_prefix: str | None = Field(default=None, max_length=40)
    upstream_proxy: str | None = Field(default=None, max_length=100000)


def validate_upstream_proxy(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        if any(character.isspace() for character in value):
            raise ValueError()
        if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*://", value):
            # Provider lists also use host:port:username:password (IPv6 needs brackets).
            credentials = re.fullmatch(r"(\[[^\]]+\]|[^:/@?#]+):([0-9]+):([^:]+):(.*)", value)
            if credentials:
                host, port, username, password = credentials.groups()
                username = urllib.parse.quote(username, safe="")
                password = urllib.parse.quote(password, safe="")
                value = f"{username}:{password}@{host}:{port}"
            value = "socks5://" + value
        parsed = urllib.parse.urlsplit(value)
        username = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
        valid = (
            parsed.scheme.lower() in {"socks5", "socks5h"}
            and parsed.hostname
            and parsed.port is not None
            and 1 <= parsed.port <= 65535
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and all(character.isprintable() for character in username + password)
        )
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(
            422,
            "Upstream must be host:port, user:password@host:port, host:port:user:password, "
            "or a socks5:// / socks5h:// URL; use [IPv6]:port for IPv6",
        )
    return value


def upstream_proxy_display(value):
    if not value:
        return None
    parsed = urllib.parse.urlsplit(value)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}:{parsed.port}"


def public_host(request: Request) -> str:
    if PUBLIC_HOST:
        configured = PUBLIC_HOST.strip("[]")
        try:
            return f"[{configured}]" if ipaddress.ip_address(configured).version == 6 else configured
        except ValueError:
            return configured
    forwarded_host = request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
    if forwarded_host:
        candidate = forwarded_host.rsplit(":", 1)[0] if forwarded_host.count(":") == 1 else forwarded_host
    else:
        candidate = request.url.hostname or ""
    try:
        parsed = ipaddress.ip_address(candidate.strip("[]"))
        if not (parsed.is_private or parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified):
            return f"[{candidate.strip('[]')}]" if parsed.version == 6 else candidate
    except ValueError:
        if candidate and candidate not in {"localhost", "0.0.0.0"}:
            return candidate
    return DETECTED_PUBLIC_HOST or candidate or "YOUR_SERVER_IP"


def proxy_connect(row, host):
    return f"socks5://{row['username']}:{row['password']}@{host}:{row['port']}"


def public_proxy(row, host):
    result = {key: value for key, value in dict(row).items() if key not in {"warp_license", "upstream_proxy"}}
    result["has_warp_license"] = bool(row["warp_license"])
    result["has_upstream_proxy"] = bool(row["upstream_proxy"])
    result["upstream_proxy_display"] = upstream_proxy_display(row["upstream_proxy"])
    result["force_masque_quic"] = bool(row["force_masque_quic"])
    result["connect"] = proxy_connect(row, host)
    return result


def create_one(body: CreateProxy, report=ignore_progress):
    if body.warp_license and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "WARP+ license binding is supported only with the MASQUE/usque tunnel")
    endpoint = body.endpoint or (ENDPOINTS[0] if ENDPOINTS else "")
    if not endpoint:
        raise HTTPException(400, "Configure at least one WARP_ENDPOINTS value")
    try:
        host, endpoint_port = endpoint.rsplit(":", 1)
        ipaddress.ip_address(host.strip("[]"))
        if not 1 <= int(endpoint_port) <= 65535:
            raise ValueError()
    except ValueError as exc:
        raise HTTPException(400, "Endpoint must be an IP address and port, for example 162.159.192.1:2408") from exc
    upstream_proxy = validate_upstream_proxy(body.upstream_proxy)
    if upstream_proxy and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "SOCKS5 upstream routing is supported only with the MASQUE/usque tunnel")
    if body.force_masque_quic and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "Force QUIC requires the MASQUE/usque tunnel")
    row = {
        "id": "warp-" + secrets.token_hex(5),
        "name": body.name,
        "port": body.port,
        "username": body.username or secrets.token_urlsafe(8),
        "password": body.password or secrets.token_urlsafe(18),
        "endpoint": endpoint,
        "ipv6": int(body.ipv6),
        "volume": "warp-" + secrets.token_hex(8),
        "warp_license": body.warp_license.strip() if body.warp_license else None,
        "upstream_proxy": upstream_proxy,
        "force_masque_quic": int(body.force_masque_quic),
    }
    with proxy_change_lock(row["id"]):
        try:
            with db() as conn:
                conn.execute("INSERT INTO proxies(id,name,port,username,password,endpoint,ipv6,volume,warp_license,upstream_proxy,force_masque_quic) VALUES (:id,:name,:port,:username,:password,:endpoint,:ipv6,:volume,:warp_license,:upstream_proxy,:force_masque_quic)", row)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise HTTPException(409, f"Port {body.port} is already assigned") from exc
            raise
        try:
            start_proxy_containers(row, body.ipv6, report=report)
            if row["warp_license"]:
                apply_warp_license(row["id"], row["warp_license"], row, report=report)
            elif report is not ignore_progress and TUNNEL_PROTOCOL == "masque":
                wait_for_masque_identity(row["id"], report=report)
        except Exception:
            try:
                remove_proxy_containers(row["id"])
                docker("volume", "rm", row["volume"], check=False)
                with db() as conn:
                    conn.execute("DELETE FROM proxies WHERE id=?", (row["id"],))
            except Exception:
                logger.exception("Could not clean up failed create for %s", row["id"])
                set_proxy_operation(row["id"], "error", "Create failed and cleanup did not complete")
            raise
    return row


def container_args(row, ipv6=True):
    protocol = TUNNEL_PROTOCOL
    upstream_proxy = row.get("upstream_proxy")
    masque_http2 = "1" if upstream_proxy else MASQUE_HTTP2
    force_quic = protocol == "masque" and row.get("force_masque_quic")
    if force_quic:
        masque_http2 = "0"
    args = ["run", "-d", "--name", row["id"], "--restart", "unless-stopped", "--label", f"warp-manager.protocol={protocol}", "--label", f"warp-manager.upstream-tun={'1' if upstream_proxy else '0'}", "--cap-add", "NET_ADMIN", "--cap-add", "SYS_MODULE"]
    if force_quic:
        args.extend(["--label", "warp-manager.force-quic=1"])
    if upstream_proxy:
        args.extend(["--network", f"container:{tun2socks_name(row['id'])}"])
    else:
        args.extend(["--sysctl", "net.ipv4.conf.all.src_valid_mark=1", "--sysctl", "net.ipv6.conf.all.disable_ipv6=0", "--sysctl", "net.ipv6.conf.default.disable_ipv6=0", "--sysctl", "net.ipv6.conf.all.forwarding=1", "-p", f"0.0.0.0:{row['port']}:1080"])
        if ipv6:
            args.extend(["-p", f"[::]:{row['port']}:1080"])
    volume = row["volume"] or f"{row['id']}-data"
    args.extend(["-v", f"{volume}:/etc/wireguard", "-e", f"SOCKS_USER={row['username']}", "-e", f"SOCKS_PASS={row['password']}", "-e", f"ENABLE_IPV6={'1' if ipv6 else '0'}", "-e", f"TUNNEL_PROTOCOL={protocol}", "-e", f"MASQUE_PROXY_MODE={MASQUE_PROXY_MODE}", "-e", f"MASQUE_HTTP2={masque_http2}", "-e", f"USQUE_DEVICE_NAME={row['name']}", "-e", f"ENDPOINT_IP={row['endpoint']}"])
    args.extend([IMAGE])
    return args


def tun2socks_name(proxy_id):
    return f"{proxy_id}-tun2socks"


def tun2socks_args(row, ipv6=True):
    mark = "0x22b"
    # The sidecar accepts socks5:// even when the URL was entered as socks5h://.
    upstream_proxy = "socks5://" + row["upstream_proxy"].split("://", 1)[1]
    extra_commands = (
        f"iptables -t mangle -A PREROUTING -p tcp --dport 1080 -j CONNMARK --set-mark {mark}; "
        f"iptables -t mangle -A OUTPUT -m connmark --mark {mark} -j MARK --set-mark {mark}; "
        f"ip6tables -t mangle -A PREROUTING -p tcp --dport 1080 -j CONNMARK --set-mark {mark}; "
        f"ip6tables -t mangle -A OUTPUT -m connmark --mark {mark} -j MARK --set-mark {mark}; "
        f"ip -6 route replace default dev tun0 table {mark}; "
        f"ip -6 rule add not fwmark {mark} table {mark}"
    )
    args = ["run", "-d", "--name", tun2socks_name(row["id"]), "--restart", "unless-stopped", "--label", "warp-manager.role=tun2socks", "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun:/dev/net/tun", "--sysctl", "net.ipv4.conf.all.src_valid_mark=1", "--sysctl", "net.ipv6.conf.all.disable_ipv6=0", "--sysctl", "net.ipv6.conf.default.disable_ipv6=0", "-e", f"PROXY={upstream_proxy}", "-e", "TUN=tun0", "-e", "ADDR=198.18.0.1/15", "-e", f"FWMARK={mark}", "-e", f"EXTRA_COMMANDS={extra_commands}", "-p", f"0.0.0.0:{row['port']}:1080"]
    if ipv6:
        args.extend(["-p", f"[::]:{row['port']}:1080"])
    args.append(TUN2SOCKS_IMAGE)
    return args


def start_proxy_containers(row, ipv6=True, report=ignore_progress):
    tun_name = None
    if row.get("upstream_proxy"):
        tun_name = tun2socks_name(row["id"])
        docker("rm", "-f", tun_name, check=False)
    try:
        if tun_name:
            report("Khởi động sidecar SOCKS5 và chờ giao diện TUN")
            docker(*tun2socks_args(row, ipv6))
            state = docker("inspect", "-f", "{{.State.Status}}", tun_name, check=False).stdout.strip()
            if state != "running":
                raise HTTPException(502, "tun2socks upstream sidecar did not start; check /dev/net/tun and upstream SOCKS5 connectivity")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                ready = docker("exec", tun_name, "ip", "link", "show", "tun0", check=False)
                if ready.returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise HTTPException(504, "tun2socks did not finish configuring its TUN interface")
        report("Khởi động container WARP")
        docker(*container_args(row, ipv6))
    except HTTPException:
        docker("rm", "-f", row["id"], check=False)
        if tun_name:
            docker("rm", "-f", tun_name, check=False)
        raise


def remove_proxy_containers(proxy_id):
    docker("rm", "-f", proxy_id, check=False)
    docker("rm", "-f", tun2socks_name(proxy_id), check=False)


def apply_warp_license(proxy_id, license_key, proxy=None, report=ignore_progress):
    sync_warp_license(proxy_id, "set", license_key, proxy, report=report)


def clear_warp_license(proxy_id, proxy=None, report=ignore_progress):
    sync_warp_license(proxy_id, "reset", proxy=proxy, report=report)


MASQUE_CONFIG_PATH = "/etc/wireguard/masque-config.json"


def wait_for_masque_identity(proxy_id, report=ignore_progress, *, updating_license=False):
    report("Chờ usque đăng ký identity MASQUE với Cloudflare")
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        ready = docker("exec", proxy_id, "test", "-s", MASQUE_CONFIG_PATH, check=False)
        if ready.returncode == 0:
            return
        state = docker("inspect", "-f", "{{.State.Status}}", proxy_id, check=False).stdout.strip()
        if state not in {"running", "restarting"}:
            raise HTTPException(502, "MicroWARP stopped before its MASQUE identity was ready")
        time.sleep(2)
    detail = "Timed out waiting for the MASQUE identity"
    if updating_license:
        detail += " before updating WARP+ license"
    raise HTTPException(504, detail)


def sync_warp_license(proxy_id, action, license_key=None, proxy=None, report=ignore_progress):
    wait_for_masque_identity(proxy_id, report=report, updating_license=True)
    report("Gắn WARP+ license" if action == "set" else "Gỡ WARP+ license")
    command = ["exec", proxy_id, "usque", "-c", MASQUE_CONFIG_PATH, "account", action]
    if license_key:
        command.append(license_key)
    result = docker(*command, check=False)
    if result.returncode != 0:
        raise HTTPException(502, f"usque could not {action} the WARP+ license; verify the key and inspect the proxy container logs")
    report("Xác minh tài khoản WARP+ qua usque account info")
    account = docker("exec", proxy_id, "usque", "-c", MASQUE_CONFIG_PATH, "account", "info", check=False)
    if account.returncode != 0:
        raise HTTPException(502, "usque accepted the license command but account status could not be verified")
    if action == "set" and license_key not in account.stdout:
        raise HTTPException(502, "usque accepted the license command but the account does not report the supplied license")

    update_masque_h2_endpoint(proxy_id, premium=action == "set")

    report("Khởi động lại WARP sau khi cập nhật license")
    docker("restart", proxy_id)
    state = docker("inspect", "-f", "{{.State.Status}}", proxy_id, check=False).stdout.strip()
    if state != "running":
        raise HTTPException(502, "WARP+ license was applied, but the proxy did not return to running state")
    if action == "set":
        report("Kiểm tra IPv4 egress qua proxy")
        wait_for_proxy_ipv4(proxy_id, proxy)


def update_masque_h2_endpoint(proxy_id, premium):
    if premium:
        replacements = (
            "s/162[.]159[.]198[.]2/162.159.199.2/g",
            "s/2606:4700:103::2/2606:4700:104::2/g",
        )
    else:
        replacements = (
            "s/162[.]159[.]199[.]2/162.159.198.2/g",
            "s/2606:4700:104::2/2606:4700:103::2/g",
        )
    command = ["exec", proxy_id, "sed", "-i"]
    for replacement in replacements:
        command.extend(["-e", replacement])
    command.append("/etc/wireguard/masque-config.json")
    result = docker(*command, check=False)
    if result.returncode != 0:
        raise HTTPException(502, "Could not update the MASQUE HTTP/2 endpoint for this account type")


def wait_for_proxy_ipv4(proxy_id, proxy=None, attempts=12):
    if proxy is None:
        with db() as conn:
            proxy = conn.execute("SELECT port,username,password FROM proxies WHERE id=?", (proxy_id,)).fetchone()
    row = proxy
    if not row:
        raise HTTPException(404, "Proxy not found while verifying WARP+ egress")
    command = ["curl", "-4", "-fsS", "--max-time", "5", "--socks5-hostname", f"host.docker.internal:{row['port']}", "-U", f"{row['username']}:{row['password']}", "https://api.ipify.org"]
    last_error = "No IPv4 response from the SOCKS5 proxy"
    for attempt in range(attempts):
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=7)
            address = str(ipaddress.ip_address(result.stdout.strip()))
            return address
        except subprocess.CalledProcessError as exc:
            last_error = (exc.stderr.strip() or exc.stdout.strip() or last_error)[-400:]
        except (subprocess.TimeoutExpired, ValueError) as exc:
            last_error = str(exc) or last_error
        if attempt + 1 < attempts:
            time.sleep(5)
    raise HTTPException(502, f"WARP+ license was applied, but IPv4 egress did not become ready: {last_error}")


def probe_socks_egress(row, version, quick=False):
    family_flag = [f"-{version}"] if version == 4 else []
    proxy_url = f"host.docker.internal:{row['port']}"
    auth = f"{row['username']}:{row['password']}"
    address_url = "https://api6.ipify.org" if version == 6 else "https://api.ipify.org"
    probes = ((address_url, False),) if quick or version == 6 else (
        (address_url, False),
        ("https://www.cloudflare.com/cdn-cgi/trace", True),
    )
    errors = []
    for attempt in range(1 if quick else 2):
        for url, is_trace in probes:
            timeout = "5" if quick else "8"
            command = ["curl", *family_flag, "-fsS", "--max-time", timeout, "--socks5-hostname", proxy_url, "-U", auth, url]
            try:
                response = subprocess.run(command, check=True, capture_output=True, text=True, timeout=int(timeout) + 2).stdout.strip()
                if is_trace:
                    response = next((line[3:] for line in response.splitlines() if line.startswith("ip=")), "")
                address = ipaddress.ip_address(response)
                if address.version != version:
                    raise ValueError()
                return str(address), None
            except subprocess.CalledProcessError as exc:
                errors.append((exc.stderr.strip() or exc.stdout.strip() or "SOCKS5 request failed")[-300:])
            except subprocess.TimeoutExpired:
                errors.append("Connection timed out through SOCKS5")
            except ValueError:
                errors.append("IP check service returned an invalid address")
        if attempt == 0:
            time.sleep(2)
    return None, "; ".join(errors)


def wait_for_proxy_egress(row, attempts=12):
    last_errors = {}
    for attempt in range(attempts):
        addresses = {}
        for version in (4, 6):
            address, error = probe_socks_egress(row, version, quick=True)
            if address:
                addresses[f"ipv{version}"] = address
            else:
                last_errors[f"ipv{version}"] = error
        if addresses:
            return addresses
        if attempt + 1 < attempts:
            time.sleep(5)
    detail = "; ".join(f"{family}: {error}" for family, error in last_errors.items())
    raise HTTPException(502, f"Proxy container is running but WARP egress is unavailable: {detail}")


def reconcile_tunnel_protocol():
    if TUNNEL_PROTOCOL not in {"masque", "wireguard"}:
        logger.error("Unsupported WARP_TUNNEL_PROTOCOL=%s; use masque or wireguard", TUNNEL_PROTOCOL)
        return
    with db() as conn:
        rows = conn.execute("SELECT * FROM proxies ORDER BY created_at").fetchall()
    for row in rows:
        try:
            current = docker("inspect", "-f", '{{ index .Config.Labels "warp-manager.protocol" }}', row["id"], check=False).stdout.strip()
            current_upstream_tun = docker("inspect", "-f", '{{ index .Config.Labels "warp-manager.upstream-tun" }}', row["id"], check=False).stdout.strip()
            current_force_quic = docker("inspect", "-f", '{{ index .Config.Labels "warp-manager.force-quic" }}', row["id"], check=False).stdout.strip() == "1"
            proxy_state = docker("inspect", "-f", "{{.State.Status}}", row["id"], check=False).stdout.strip()
            tun_state = docker("inspect", "-f", "{{.State.Status}}", tun2socks_name(row["id"]), check=False).stdout.strip() if row["upstream_proxy"] else "not-required"
            expected_upstream_tun = "1" if row["upstream_proxy"] else "0"
            expected_force_quic = TUNNEL_PROTOCOL == "masque" and bool(row["force_masque_quic"])
            if (
                current == TUNNEL_PROTOCOL
                and proxy_state == "running"
                and current_upstream_tun == expected_upstream_tun
                and current_force_quic == expected_force_quic
                and tun_state in {"running", "not-required"}
            ):
                continue
            logger.info("Recreating %s with %s tunnel", row["id"], TUNNEL_PROTOCOL)
            remove_proxy_containers(row["id"])
            compatible_row = dict(row)
            compatible_row["volume"] = row["volume"] or f"{row['id']}-data"
            start_proxy_containers(compatible_row, bool(row["ipv6"]))
            if not row["volume"]:
                with db() as conn:
                    conn.execute("UPDATE proxies SET volume=? WHERE id=?", (compatible_row["volume"], row["id"]))
        except HTTPException as exc:
            logger.error("Could not switch %s to %s: %s", row["id"], TUNNEL_PROTOCOL, exc.detail)


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/api/config")
def config():
    return {"endpoints": ENDPOINTS, "tunnel_protocol": TUNNEL_PROTOCOL, "masque_proxy_mode": MASQUE_PROXY_MODE, "masque_http2": MASQUE_HTTP2}


@app.get("/api/proxies")
def list_proxies(request: Request):
    host = public_host(request)
    with db() as conn:
        rows = conn.execute("SELECT * FROM proxies ORDER BY created_at DESC").fetchall()
    result = []
    for row in rows:
        try:
            inspect = docker("inspect", "-f", "{{.State.Status}}", row["id"], check=False)
            status = inspect.stdout.strip() or "not-found"
        except HTTPException as exc:
            result.append({**public_proxy(row, host), "status": "docker-unavailable", "protocol": TUNNEL_PROTOCOL, "error": exc.detail})
            continue
        result.append({**public_proxy(row, host), "status": status, "protocol": TUNNEL_PROTOCOL})
    return result


@app.post("/api/proxies", status_code=201)
def create_proxy(body: CreateProxy, request: Request):
    row = create_one(body)
    result = {**public_proxy(row, public_host(request)), "status": "running", "protocol": TUNNEL_PROTOCOL}
    result["warp_plus_bound"] = bool(row["warp_license"])
    return result


@app.put("/api/proxies/{proxy_id}")
def edit_proxy(proxy_id: str, body: EditProxy, request: Request):
    row = update_proxy(proxy_id, body, name=body.name, port=body.port)
    return {**public_proxy(row, public_host(request)), "status": "running", "protocol": TUNNEL_PROTOCOL}


@app.post("/api/proxies/{proxy_id}/edit/stream")
def edit_proxy_stream(proxy_id: str, body: EditProxy):
    def operation(report):
        report(f"{body.name} · cổng {body.port} — Bắt đầu", completed=0, total=1)
        row = update_proxy(proxy_id, body, name=body.name, port=body.port, report=report)
        report(f"{row['name']} · cổng {row['port']} — Hoàn tất", level="success", completed=1, total=1)
        return {"updated": 1, "failed": 0}

    return stream_operation(operation)


@serialize_proxy_changes
def update_proxy(proxy_id, body, *, name=None, port=None, report=ignore_progress):
    if (body.warp_license or body.upstream_proxy) and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "WARP+ license and SOCKS5 upstream routing are supported only with the MASQUE/usque tunnel")
    if body.force_masque_quic and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "Force QUIC requires the MASQUE/usque tunnel")
    with db() as conn:
        existing = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
        if not existing:
            raise HTTPException(404, "Proxy not found")
        if port is not None and conn.execute("SELECT id FROM proxies WHERE port=? AND id<>?", (port, proxy_id)).fetchone():
            raise HTTPException(409, f"Port {port} is already assigned")
    old = dict(existing)
    updated = dict(old)
    if name is not None:
        updated["name"] = name.strip()
    if port is not None:
        updated["port"] = port
    if body.ipv6 is not None:
        updated["ipv6"] = int(body.ipv6)
    if body.force_masque_quic is not None:
        updated["force_masque_quic"] = int(body.force_masque_quic)
    if body.clear_upstream_proxy:
        updated["upstream_proxy"] = None
    elif body.upstream_proxy and body.upstream_proxy.strip():
        updated["upstream_proxy"] = validate_upstream_proxy(body.upstream_proxy)
    if updated["upstream_proxy"] and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "SOCKS5 upstream routing is supported only with the MASQUE/usque tunnel")
    if body.clear_warp_license:
        updated["warp_license"] = None
    elif body.warp_license and body.warp_license.strip():
        updated["warp_license"] = body.warp_license.strip()
    if not updated["name"]:
        raise HTTPException(422, "Name cannot be blank")
    if updated == old and not (body.warp_license or body.clear_warp_license) and isinstance(body, BulkEdit):
        return old
    license_changed = updated["warp_license"] != old["warp_license"] or bool((body.warp_license or "").strip())
    license_update_started = False
    set_proxy_operation(proxy_id, "restarting", "Applying proxy settings and restarting container")
    try:
        report("Dừng container để áp dụng cấu hình mới")
        remove_proxy_containers(proxy_id)
        start_proxy_containers(updated, bool(updated["ipv6"]), report=report)
        if license_changed:
            license_update_started = True
            if updated["warp_license"]:
                apply_warp_license(proxy_id, updated["warp_license"], updated, report=report)
            else:
                clear_warp_license(proxy_id, updated, report=report)
        report("Lưu cấu hình proxy")
        with db() as conn:
            try:
                conn.execute(
                    "UPDATE proxies SET name=:name, port=:port, ipv6=:ipv6, warp_license=:warp_license, "
                    "upstream_proxy=:upstream_proxy, force_masque_quic=:force_masque_quic WHERE id=:id",
                    updated,
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, f"Port {updated['port']} is already assigned") from exc
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else "Lỗi máy chủ. Xem log của panel để biết chi tiết."
        report("Khôi phục cấu hình trước đó")
        try:
            remove_proxy_containers(proxy_id)
            start_proxy_containers(old, bool(old["ipv6"]), report=report)
            if license_update_started:
                if old["warp_license"]:
                    apply_warp_license(proxy_id, old["warp_license"], old, report=report)
                else:
                    clear_warp_license(proxy_id, old, report=report)
        except Exception:
            logger.exception("Failed restoring %s after edit", proxy_id)
            set_proxy_operation(proxy_id, "error", "Update failed and the previous container could not be restored")
            raise HTTPException(502, f"Update failed and the previous container could not be restored. {detail}") from exc
        set_proxy_operation(proxy_id, "error", f"Edit failed; previous configuration restored. {detail}")
        if isinstance(exc, HTTPException):
            raise HTTPException(exc.status_code, f"Update failed; previous settings were restored. {detail}") from exc
        raise
    set_proxy_operation(proxy_id, "live", "Settings updated and container restarted")
    return updated


@app.post("/api/proxies/bulk", status_code=201)
def bulk_create(body: BulkCreate, request: Request):
    return create_many(body, public_host(request))


def create_many(body, host=None, report=ignore_progress):
    if body.start_port + body.count - 1 > PROXY_PORT_MAX:
        raise HTTPException(422, f"Port range exceeds configured maximum {PROXY_PORT_MAX}")
    upstreams = [validate_upstream_proxy(line) for line in (body.upstream_proxy or "").splitlines() if line.strip()]
    if upstreams and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "SOCKS5 upstream routing is supported only with the MASQUE/usque tunnel")
    if body.force_masque_quic and TUNNEL_PROTOCOL != "masque":
        raise HTTPException(400, "Force QUIC requires the MASQUE/usque tunnel")
    def create(index, target, report_stage):
        row = create_one(CreateProxy(
            **target,
            ipv6=body.ipv6,
            endpoint=body.endpoint,
            warp_license=body.warp_license,
            upstream_proxy=upstreams[index % len(upstreams)] if upstreams else None,
            force_masque_quic=body.force_masque_quic,
        ), report=report_stage)
        result = {"id": row["id"]}
        if host is not None:
            result = {**public_proxy(row, host), "protocol": TUNNEL_PROTOCOL, "warp_plus_bound": bool(row["warp_license"])}
        return {**result, "status": "running"}

    targets = [{"name": f"{body.name_prefix}-{index + 1}", "port": body.start_port + index} for index in range(body.count)]
    results = run_proxy_batch(targets, create, report, success_message="Đã tạo")
    failed = sum(result["status"] == "error" for result in results)
    return {"created": len(results) - failed, "failed": failed, "results": results}


@app.post("/api/proxies/create/stream")
def create_proxy_stream(body: CreateProxy):
    def operation(report):
        report(f"{body.name} · cổng {body.port} — Bắt đầu", completed=0, total=1)
        row = create_one(body, report=report)
        report(f"{row['name']} · cổng {row['port']} — Đã tạo", level="success", completed=1, total=1)
        return {"created": 1, "failed": 0}

    return stream_operation(operation)


@app.post("/api/proxies/bulk/stream")
def bulk_create_stream(body: BulkCreate):
    return stream_operation(lambda report: create_many(body, report=report))


@app.post("/api/proxies/bulk/edit")
def bulk_edit(body: BulkEdit):
    upstreams = [validate_upstream_proxy(line) for line in (body.upstream_proxy or "").splitlines() if line.strip()]
    prefix = (body.name_prefix or "").strip()
    if body.clear_upstream_proxy and upstreams:
        raise HTTPException(422, "Chọn thay hoặc xóa SOCKS5 upstream cho cả nhóm")
    if body.clear_warp_license and (body.warp_license or "").strip():
        raise HTTPException(422, "Chọn thay hoặc xóa WARP+ license cho cả nhóm")
    if TUNNEL_PROTOCOL != "masque" and (upstreams or body.warp_license or body.force_masque_quic):
        raise HTTPException(400, "Cấu hình này yêu cầu tunnel MASQUE/usque")
    if not any((prefix, upstreams, body.clear_upstream_proxy, body.warp_license, body.clear_warp_license,
                body.ipv6 is not None, body.force_masque_quic is not None)):
        raise HTTPException(422, "Chọn ít nhất một mục để cập nhật")

    def operation(report):
        def update(index, target, report_stage):
            upstream = upstreams[index % len(upstreams)] if upstreams else None
            changes = body.model_copy(update={"upstream_proxy": upstream})
            row = update_proxy(target["id"], changes, name=f"{prefix}-{index + 1}" if prefix else None, report=report_stage)
            return {"name": row["name"], "port": row["port"], "status": "updated"}

        targets = sorted(proxy_targets(body.ids), key=lambda target: target.get("port", PROXY_PORT_MAX + 1))
        results = run_proxy_batch(targets, update, report)
        failed_ids = [result["id"] for result in results if result["status"] == "error"]
        return {"updated": len(results) - len(failed_ids), "failed": len(failed_ids), "failed_ids": failed_ids}

    return stream_operation(operation)


def proxy_targets(ids):
    with db() as conn:
        rows = {row["id"]: dict(row) for row in conn.execute("SELECT id, name, port FROM proxies")}
    return [rows.get(proxy_id, {"id": proxy_id}) for proxy_id in dict.fromkeys(ids)]


def stream_bulk_reset(body, reset):
    def operation(report):
        def run(_index, target, report_stage):
            result = reset(target["id"], report=report_stage)
            if result.get("ipv4_changed"):
                result["message"] = f"IPv4 {result['previous_ipv4']} → {result['ipv4']}"
            elif result.get("ipv4"):
                result["message"] = f"Identity mới hoạt động · IPv4 {result['ipv4']}"
            return result

        results = run_proxy_batch(proxy_targets(body.ids), run, report)
        failed_ids = [result["id"] for result in results if result["status"] == "error"]
        return {"succeeded": len(results) - len(failed_ids), "failed": len(failed_ids), "failed_ids": failed_ids, "results": results}

    return stream_operation(operation)


@app.post("/api/proxies/bulk/reconnect")
def bulk_reconnect(body: ProxySelection):
    return stream_bulk_reset(body, reconnect_one)


@app.post("/api/proxies/bulk/reset-keys")
def bulk_reset_keys(body: ProxySelection):
    return stream_bulk_reset(body, reset_one)


@app.post("/api/proxies/{proxy_id}/rotate")
@serialize_proxy_changes
def rotate(proxy_id: str):
    if TUNNEL_PROTOCOL == "masque":
        raise HTTPException(400, "Endpoint rotation is only available with the WireGuard tunnel protocol")
    if not ENDPOINTS:
        raise HTTPException(400, "No WARP endpoints configured")
    with db() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Proxy not found")
        offset = ENDPOINTS.index(row["endpoint"]) if row["endpoint"] in ENDPOINTS else -1
        endpoint = ENDPOINTS[(offset + 1) % len(ENDPOINTS)]
    remove_proxy_containers(proxy_id)
    start_proxy_containers({**dict(row), "endpoint": endpoint}, bool(row["ipv6"]))
    with db() as conn:
        conn.execute("UPDATE proxies SET endpoint=? WHERE id=?", (endpoint, proxy_id))
    return {"id": proxy_id, "endpoint": endpoint, "status": "restarted"}


@app.post("/api/proxies/{proxy_id}/reset-keys")
def reset_keys(proxy_id: str):
    return reset_one(proxy_id)


@serialize_proxy_changes
def reset_one(proxy_id, *, report=ignore_progress):
    with db() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Proxy not found")
    previous_proxy = dict(row)
    old_volume = previous_proxy["volume"] or f"{proxy_id}-data"
    new_volume = f"{proxy_id}-keys-{secrets.token_hex(4)}"
    proxy = {**previous_proxy, "volume": new_volume}
    set_proxy_operation(proxy_id, "resetting", "Registering fresh WARP identity")
    old_ipv4 = None
    report("Kiểm tra IPv4 trước khi đăng ký identity mới")
    try:
        previous = subprocess.run(["curl", "-fsS", "--max-time", "5", "--socks5-hostname", f"host.docker.internal:{proxy['port']}", "-U", f"{proxy['username']}:{proxy['password']}", "https://api.ipify.org"], check=True, capture_output=True, text=True, timeout=7)
        old_ipv4 = str(ipaddress.ip_address(previous.stdout.strip()))
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        pass
    try:
        report("Tạo volume cho identity WARP mới")
        remove_proxy_containers(proxy_id)
        docker("volume", "create", new_volume)
        start_proxy_containers(proxy, bool(proxy["ipv6"]), report=report)
        if proxy["warp_license"]:
            apply_warp_license(proxy_id, proxy["warp_license"], proxy, report=report)
        report("Chờ tunnel mới có IPv4 egress")
        deadline = time.monotonic() + 120
        new_ipv4 = None
        while time.monotonic() < deadline:
            state = docker("inspect", "-f", "{{.State.Status}}", proxy_id, check=False).stdout.strip()
            if state == "running":
                try:
                    probe = subprocess.run(["curl", "-fsS", "--max-time", "8", "--socks5-hostname", f"host.docker.internal:{proxy['port']}", "-U", f"{proxy['username']}:{proxy['password']}", "https://api.ipify.org"], check=True, capture_output=True, text=True, timeout=10)
                    new_ipv4 = str(ipaddress.ip_address(probe.stdout.strip()))
                    break
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
                    pass
            if state in {"exited", "dead"}:
                logs = docker("logs", "--tail", "30", proxy_id, check=False).stderr.strip()
                if not logs:
                    logs = docker("logs", "--tail", "30", proxy_id, check=False).stdout.strip()
                raise HTTPException(502, f"New tunnel stopped during startup: {logs[-1200:] or state}")
            time.sleep(2)
        else:
            raise HTTPException(504, "New tunnel did not provide working IPv4 egress within 120 seconds")
        with db() as conn:
            conn.execute("UPDATE proxies SET volume=? WHERE id=?", (new_volume, proxy_id))
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else "Lỗi máy chủ. Xem log của panel để biết chi tiết."
        report("Khôi phục tunnel với identity trước đó")
        try:
            remove_proxy_containers(proxy_id)
            start_proxy_containers(previous_proxy, bool(proxy["ipv6"]), report=report)
            if proxy["warp_license"]:
                apply_warp_license(proxy_id, proxy["warp_license"], previous_proxy, report=report)
        except Exception:
            logger.exception("Failed restoring %s on old key volume", proxy_id)
            set_proxy_operation(proxy_id, "error", "Deep Reset failed and the previous container could not be restored")
            raise HTTPException(502, f"Deep Reset failed and the previous container could not be restored. {detail}") from exc
        finally:
            remove_reset_volume(new_volume)
        set_proxy_operation(proxy_id, "error", str(detail))
        if isinstance(exc, HTTPException):
            raise HTTPException(exc.status_code, f"Could not reset keys; previous keys were retained. {detail}") from exc
        raise
    remove_reset_volume(old_volume)
    set_proxy_operation(proxy_id, "live", "New identity registered; tunnel container is running")
    return {"id": proxy_id, "status": "restarted", "protocol": TUNNEL_PROTOCOL, "previous_ipv4": old_ipv4, "ipv4": new_ipv4, "ipv4_changed": old_ipv4 is not None and old_ipv4 != new_ipv4, "message": "New tunnel keys registered and IPv4 egress verified"}


def remove_reset_volume(volume):
    try:
        docker("volume", "rm", volume, check=False)
    except HTTPException:
        logger.exception("Could not remove unused reset volume %s", volume)


@app.post("/api/proxies/{proxy_id}/reconnect")
def reconnect_proxy(proxy_id: str):
    return reconnect_one(proxy_id)


@serialize_proxy_changes
def reconnect_one(proxy_id, *, report=ignore_progress):
    with db() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Proxy not found")
    set_proxy_operation(proxy_id, "reconnecting", "Disconnecting and reconnecting with existing identity")
    try:
        report("Kết nối lại với identity hiện tại")
        if row["upstream_proxy"]:
            remove_proxy_containers(proxy_id)
            start_proxy_containers(dict(row), bool(row["ipv6"]), report=report)
        else:
            docker("restart", proxy_id)
        state = docker("inspect", "-f", "{{.State.Status}}", proxy_id, check=False).stdout.strip()
        if state != "running":
            raise HTTPException(502, f"Proxy did not return to running state: {state or 'unknown'}")
        report("Kiểm tra egress qua proxy")
        egress = wait_for_proxy_egress(row)
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else "Lỗi máy chủ. Xem log của panel để biết chi tiết."
        set_proxy_operation(proxy_id, "error", str(detail))
        raise
    set_proxy_operation(proxy_id, "live", "Reconnected using existing WARP identity")
    return {"id": proxy_id, "status": "reconnected", "protocol": TUNNEL_PROTOCOL, "egress": egress, "message": "Client reconnected; existing identity retained and egress verified"}


def set_proxy_operation(proxy_id, state, message=""):
    with PROXY_OPERATIONS_LOCK:
        PROXY_OPERATIONS[proxy_id] = {"state": state, "message": message, "updated_at": time.time()}


@app.get("/api/proxies/status")
def proxy_status():
    with db() as conn:
        rows = conn.execute("SELECT id FROM proxies").fetchall()
    result = {}
    with PROXY_OPERATIONS_LOCK:
        operations = dict(PROXY_OPERATIONS)
    for row in rows:
        proxy_id = row["id"]
        operation = operations.get(proxy_id)
        if operation and operation["state"] in {"restarting", "resetting", "reconnecting", "checking", "rotating", "deleting"}:
            state = operation["state"]
        else:
            inspect = docker("inspect", "-f", "{{.State.Status}}", proxy_id, check=False)
            state = "live" if inspect.stdout.strip() == "running" else inspect.stdout.strip() or "offline"
            if operation and operation["state"] == "error":
                state = "error"
        result[proxy_id] = {"state": state, "message": operation["message"] if operation else ""}
    return result


@app.delete("/api/proxies/{proxy_id}", status_code=204)
@serialize_proxy_changes
def delete_proxy(proxy_id: str):
    with db() as conn:
        row = conn.execute("SELECT volume FROM proxies WHERE id=?", (proxy_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Proxy not found")
        conn.execute("DELETE FROM proxies WHERE id=?", (proxy_id,))
    remove_proxy_containers(proxy_id)
    docker("volume", "rm", (row["volume"] if row and row["volume"] else f"{proxy_id}-data"), check=False)


@app.post("/api/proxies/{proxy_id}/check")
def check_proxy(proxy_id: str):
    with db() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Proxy not found")
    set_proxy_operation(proxy_id, "checking", "Checking IPv4 and IPv6 egress")
    result = {"id": proxy_id, "ipv4": None, "ipv6": None, "region": None, "errors": {}}
    for version in (4, 6):
        address, error = probe_socks_egress(row, version)
        result[f"ipv{version}"] = address
        if error:
            result["errors"][f"ipv{version}"] = error
        if version == 4 and address:
            try:
                with urllib.request.urlopen(f"https://ipapi.co/{address}/json/", timeout=8) as geo:
                    location = json.loads(geo.read())
                result["region"] = ", ".join(filter(None, [location.get("city"), location.get("country_name"), location.get("org")]))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                result["region"] = None
    result["ok"] = bool(result["ipv4"] or result["ipv6"])
    if not result["ok"]:
        result["detail"] = "; ".join(f"IPv{version}: {message}" for version, message in result["errors"].items()) or "Neither IPv4 nor IPv6 egress succeeded"
        set_proxy_operation(proxy_id, "error", result["detail"])
    else:
        set_proxy_operation(proxy_id, "live", "Egress check passed")
    return result

