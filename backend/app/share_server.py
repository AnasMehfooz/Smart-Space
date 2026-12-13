"""The LAN share server (BE-70): what a phone or another PC on the same Wi-Fi talks to.

A second, tiny FastAPI app, served by its own uvicorn.Server in the backend's event loop, on 0.0.0.0:<share port>,
only while a Same Wi-Fi share is open (ShareService starts and stops it). It has no token middleware and no CORS,
and none of the /api/v1 routes: everything is under /s/{slug}, unlocked by the 6-digit code or the QR key, and
every byte needs Allow on the PC first.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import mimetypes
import re
import zlib
from email.utils import formatdate
from typing import TYPE_CHECKING, Any

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse

from starlette.concurrency import run_in_threadpool

from app.config import app_dir
from app.errors import AppError, install_error_handlers

if TYPE_CHECKING:
    from app.services.share import Peer, ShareService, ShareSession

COOKIE = "ss_peer"
JSON_LIMIT = 256 * 1024
CHUNK_LIMIT = 4 * 1024 * 1024 + 64 * 1024   # a 4 MB chunk + a little
PAGE_DIR = "share_page"
PAGE_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
SECURITY_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", PAGE_CSP.encode()),
]
FIRST_REQUEST_TIMEOUT_S = 10.0   # a connection must send a whole request head within this
MAX_CONNECTIONS_PER_IP = 16      # a browser opens ~6 per host; more from one device is abuse
STATIC = {"share.js": "text/javascript; charset=utf-8", "share.css": "text/css; charset=utf-8"}


class ShareH11Protocol(H11Protocol):
    """uvicorn's h11 protocol with two limits it doesn't have, so one device on the Wi-Fi can't fill the share
    server's 64 connections with idle sockets (slowloris): a new connection has 10 s to send its first request head,
    and one IP may hold at most 16 connections. Slow uploads are not affected (the head has arrived by then)."""

    _per_ip: dict[str, int] = {}

    def connection_made(self, transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        self._ip = self.client[0] if self.client else ""
        self._first_timer = None
        n = self._per_ip.get(self._ip, 0) + 1
        self._per_ip[self._ip] = n
        if n > MAX_CONNECTIONS_PER_IP:
            transport.close()
            return
        self._first_timer = self.loop.call_later(FIRST_REQUEST_TIMEOUT_S, self._no_request)

    def _no_request(self) -> None:
        self._first_timer = None
        if self.cycle is None and not self.transport.is_closing():
            self.transport.close()

    def connection_lost(self, exc: Exception | None) -> None:
        if getattr(self, "_first_timer", None) is not None:
            self._first_timer.cancel()
            self._first_timer = None
        ip = getattr(self, "_ip", None)
        if ip is not None:
            n = self._per_ip.get(ip, 1) - 1
            if n > 0:
                self._per_ip[ip] = n
            else:
                self._per_ip.pop(ip, None)
            self._ip = None
        super().connection_lost(exc)


class ShareServer(uvicorn.Server):
    """uvicorn.Server that leaves the process's signal handlers to the main server."""

    def __init__(self, app: FastAPI):
        super().__init__(uvicorn.Config(app, http=ShareH11Protocol, log_config=None, access_log=False,
                                        lifespan="off", server_header=False, timeout_graceful_shutdown=1,
                                        limit_concurrency=64, timeout_keep_alive=10))

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _host_ok(host: str) -> bool:
    """Links are always http://<IPv4>:<port>/s/...; a request for another host name (DNS rebinding) is refused."""
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).version == 4
    except ValueError:
        return False


