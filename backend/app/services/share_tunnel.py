"""Share, the free setup: while a share is open, this PC itself is the connection server (share-server/).

Nothing is paid and nothing is rented. While at least one share is open:

1. The connection server (rooms, WebSocket signaling, the share page) runs inside this backend on 127.0.0.1.
2. How the other device reaches it depends on the share's network:
   - "local" (Same Wi-Fi): the same server also listens on this PC's Wi-Fi/Ethernet address (http://192.168.x.y:port)
     while a Same Wi-Fi share is open. The link works at once and needs no internet; nothing goes through Cloudflare.
   - "internet" (Anywhere): `cloudflared` opens a Cloudflare *quick tunnel* to it (no account, no sign-up). That
     gives a random public HTTPS address (https://<random>.trycloudflare.com). The PC only connects out: no port
     is opened on the router.
3. The two devices then build a WebRTC data channel, directly between them. It is always encrypted (DTLS), and
   both ends prove they know the key from the link fragment, bound to the DTLS fingerprints (spec section 13).
   STUN is Cloudflare's (stun.cloudflare.com), for internet rooms only; there is no relay of ours.

On Same Wi-Fi the page itself comes over plain http (browsers only give https to names with a certificate), so the
page does the key check with its own SHA-256/HMAC (rtc.js). The data channel is encrypted either way; a device that
only listens on the Wi-Fi learns nothing. Someone who controls the Wi-Fi could change the page in transit, which is
why the app says "Use Same Wi-Fi on networks you trust" and Anywhere stays https.

What Cloudflare sees (said in the app before sharing is turned on, and on the Privacy page): the other device's IP
address and the page request. Never the key (it is in the URL fragment, which browsers don't send), never file
names, file contents or the code: those only travel inside the encrypted data channel.

When the last share of a kind ends, its listener (Wi-Fi address or tunnel) stops after a short grace (so open pages learn that sharing was
stopped). The public address changes every time, so an old link can never reach this PC again.

Never log the tunnel's address, cloudflared's output, keys or tokens.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import uvicorn

from app.errors import AppError
from app.logging_setup import get_logger

if TYPE_CHECKING:
    from app.config import Config

log = get_logger("share")

STUN_URLS = ["stun:stun.cloudflare.com:3478"]  # Cloudflare only, so one company sees the IP addresses, not two
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
REGISTERED_RE = re.compile(r"Registered tunnel connection", re.IGNORECASE)
TUNNEL_URL_TIMEOUT_S = 40.0     # cloudflared prints its address within this
LINK_READY_TIMEOUT_S = 20 * 60  # a new address can take minutes to appear in DNS (cloudflared issue #1835, Dec 2026)
DNS_POLL_S = 3.0
DOH_URL = "https://cloudflare-dns.com/dns-query"  # asked instead of this PC's resolver, which would cache "no such name"
STOP_GRACE_S = 8.0              # after the last share ended (open pages reconnect after 2 s and learn it ended)
ROOM_TTL_S = 24 * 3600          # rooms live as long as the share (the PC decides when it ends)
EXE = "cloudflared.exe" if os.name == "nt" else "cloudflared"


def find_cloudflared(cfg: "Config") -> Path | None:
    """SS_CLOUDFLARED, next to the backend (the installer puts it there), the data folder's tools/, or PATH."""
    from app.config import backend_root

    candidates: list[Path] = []
    if cfg.cloudflared_path:
        candidates.append(Path(cfg.cloudflared_path))
    root = backend_root()
    candidates += [root / EXE, root / "bin" / EXE, cfg.data_dir / "tools" / EXE]
    found = shutil.which("cloudflared")
    if found:
        candidates.append(Path(found))
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


# Interfaces that are not the Wi-Fi/Ethernet the other device is on.
VIRTUAL_ADAPTERS = ("vethernet", "virtualbox", "vmware", "wsl", "docker", "hyper-v", "loopback", "bluetooth")
PRIVATE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")


