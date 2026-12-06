import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import subprocess
import urllib.request
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DATA = Path(os.getenv("DATA_DIR", "/data"))
DB = DATA / "proxies.sqlite3"
IMAGE = os.getenv("MICROWARP_IMAGE", "ghcr.io/ccbkkb/microwarp:latest")
ENDPOINTS = [x.strip() for x in os.getenv("WARP_ENDPOINTS", "162.159.192.1:2408,162.159.193.1:2408,188.114.96.1:2408,188.114.97.1:2408").split(",") if x.strip()]
PROXY_PORT_MIN = int(os.getenv("PROXY_PORT_MIN", "1024"))
PROXY_PORT_MAX = int(os.getenv("PROXY_PORT_MAX", "65535"))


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
    DATA.mkdir(parents=True, exist_ok=True)
    if not Path("/var/run/docker.sock").exists():
        logger.error("Docker socket is not mounted at /var/run/docker.sock")
    try:
        docker("version", "--format", "{{.Client.Version}}/{{.Server.Version}}")
    except HTTPException as exc:
        logger.error("Docker is unavailable during startup: %s", exc.detail)
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS proxies (id TEXT PRIMARY KEY, name TEXT NOT NULL, port INTEGER UNIQUE NOT NULL, username TEXT NOT NULL, password TEXT NOT NULL, endpoint TEXT NOT NULL, ipv6 INTEGER NOT NULL DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(proxies)")}
        if "ipv6" not in columns:
            conn.execute("ALTER TABLE proxies ADD COLUMN ipv6 INTEGER NOT NULL DEFAULT 1")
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


def container_args(row, ipv6=True):
    args = ["run", "-d", "--name", row["id"], "--restart", "unless-stopped", "--cap-add", "NET_ADMIN", "--cap-add", "SYS_MODULE", "--sysctl", "net.ipv4.conf.all.src_valid_mark=1", "--sysctl", "net.ipv6.conf.all.disable_ipv6=0", "--sysctl", "net.ipv6.conf.default.disable_ipv6=0", "--sysctl", "net.ipv6.conf.all.forwarding=1", "-p", f"0.0.0.0:{row['port']}:1080"]
    if ipv6:
        args.extend(["-p", f"[::]:{row['port']}:1080"])
    args.extend(["-v", f"{row['id']}-data:/etc/wireguard", "-e", f"SOCKS_USER={row['username']}", "-e", f"SOCKS_PASS={row['password']}", "-e", f"ENABLE_IPV6={'1' if ipv6 else '0'}", "-e", f"ENDPOINT_IP={row['endpoint']}", IMAGE])
    return args


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/api/config")
def config():
    return ENDPOINTS


@app.get("/api/proxies")
def list_proxies():
    with db() as conn:
        rows = conn.execute("SELECT * FROM proxies ORDER BY created_at DESC").fetchall()
    result = []
    for row in rows:
        try:
            inspect = docker("inspect", "-f", "{{.State.Status}}", row["id"], check=False)
            status = inspect.stdout.strip() or "not-found"
        except HTTPException as exc:
            result.append({**dict(row), "status": "docker-unavailable", "error": exc.detail, "connect": f"socks5://{row['username']}:{row['password']}@YOUR_SERVER_IP:{row['port']}"})
            continue
        result.append({**dict(row), "status": status, "connect": f"socks5://{row['username']}:{row['password']}@YOUR_SERVER_IP:{row['port']}"})
    return result


@app.post("/api/proxies", status_code=201)
def create_proxy(body: CreateProxy):
    endpoint = body.endpoint or (ENDPOINTS[0] if ENDPOINTS else "")
    if not endpoint:
        raise HTTPException(400, "Configure at least one WARP_ENDPOINTS value")
    try:
        host, port = endpoint.rsplit(":", 1)
        ipaddress.ip_address(host.strip("[]"))
        if not 1 <= int(port) <= 65535:
            raise ValueError()
    except ValueError as exc:
        raise HTTPException(400, "Endpoint must be an IP address and port, for example 162.159.192.1:2408") from exc
    row = {"id": "warp-" + secrets.token_hex(5), "name": body.name, "port": body.port, "username": body.username or secrets.token_urlsafe(8), "password": body.password or secrets.token_urlsafe(18), "endpoint": endpoint, "ipv6": int(body.ipv6)}
    with db() as conn:
        if conn.execute("SELECT 1 FROM proxies WHERE port=?", (body.port,)).fetchone():
            raise HTTPException(409, "Port is already assigned")
        conn.execute("INSERT INTO proxies(id,name,port,username,password,endpoint,ipv6) VALUES (:id,:name,:port,:username,:password,:endpoint,:ipv6)", row)
    try:
        docker(*container_args(row, body.ipv6))
    except HTTPException:
        with db() as conn:
            conn.execute("DELETE FROM proxies WHERE id=?", (row["id"],))
        raise
    return {**row, "status": "running", "connect": f"socks5://{row['username']}:{row['password']}@YOUR_SERVER_IP:{row['port']}"}


@app.post("/api/proxies/{proxy_id}/rotate")
def rotate(proxy_id: str):
    if not ENDPOINTS:
        raise HTTPException(400, "No WARP endpoints configured")
    with db() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Proxy not found")
        offset = ENDPOINTS.index(row["endpoint"]) if row["endpoint"] in ENDPOINTS else -1
        endpoint = ENDPOINTS[(offset + 1) % len(ENDPOINTS)]
    docker("rm", "-f", proxy_id, check=False)
    docker(*container_args({**dict(row), "endpoint": endpoint}, bool(row["ipv6"])))
    with db() as conn:
        conn.execute("UPDATE proxies SET endpoint=? WHERE id=?", (endpoint, proxy_id))
    return {"id": proxy_id, "endpoint": endpoint, "status": "restarted"}


@app.delete("/api/proxies/{proxy_id}", status_code=204)
def delete_proxy(proxy_id: str):
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM proxies WHERE id=?", (proxy_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Proxy not found")
        conn.execute("DELETE FROM proxies WHERE id=?", (proxy_id,))
    docker("rm", "-f", proxy_id, check=False)
    docker("volume", "rm", f"{proxy_id}-data", check=False)


@app.post("/api/proxies/{proxy_id}/check")
def check_proxy(proxy_id: str):
    with db() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Proxy not found")
    result = {"id": proxy_id, "ipv4": None, "ipv6": None, "region": None}
    for version, url in ((4, "https://api.ipify.org"), (6, "https://api6.ipify.org")):
        try:
            output = subprocess.run(["curl", "-fsS", "--max-time", "12", "--socks5-hostname", f"host.docker.internal:{row['port']}", "-U", f"{row['username']}:{row['password']}", url], check=True, capture_output=True, text=True, timeout=15)
            address = output.stdout.strip()
            ipaddress.ip_address(address)
            result[f"ipv{version}"] = address
            if version == 4:
                geo = urllib.request.urlopen(f"https://ipapi.co/{address}/json/", timeout=8)
                location = json.loads(geo.read())
                result["region"] = ", ".join(filter(None, [location.get("city"), location.get("country_name"), location.get("org")]))
        except Exception:
            pass
    result["ok"] = bool(result["ipv4"] or result["ipv6"])
    return result