class ShareHeadersMiddleware:
    """Security headers on every response; unknown Host header -> 404."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        host = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"host"), "")
        if not _host_ok(host):
            resp = PlainTextResponse("Not found", status_code=404)
            return await resp(scope, receive, self._wrap(send))
        await self.app(scope, receive, self._wrap(send))

    @staticmethod
    def _wrap(send):
        async def _send(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() not in {h for h, _ in SECURITY_HEADERS}]
                message["headers"] = headers + SECURITY_HEADERS
            await send(message)

        return _send


# ---- helpers ------------------------------------------------------------------------------------------------
def device_label(user_agent: str | None) -> str:
    """"Pixel 8", "iPhone", "Windows PC"... from the User-Agent (shown on the PC as "Pixel 8 wants to...")."""
    ua = user_agent or ""
    label = "Browser"
    if "iPhone" in ua:
        label = "iPhone"
    elif "iPad" in ua:
        label = "iPad"
    elif "Android" in ua:
        label = "Android phone"
        m = re.search(r"Android [\d.]+; (?:[a-z]{2}[-_][A-Za-z]{2}; )?([^;)]+?)(?: Build/[^;)]*)?\)", ua)
        if m and m.group(1).strip() not in ("K", "wv", "Mobile", "Tablet"):
            label = m.group(1).strip()
    elif "Windows" in ua:
        label = "Windows PC"
    elif "CrOS" in ua:
        label = "Chromebook"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        label = "Mac"
    elif "Linux" in ua:
        label = "Linux PC"
    label = "".join(ch for ch in label if ch.isprintable())[:40].strip()
    return label or "Browser"


async def read_body(request: Request, limit: int) -> bytes:
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > limit:
                raise AppError("PAYLOAD_TOO_LARGE", "Request body is too large", details={"limit": limit})
        except ValueError:
            raise AppError("VALIDATION_ERROR", "Bad Content-Length") from None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise AppError("PAYLOAD_TOO_LARGE", "Request body is too large", details={"limit": limit})
    return bytes(buf)


async def read_json(request: Request, limit: int = JSON_LIMIT) -> dict[str, Any]:
    """JSON bodies only (a cross-site form or text/plain post can't reach these routes), at most 256 KB."""
    if not request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json":
        raise AppError("VALIDATION_ERROR", "Send JSON (Content-Type: application/json)", status=415)
    raw = await read_body(request, limit)
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise AppError("VALIDATION_ERROR", "Body is not valid JSON") from None
    if not isinstance(body, dict):
        raise AppError("VALIDATION_ERROR", "Body must be a JSON object")
    return body


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def create_share_app(svc: "ShareService") -> FastAPI:
    app = FastAPI(title="SMART SPACE share server", docs_url=None, redoc_url=None, openapi_url=None)
    install_error_handlers(app)
    app.add_middleware(ShareHeadersMiddleware)
    page_dir = app_dir() / PAGE_DIR

    def require_peer(sess: "ShareSession", request: Request, allowed: bool = False) -> "Peer":
        peer = svc.peer_for(sess, request.cookies.get(COOKIE))
        if peer is None or peer.status == "denied" or (allowed and peer.status != "allowed"):
            raise AppError("NOT_ALLOWED_YET", "Wait until the PC allows this device")
        return peer

    # ---- the page ---------------------------------------------------------------------------------------
    @app.get("/s/{slug}", include_in_schema=False)
    def page(slug: str):
        try:
            svc.by_slug(slug)
            status = 200
        except AppError as e:
            if e.code == "NOT_FOUND":
                return PlainTextResponse("Not found", status_code=404)
            status = e.status  # 410 expired / 423 locked: the page shows the matching screen
        html = (page_dir / "index.html").read_text(encoding="utf-8").replace("{{SLUG}}", slug)
        return HTMLResponse(html, status_code=status)

    def asset(slug: str, name: str) -> Response:
        try:
            svc.by_slug(slug)
        except AppError as e:
            if e.code == "NOT_FOUND":
                return PlainTextResponse("Not found", status_code=404)
        return Response((page_dir / name).read_bytes(), media_type=STATIC[name])

    @app.get("/s/{slug}/share.js", include_in_schema=False)
    def share_js(slug: str):
        return asset(slug, "share.js")

    @app.get("/s/{slug}/share.css", include_in_schema=False)
    def share_css(slug: str):
        return asset(slug, "share.css")

    # ---- unlocking --------------------------------------------------------------------------------------
    @app.post("/s/{slug}/auth")
    async def auth(slug: str, request: Request):
        import asyncio

        sess = svc.by_slug(slug)
        ip = _ip(request)
        wait = svc.ip_wait(ip)
        if wait:
            await asyncio.sleep(wait)
        peer = svc.peer_for(sess, request.cookies.get(COOKIE))
        if peer is not None:  # already unlocked on this device (e.g. a page reload)
            return {"peer_status": peer.status, "pc_name": svc.pc_name, "direction": sess.direction}
        body = await read_json(request, 4096)
        code, key = body.get("code"), body.get("key")
        if not isinstance(code, (str, type(None))) or not isinstance(key, (str, type(None))) or not (code or key):
            raise AppError("VALIDATION_ERROR", "Send {code} or {key}")
        if sess.allowed_peer() is not None:
            raise AppError("SHARE_ALREADY_USED", "This link is already used by another device")
        if not svc.check_code(sess, code, key):
            left = svc.wrong_code(sess, ip)
            if svc.wrong_code_delay:
                await asyncio.sleep(svc.wrong_code_delay)
            if left <= 0:
                raise AppError("SHARE_LOCKED", "Too many wrong codes. This link is closed.")
            raise AppError("WRONG_CODE", f"Wrong code, {left} tries left", details={"attempts_left": left})
        peer = svc.add_peer(sess, device_label(request.headers.get("user-agent")), ip)
        resp = JSONResponse({"peer_status": peer.status, "pc_name": svc.pc_name, "direction": sess.direction})
        resp.set_cookie(COOKIE, peer.cookie or "", httponly=True, samesite="strict", path=f"/s/{slug}")
        return resp

    @app.get("/s/{slug}/state")
    def state(slug: str, request: Request):
        sess = svc.by_slug(slug)
        peer = svc.peer_for(sess, request.cookies.get(COOKIE))
        if peer is None:
            raise AppError("NOT_ALLOWED_YET", "Unlock this link first")
        return svc.device_state(sess, peer)

    # ---- receive: offer, then chunked uploads with resume ---------------------------------------------
    @app.post("/s/{slug}/offer")
    async def offer(slug: str, request: Request):
        sess = svc.by_slug(slug)
        peer = require_peer(sess, request)
        body = await read_json(request)
        o = await run_in_threadpool(svc.make_offer, sess, peer, body.get("files"))
        return {"offer_id": o.id, "status": o.status}

    @app.put("/s/{slug}/uploads/{upload_id}")
    async def put_chunk(slug: str, upload_id: str, request: Request, offset: int = Query(ge=0)):
        sess = svc.by_slug(slug)
        peer = require_peer(sess, request, allowed=True)
        up = svc.upload_for(sess, peer, upload_id)
        data = await read_body(request, CHUNK_LIMIT)
        crc = request.headers.get("x-chunk-crc32")
        if crc is not None:
            try:
                ok = int(crc, 16) == zlib.crc32(data)
            except ValueError:
                ok = False
            if not ok:
                raise AppError("VALIDATION_ERROR", "This part of the file arrived damaged; send it again",
                               details={"received": up.received})
        return await run_in_threadpool(svc.write_chunk, sess, peer, up, offset, data)

    @app.get("/s/{slug}/uploads/{upload_id}")
    def upload_status(slug: str, upload_id: str, request: Request):
        sess = svc.by_slug(slug)
        peer = require_peer(sess, request, allowed=True)
        up = svc.upload_for(sess, peer, upload_id)
        return {"received": up.received, "size_bytes": up.size, "status": up.status}

    # ---- send: downloads with resume (Range, ETag, Last-Modified) ---------------------------------------
    @app.api_route("/s/{slug}/files/{index}", methods=["GET", "HEAD"])
    async def download(slug: str, index: int, request: Request):
        sess = svc.by_slug(slug)
        peer = require_peer(sess, request, allowed=True)
        if sess.direction != "send":
            raise AppError("NOT_FOUND", "Not found")
        sf = sess.files.get(index)  # by index from the session's own list, never a path from the request
        if sf is None:
            raise AppError("FILE_NOT_FOUND", "This file is no longer shared")
        path, st = await run_in_threadpool(svc.verify_shared_file, sf)
        size = st.st_size
        etag = f'"{size}-{st.st_mtime_ns}"'
        last_modified = formatdate(st.st_mtime, usegmt=True)
        headers = {
            "accept-ranges": "bytes", "etag": etag, "last-modified": last_modified,
            "content-type": mimetypes.guess_type(sf.name)[0] or "application/octet-stream",
            "content-disposition": content_disposition(sf.name),
        }
        rng = request.headers.get("range")
        if_range = request.headers.get("if-range")
        if rng and if_range and if_range.strip() not in (etag, last_modified):
            rng = None  # the client's partial copy is of another version: send the whole file
        parsed = parse_range(rng, size)
        if parsed == "unsatisfiable":
            return Response(status_code=416, headers={**headers, "content-range": f"bytes */{size}"})
        start, end = parsed if parsed else (0, size - 1)
        status = 206 if parsed else 200
        if parsed:
            headers["content-range"] = f"bytes {start}-{end}/{size}"
        length = max(0, end - start + 1)
        headers["content-length"] = str(length)
        if request.method == "HEAD":
            return Response(status_code=status, headers=headers)
        f = await run_in_threadpool(svc.open_shared, sess, sf, path)
        svc.download_transfer(sess, peer, sf, start)
        if length == 0:  # an empty file
            f.close()
            t = sess.transfers.get(f"send:{peer.id}:{sf.index}")
            if t is not None:
                svc.finish_transfer(sess, t, "done")
            return Response(b"", status_code=status, headers=headers)
        return StreamingResponse(svc.iter_file(sess, peer, f, sf, start, end), status_code=status, headers=headers)

    return app


def parse_range(header: str | None, size: int) -> tuple[int, int] | str | None:
    """One "bytes=a-b" / "bytes=a-" / "bytes=-n" range -> (start, end) inclusive; None = send the whole file (no or
    an unsupported header, e.g. several ranges); "unsatisfiable" -> 416."""
    if not header or not header.strip().lower().startswith("bytes="):
        return None
    spec = header.strip()[6:].strip()
    if "," in spec:
        return None
    first, sep, last = spec.partition("-")
    if not sep:
        return None
    try:
        if first.strip() == "":
            n = int(last)
            if n <= 0:
                return "unsatisfiable"
            start, end = max(0, size - n), size - 1
        else:
            start = int(first)
            if start >= size:
                return "unsatisfiable"
            end = int(last) if last.strip() else size - 1
            if start < 0 or end < start:
                return None
            end = min(end, size - 1)
    except ValueError:
        return None
    if start >= size or end < start:
        return "unsatisfiable"
    return start, end


def content_disposition(name: str) -> str:
    """attachment; filename="<ASCII fallback>"; filename*=UTF-8''<percent-encoded> (RFC 6266)."""
    from urllib.parse import quote

    fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in name) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"