def lan_host() -> str | None:
    """This PC's private IPv4 address on the Wi-Fi/Ethernet: the one of the interface with the default route, else
    the first one on an interface that is up (virtual adapters skipped). None when it has no such address."""
    import ipaddress

    import psutil

    nets = [ipaddress.ip_network(n) for n in PRIVATE_NETS]
    try:
        stats = psutil.net_if_stats()
        all_addrs = psutil.net_if_addrs()
    except (OSError, RuntimeError):
        return None
    found: list[str] = []
    for name, addrs in all_addrs.items():
        st = stats.get(name)
        if any(v in name.lower() for v in VIRTUAL_ADAPTERS) or st is None or not st.isup:
            continue
        for a in addrs:
            if a.family != socket.AF_INET:
                continue
            try:
                ip = ipaddress.ip_address(a.address)
            except ValueError:
                continue
            if any(ip in n for n in nets) and a.address not in found:
                found.append(a.address)
    try:  # the default-route trick: a UDP "connect" picks the outgoing interface and sends nothing
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        if ip in found:
            return ip
    except OSError:
        pass
    return found[0] if found else None


class _Server(uvicorn.Server):
    """A second uvicorn.Server in the backend's event loop: it leaves the process's signal handlers alone."""

    def capture_signals(self):
        return contextlib.nullcontext()


async def _serve(app, sock: socket.socket, lifespan: str, name: str) -> tuple[_Server, asyncio.Task]:
    """Serve app on the bound socket; waits up to 5 s for it to start, else ANYWHERE_UNAVAILABLE."""
    server = _Server(uvicorn.Config(app, http="h11", ws_max_size=64 * 1024, ws_ping_interval=None, lifespan=lifespan,
                                    limit_concurrency=200, timeout_keep_alive=30, log_config=None, access_log=False,
                                    server_header=False, timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[sock]), name=name)
    for _ in range(100):
        if server.started or task.done():
            break
        await asyncio.sleep(0.05)
    if not server.started:
        server.should_exit = True
        sock.close()
        raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now", details={"reason": "server"})
    return server, task


def import_shareserver():
    """The connection server's package: installed (frozen build) or the repo's share-server/ folder (dev)."""
    try:
        import shareserver  # noqa: F401
    except ImportError:
        root = Path(__file__).resolve().parents[3] / "share-server"
        if (root / "shareserver").is_dir() and str(root) not in sys.path:
            sys.path.insert(0, str(root))
    from shareserver.app import create_app
    from shareserver.config import Settings
    from shareserver.hub import Hub

    return create_app, Settings, Hub


class PcServer:
    """The connection server on 127.0.0.1, plus its Wi-Fi listener (Same Wi-Fi shares) and the Cloudflare quick
    tunnel (Anywhere shares), each only while a share of that kind is open."""

    def __init__(self, cfg: "Config"):
        self.cfg = cfg
        self.token = secrets.token_urlsafe(32)   # only this backend may open rooms (X-SS-Host-Token)
        self.port: int | None = None
        self.public: str | None = None           # https://<random>.trycloudflare.com
        self.settings = None
        self.on_lost: Callable[[], None] | None = None  # the tunnel died while shares were open
        self.keep = False  # sharing is on: the tunnel stays up between shares (one Anywhere address per app run)
        self.on_ready: Callable[[], None] | None = None  # the public address works now (links can be shown)
        self.ready = False
        self._watch: asyncio.Task | None = None
        self._server = None
        self._task: asyncio.Task | None = None
        self._proc: subprocess.Popen | None = None
        self._lock: asyncio.Lock | None = None
        self._stopping = False
        self._stop_task: asyncio.Task | None = None
        self._stop_again = False
        self.needed: Callable[[], set[str]] | None = None  # the networks of the open shares ("local", "internet")
        self.lan_host: str | None = None         # 192.168.x.y while Same Wi-Fi shares are open
        self.lan_port: int | None = None
        self._lan_server = None
        self._lan_task: asyncio.Task | None = None

    # ---- state ----------------------------------------------------------------------------------------------
    @property
    def server_up(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def tunnel_up(self) -> bool:
        return self.public is not None and self._proc is not None and self._proc.poll() is None

    @property
    def lan_up(self) -> bool:
        return self._lan_task is not None and not self._lan_task.done() and self.lan_port is not None

    @property
    def running(self) -> bool:
        """The server and the tunnel run (what an Anywhere share needs)."""
        return self.server_up and self.tunnel_up

    @property
    def lan_url(self) -> str:
        return f"http://{self.lan_host}:{self.lan_port}" if self.lan_up else ""

    @property
    def signal_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}" if self.port else ""

    def available(self) -> dict:
        """{available, reason} without starting anything: is cloudflared there, does the PC have a network?"""
        if find_cloudflared(self.cfg) is None:
            return {"available": False, "reason": "not_installed"}
        return {"available": True, "reason": None}

    # ---- start ----------------------------------------------------------------------------------------------
    async def ensure(self, network: str = "internet") -> None:
        """Start what a share on `network` needs unless it runs: the server, plus the Wi-Fi listener ("local") or the
        tunnel ("internet"). ANYWHERE_UNAVAILABLE when that isn't possible."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._stop_task is not None and not self._stop_task.done():
                self._stop_task.cancel()  # a new share in the grace after the last one: keep everything
                self._stop_task = None
            if not self.server_up:
                await self._stop()
                try:
                    await self._start_server()
                except BaseException:
                    await self._stop()
                    raise
            try:
                if network == "local":
                    if not self.lan_up:
                        await self._stop_lan()
                        await self._start_lan()
                        log.info("share_lan_started")
                elif not self.tunnel_up:
                    await self._stop_tunnel()
                    exe = find_cloudflared(self.cfg)
                    if exe is None:
                        raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now",
                                       details={"reason": "not_installed"})
                    await self._start_tunnel(exe)
                    log.info("share_tunnel_started")
            except BaseException:
                if network == "local":
                    await self._stop_lan()
                else:
                    await self._stop_tunnel()
                if not self.lan_up and not self.tunnel_up:
                    await self._stop()
                raise

    async def _start_server(self) -> None:
        from app.config import app_dir

        create_app, Settings, Hub = import_shareserver()
        s = Settings(page_dir=app_dir() / "share_page", trust_cf=True, stun_urls=list(STUN_URLS),
                     host_token=self.token, room_ttl_max_s=ROOM_TTL_S)
        self.settings = s
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 0))  # never on the network: only cloudflared (and this backend) connect to it
        self._server, self._task = await _serve(create_app(s, Hub(s)), sock, "on", "share-pc-server")
        self.port = int(sock.getsockname()[1])

    async def _start_lan(self) -> None:
        """The same app (same rooms) on this PC's Wi-Fi address, for Same Wi-Fi shares. No lifespan: the loopback
        server owns the hub's sweeper and shutdown."""
        host = lan_host()
        if not host:
            raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now", details={"reason": "no_network"})
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((host, 0))
        except OSError as e:
            sock.close()
            raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now",
                           details={"reason": "no_network"}) from e
        port = int(sock.getsockname()[1])
        self._lan_server, self._lan_task = await _serve(self._server.config.app, sock, "off", "share-pc-lan")
        self.lan_host, self.lan_port = host, port
        self.settings.lan_origins = [f"{host}:{port}"]

    def command(self, exe: Path) -> list[str]:
        """A quick tunnel (no account) to the local server. --no-autoupdate: it never downloads anything itself."""
        return [str(exe), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"]

    async def _start_tunnel(self, exe: Path) -> None:
        found_url: dict[str, str] = {}
        registered = threading.Event()
        got_url = threading.Event()
        loop = asyncio.get_running_loop()
        args = self.command(exe)
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, **kwargs)
        except OSError as e:
            raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now",
                           details={"reason": "not_installed"}) from e
        self._proc = proc
        self._stopping = False

        def read():
            """Drain cloudflared's output (never stored or logged): find the address, then wait for the end."""
            assert proc.stderr is not None
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace")
                if not got_url.is_set():
                    m = URL_RE.search(line)
                    if m:
                        found_url["url"] = m.group(0)
                        got_url.set()
                if REGISTERED_RE.search(line):
                    registered.set()
            got_url.set()
            registered.set()
            if proc is self._proc and not self._stopping:
                log.warning("share_tunnel_lost")
                try:
                    loop.call_soon_threadsafe(self._lost)
                except RuntimeError:
                    pass

        threading.Thread(target=read, name="share-tunnel-output", daemon=True).start()
        if not await asyncio.to_thread(got_url.wait, TUNNEL_URL_TIMEOUT_S) or "url" not in found_url:
            raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now",
                           details={"reason": "no_internet" if not has_route() else "tunnel_failed"})
        if not await asyncio.to_thread(registered.wait, TUNNEL_URL_TIMEOUT_S) or proc.poll() is not None:
            raise AppError("ANYWHERE_UNAVAILABLE", "Sharing isn't available right now",
                           details={"reason": "tunnel_failed"})
        url = found_url["url"]
        host = url.split("://", 1)[1]
        self.settings.public_host = host
        self.public = url
        self.ready = False
        # Shares open now; their links are shown once the address resolves (a link opened too early would be
        # remembered as "no such name" by the other device's DNS for a minute)
        self._watch = asyncio.create_task(self._wait_ready(proc, host), name="share-tunnel-dns")

    async def _wait_ready(self, proc: subprocess.Popen, host: str) -> None:
        deadline = time.monotonic() + LINK_READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if proc is not self._proc or proc.poll() is not None:
                return
            if await self._resolves(host):
                if proc is self._proc:
                    self.ready = True
                    log.info("share_tunnel_ready")
                    if self.on_ready is not None:
                        self.on_ready()
                return
            await asyncio.sleep(DNS_POLL_S)
        if proc is self._proc:
            log.warning("share_tunnel_never_ready")
            self._lost()  # the shares end with "anywhere_down"; the next share starts a new tunnel

    async def _resolves(self, host: str) -> bool:
        """Does Cloudflare's DNS know the new address yet? (DNS over HTTPS: this PC's resolver isn't asked.)"""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(DOH_URL, params={"name": host, "type": "A"},
                                     headers={"accept": "application/dns-json"})
            data = r.json()
            return r.status_code == 200 and data.get("Status") == 0 and bool(data.get("Answer"))
        except Exception:
            return False

    def _lost(self) -> None:
        self.public = None
        self.ready = False
        if self.on_lost is not None:
            self.on_lost()

    # ---- stop -----------------------------------------------------------------------------------------------
    def stop_later(self) -> None:
        """A share ended: after STOP_GRACE_S, stop what no open share needs anymore (the Wi-Fi listener, the tunnel,
        or everything), unless a new share starts meanwhile."""
        self._stop_again = True  # a running check looks again after it (another share may have ended meanwhile)
        if self._stop_task is not None and not self._stop_task.done():
            return

        async def later():
            while self._stop_again:
                self._stop_again = False
                await asyncio.sleep(STOP_GRACE_S)
                if self._lock is None:
                    self._lock = asyncio.Lock()
                async with self._lock:
                    need = self.needed() if self.needed is not None else set()
                    if self.keep:
                        need = need | {"internet"}
                    if not need:
                        await self._stop()
                        continue
                    if "local" not in need:
                        await self._stop_lan()
                    if "internet" not in need:
                        await self._stop_tunnel()

        self._stop_task = asyncio.create_task(later(), name="share-tunnel-stop")

    async def aclose(self) -> None:
        if self._stop_task is not None:
            self._stop_task.cancel()
        await self._stop()

    async def _stop(self) -> None:
        """Everything: the tunnel, the Wi-Fi listener and the server."""
        await self._stop_tunnel()
        await self._stop_lan()
        server, task = self._server, self._task
        self._server = self._task = None
        self.port = None
        await _stop_server(server, task)

    async def _stop_tunnel(self) -> None:
        self._stopping = True
        proc, self._proc = self._proc, None
        was = self.public is not None or proc is not None
        self.public = None
        self.ready = False
        if self.settings is not None:
            self.settings.public_host = ""
        watch, self._watch = self._watch, None
        if watch is not None and watch is not asyncio.current_task():
            watch.cancel()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if was:
            log.info("share_tunnel_stopped")

    async def _stop_lan(self) -> None:
        server, task = self._lan_server, self._lan_task
        self._lan_server = self._lan_task = None
        was = self.lan_port is not None
        self.lan_host = self.lan_port = None
        if self.settings is not None:
            self.settings.lan_origins = []
        await _stop_server(server, task)
        if was:
            log.info("share_lan_stopped")


async def _stop_server(server, task) -> None:
    if server is None:
        return
    server.should_exit = True
    if task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5)
        except (asyncio.TimeoutError, Exception):
            server.force_exit = True


def has_route() -> bool:
    """Whether the PC has any route to the internet (a UDP "connect" sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1: never contacted
        return True
    except OSError:
        return False
