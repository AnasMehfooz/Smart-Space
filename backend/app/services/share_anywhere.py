"""Share and Receive, Anywhere (BE-71): the PC side of the WebRTC transport.

Per Anywhere session the PC opens one outgoing WebSocket to the connection server (SS_SIGNAL_URL/ws/host) and
hosts a room under the session's slug. When a browser joins, the PC makes an RTCPeerConnection (aiortc) with one
ordered, reliable data channel "ss", sends the SDP offer through the room and takes the browser's answer and ICE
candidates from it. The files then go device to device over DTLS: the connection server only relays the signaling
messages, untouched, and never sees the key (it is in the link fragment), codes, file names or file contents.

The PC never listens on a port for this: it only connects out. Sessions, Allow/Accept, events and history are the
ShareService's (one session model for both modes); this module is only the second transport.

Never log keys, tokens, SDP, ICE candidates, file names or file contents: session id, slug and counts only.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from app.errors import AppError
from app.logging_setup import get_logger
from app.services.share_tunnel import has_route

if TYPE_CHECKING:
    from app.services.share import ShareService, ShareSession

log = get_logger("share")

HEALTH_TIMEOUT_S = 3.0        # GET /health must answer within this
HEALTH_CACHE_S = 60.0         # ... and its answer is kept this long
PC_CLOSE_TIMEOUT_S = 5.0      # closing one peer connection
CONNECT_TIMEOUT_S = 10.0      # opening the WebSocket and getting "hosted"
PING_S = 20.0                 # keep the room's socket alive (the server closes sockets idle for 60 s)
BACKOFF_S = (1, 2, 4, 8, 16, 30)
DOWN_AFTER_S = 60.0           # can't reach the connection server this long -> anywhere_down
MAX_LINKS_PER_SESSION = 4     # peer connections at once (the server allows 2 browser sockets per room)
LINK_SETUP_S = 30.0           # a peer connection that isn't connected by then is dropped (the browser left)
MAX_MESSAGE = 64 * 1024       # the connection server's message limit
WARM_RETRY_S = 30.0          # sharing is on but the tunnel could not start (offline): try again after this
SLUG_TRIES = 5                # slug_taken: pick a new slug this many times
ROOM_HOLD_S = 24 * 3600       # the room of a held share (it ends with the share, not on its own)


def http_base(signal_url: str) -> str:
    """wss://host -> https://host (and ws -> http): where /health lives."""
    if signal_url.startswith("wss://"):
        return "https://" + signal_url[6:]
    if signal_url.startswith("ws://"):
        return "http://" + signal_url[5:]
    return signal_url


def ice_config(servers: list[dict]):
    """The iceServers the connection server sent, as an aiortc RTCConfiguration (bad entries are skipped)."""
    from aiortc import RTCConfiguration, RTCIceServer

    out = []
    for s in servers if isinstance(servers, list) else []:
        if not isinstance(s, dict):
            continue
        urls = s.get("urls")
        urls = [urls] if isinstance(urls, str) else urls
        if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
            continue
        urls = [u for u in urls if u.startswith(("stun:", "turn:", "turns:"))]
        if not urls:
            continue
        user, cred = s.get("username"), s.get("credential")
        out.append(RTCIceServer(urls=urls, username=user if isinstance(user, str) else None,
                                credential=cred if isinstance(cred, str) else None))
    return RTCConfiguration(iceServers=out)


def fingerprint(sdp: str | None) -> str | None:
    """Every a=fingerprint line of an SDP as one canonical text (section 13): "<algorithm> <VALUE>" per line,
    algorithm lower case, value upper case, sorted, joined by ",". All lines, not just one, so a party in the
    middle can't add a fingerprint of its own next to the real one (DTLS accepts any listed fingerprint), and both
    ends get the same text even when a browser keeps only one of aiortc's lines in its re-written description.
    The browser therefore uses the offer text as received; the PC its own SDP and the answer as received."""
    out = set()
    for line in (sdp or "").splitlines():
        line = line.strip()
        if line.lower().startswith("a=fingerprint:"):
            parts = line.split(":", 1)[1].split()
            if len(parts) == 2:
                out.add(f"{parts[0].lower()} {parts[1].upper()}")
    return ",".join(sorted(out)) or None


@dataclass
class RtcLink:
    """One browser's peer connection inside a room. `peer` is the connection server's room-local id."""
    room_peer: str
    pc: Any
    channel: Any
    created: float = field(default_factory=time.monotonic)
    remote_set: bool = False
    pending_candidates: list[dict] = field(default_factory=list)
    closed: bool = False
    channel_gone: bool = False         # the "closed" hook ran
    setup_timer: Any = None            # drops the link if it isn't connected within LINK_SETUP_S
    share_peer_id: str | None = None   # the ShareService Peer once the device authenticated
    protocol: Any = None               # its ChannelProtocol (app/services/share_channel.py)


class RoomHost:
    """The room of one Anywhere session: the socket to the connection server and the browsers' peer connections."""

    def __init__(self, svc: "AnywhereService", sess: "ShareSession"):
        self.svc = svc
        self.sess = sess
        self.secret = secrets.token_urlsafe(32)   # proves to the server that a reconnect is the same PC
        self.ws = None
        self.ice: list[dict] = []
        self.links: dict[str, RtcLink] = {}
        self.task: asyncio.Task | None = None
        self.closing = False
        self.down_since: float | None = None
        self.down_emitted = False
        self.lock_target: str | None = None       # the room-local id of the device this link belongs to
        self.locked_peer: str | None = None       # ... once the server confirmed the lock ("locked")
        self._send_lock = asyncio.Lock()

    # ---- the socket ---------------------------------------------------------------------------------------
    async def _connect(self) -> str:
        """Open the socket and host the room. Returns "hosted" or the server's error code; raises OSError and
        websockets errors when the server can't be reached."""
        from websockets.asyncio.client import connect

        headers = {"X-SS-Host-Token": self.svc.pc.token} if self.svc.pc is not None else None
        ws = await asyncio.wait_for(
            connect(self.svc.signal_url + "/ws/host", open_timeout=CONNECT_TIMEOUT_S, max_size=MAX_MESSAGE,
                    ping_interval=None, close_timeout=2, user_agent_header=None, additional_headers=headers),
            CONNECT_TIMEOUT_S)
        try:
            # a held share lives while the app keeps it (keepalive), not by a fixed time: the room lives as long
            expires_in = ROOM_HOLD_S if self.sess.hold else max(1, int(self.sess.expires_at - time.time()))
            await ws.send(json.dumps({"t": "host", "slug": self.sess.slug, "host_secret": self.secret,
                                      "expires_in": expires_in, "network": self.sess.network}))
            first = json.loads(await asyncio.wait_for(ws.recv(), CONNECT_TIMEOUT_S))
        except BaseException:
            await ws.close()
            raise
        if not isinstance(first, dict) or first.get("t") != "hosted":
            await ws.close()
            return str(first.get("code") if isinstance(first, dict) else "bad_reply")
        self.ws = ws
        self.down_since, self.down_emitted = None, False
        self.locked_peer = None
        if self.lock_target is not None:  # the server may have restarted, or missed it: until it says "locked"
            await self.send({"t": "lock", "peer": self.lock_target})
        return "hosted"

    async def send(self, msg: dict) -> None:
        ws = self.ws
        if ws is None:
            return
        async with self._send_lock:
            try:
                await ws.send(json.dumps(msg, separators=(",", ":")))
            except Exception:  # the reader notices the drop and reconnects
                pass

    async def run(self) -> None:
        """Read the room's messages; reconnect with back-off (1, 2, 4 ... 30 s) when the socket drops."""
        attempt = 0
        while not self.closing:
            if self.ws is None:
                try:
                    result = await self._connect()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    result = None
                    log.info("share_anywhere_unreachable", session_id=self.sess.id, error=e.__class__.__name__)
                if result == "hosted":
                    attempt = 0
                    log.info("share_anywhere_rehosted", session_id=self.sess.id, slug=self.sess.slug)
                elif result is not None:  # the server answered but the room is gone (expired, or taken)
                    log.info("share_anywhere_room_gone", session_id=self.sess.id, code=result)
                    self.svc.room_gone(self.sess, result)
                    return
                else:
                    self._note_down()
                    await asyncio.sleep(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)])
                    attempt += 1
                    continue
            pinger = asyncio.create_task(self._ping_loop(), name="share-anywhere-ping")
            try:
                async for raw in self.ws:
                    if not isinstance(raw, str):
                        continue
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        await self._on_message(msg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("share_anywhere_socket_dropped", session_id=self.sess.id, error=e.__class__.__name__)
            finally:
                pinger.cancel()
                ws = self.ws
                if not self.closing:  # close() still needs the socket to say "close"
                    self.ws = None
                if ws is not None and not self.closing:
                    try:
                        await ws.close()
                    except Exception:
                        pass
            if not self.closing:
                self.down_since = self.down_since or time.monotonic()

    def _note_down(self) -> None:
        now = time.monotonic()
        if self.down_since is None:
            self.down_since = now
        if not self.down_emitted and now - self.down_since >= self.svc.down_after_s:
            self.down_emitted = True
            self.svc.share.emit(self.sess, "anywhere_down", reason="server_down")
            log.warning("share_anywhere_down", session_id=self.sess.id)

    async def _ping_loop(self) -> None:
        while True:
            await asyncio.sleep(self.svc.ping_s)
            await self.send({"t": "ping"})

    async def _on_message(self, msg: dict) -> None:
        t = msg.get("t")
        if t == "ice":
            self.ice = msg.get("iceServers") if isinstance(msg.get("iceServers"), list) else []
        elif t == "peer_joined" and isinstance(msg.get("peer"), str):
            await self._peer_joined(msg["peer"], replay=msg.get("replay") is True)
        elif t == "signal" and isinstance(msg.get("peer"), str) and isinstance(msg.get("data"), dict):
            await self._signal(msg["peer"], msg["data"])
        elif t == "peer_left" and isinstance(msg.get("peer"), str):
            # the browser's signaling socket closed. A connected data channel lives on without it; a peer
            # connection that never got that far has no way to finish anymore
            link = self.links.get(msg["peer"])
            if link is not None and not self._connected(link):
                await self._drop(link)
        elif t == "locked" and msg.get("peer") == self.lock_target:
            self.locked_peer = self.lock_target
            log.info("share_anywhere_room_locked", session_id=self.sess.id)
        elif t == "lock_failed":
            # the server doesn't know that device (it restarted): the PC still lets no other device in, and
            # locks again when the device reconnects under a new id
            log.info("share_anywhere_lock_failed", session_id=self.sess.id)
        elif t == "error":
            code = msg.get("code")
            if code in ("expired", "host_offline", "closed"):
                self.svc.room_gone(self.sess, str(code))

    # ---- peer connections ---------------------------------------------------------------------------------
    @staticmethod
    def _connected(link: RtcLink) -> bool:
        return not link.closed and link.pc.connectionState == "connected"

    @staticmethod
    def _alive(link: RtcLink) -> bool:
        return not link.closed and link.remote_set and link.pc.connectionState in ("connecting", "connected")

    async def _drop(self, link: RtcLink) -> None:
        if self.links.get(link.room_peer) is link:
            del self.links[link.room_peer]
        await self._close_link(link)

    async def _peer_joined(self, room_peer: str, replay: bool = False) -> None:
        """A browser joined the room: offer it a peer connection with one data channel "ss". A replay (the PC's
        own socket came back and the server lists the browsers still in the room) keeps a peer connection that is
        alive; a real join of the same device (it reconnects) replaces it: aiortc can't restart ICE."""
        from aiortc import RTCPeerConnection

        if self.closing:
            return
        old = self.links.get(room_peer)
        if old is not None:
            if replay and self._alive(old):
                return
            await self._drop(old)
        if len(self.links) >= MAX_LINKS_PER_SESSION:  # make room by dropping the oldest unconnected one
            stale = sorted((l for l in self.links.values() if not self._connected(l)), key=lambda l: l.created)
            if not stale:
                log.info("share_anywhere_too_many_links", session_id=self.sess.id)
                return
            await self._drop(stale[0])
        if self.closing:
            return
        pc = RTCPeerConnection(configuration=ice_config(self.ice))
        channel = pc.createDataChannel("ss", ordered=True)
        link = RtcLink(room_peer, pc, channel)
        self.links[room_peer] = link

        @channel.on("open")
        def _open():
            if not link.closed:
                self.svc.channel_open(self, link)

        @channel.on("close")
        def _closed():
            self.svc.channel_closed(self, link)

        @pc.on("connectionstatechange")
        async def _state():
            if pc.connectionState in ("failed", "closed"):
                await self._drop(link)

        try:
            await pc.setLocalDescription(await pc.createOffer())  # aiortc gathers all candidates here
            if self.closing or link.closed:
                raise asyncio.CancelledError
        except BaseException as e:
            await self._drop(link)
            if isinstance(e, asyncio.CancelledError):
                if self.closing or link.closed:
                    return
                raise
            log.warning("share_anywhere_offer_failed", session_id=self.sess.id, error=e.__class__.__name__)
            return
        await self.send({"t": "signal", "peer": room_peer,
                         "data": {"type": pc.localDescription.type, "sdp": pc.localDescription.sdp}})
        link.setup_timer = asyncio.get_running_loop().call_later(
            self.svc.link_setup_s, lambda: asyncio.ensure_future(self._setup_timeout(link)))
        log.info("share_anywhere_offer_sent", session_id=self.sess.id, links=len(self.links))

    async def _setup_timeout(self, link: RtcLink) -> None:
        if not link.closed and not self._connected(link):
            log.info("share_anywhere_link_setup_timeout", session_id=self.sess.id)
            await self._drop(link)

    async def _signal(self, room_peer: str, data: dict) -> None:
        """The browser's answer or one of its ICE candidates. Anything malformed is ignored."""
        from aiortc import RTCSessionDescription
        from aiortc.sdp import candidate_from_sdp

        link = self.links.get(room_peer)
        if link is None or link.closed:
            return
        try:
            if data.get("type") == "answer" and isinstance(data.get("sdp"), str) and not link.remote_set:
                await link.pc.setRemoteDescription(RTCSessionDescription(sdp=data["sdp"], type="answer"))
                link.remote_set = True
                for c in link.pending_candidates:
                    await self._add_candidate(link, c, candidate_from_sdp)
                link.pending_candidates.clear()
            elif "candidate" in data:
                if not link.remote_set:
                    if len(link.pending_candidates) < 64:
                        link.pending_candidates.append(data)
                else:
                    await self._add_candidate(link, data, candidate_from_sdp)
        except Exception as e:
            log.info("share_anywhere_bad_signal", session_id=self.sess.id, error=e.__class__.__name__)

    @staticmethod
    async def _add_candidate(link: RtcLink, data: dict, candidate_from_sdp: Callable) -> None:
        cand = data.get("candidate")
        if not isinstance(cand, str) or not cand.strip():
            return  # end of candidates
        c = candidate_from_sdp(cand.split(":", 1)[1] if cand.startswith("candidate:") else cand)
        c.sdpMid = data.get("sdpMid") if isinstance(data.get("sdpMid"), str) else None
        idx = data.get("sdpMLineIndex")
        c.sdpMLineIndex = idx if isinstance(idx, int) and not isinstance(idx, bool) else 0
        await link.pc.addIceCandidate(c)

    async def _close_link(self, link: RtcLink) -> None:
        if link.closed:
            return
        link.closed = True
        if link.setup_timer is not None:
            link.setup_timer.cancel()
        try:
            # aiortc/aioice can wait forever here when a connection closes while data is still flowing (the ICE
            # monitor waits for an event that never comes): give it a few seconds, the link is closed either way
            await asyncio.wait_for(link.pc.close(), PC_CLOSE_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.info("share_anywhere_close_timeout", session_id=self.sess.id)
        except Exception:
            pass
        finally:
            self.svc.channel_closed(self, link)

    # ---- the end --------------------------------------------------------------------------------------------
    async def close(self) -> None:
        """Close the browsers' peer connections, remove the room on the server, close the socket."""
        if self.closing:
            return
        self.closing = True
        task = self.task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()  # stop reading first: no new peer connection can start while the others close
            try:
                await asyncio.wait_for(asyncio.shield(task), 5)
            except BaseException:
                pass
        while self.links:
            await self._drop(next(iter(self.links.values())))
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await ws.send(json.dumps({"t": "close"}))
            except Exception:
                pass
            try:
                await ws.close()
            except Exception:
                pass
        log.info("share_anywhere_room_closed", session_id=self.sess.id)


class AnywhereService:
    """All Anywhere rooms of this PC, and the check whether the connection server is reachable."""

    def __init__(self, share: "ShareService"):
        self.share = share
        cfg = share.ctx.cfg
        # No SS_SIGNAL_URL: the free setup, this PC is the connection server behind a Cloudflare quick tunnel
        # (app/services/share_tunnel.py). With it: an external connection server (tests, or self-hosting).
        self.pc = None
        if not cfg.signal_url:
            from app.services.share_tunnel import PcServer

            self.pc = PcServer(cfg)
            self.pc.on_lost = self._tunnel_lost
            self.pc.on_ready = self._tunnel_ready
            self.pc.needed = lambda: {s.network for s in self.share.open_sessions()}
        self._signal_url = cfg.signal_url.rstrip("/")
        self._page_url = cfg.share_page_url.rstrip("/")
        self.hosts: dict[str, RoomHost] = {}   # by session id
        self.loop: asyncio.AbstractEventLoop | None = None
        self.down_after_s = DOWN_AFTER_S
        self.ping_s = PING_S
        self.link_setup_s = LINK_SETUP_S
        from app.services.share_channel import AUTH_TIMEOUT_S, SILENCE_S

        self.auth_timeout_s = AUTH_TIMEOUT_S
        self.silence_s = SILENCE_S                # no message from a ready device for this long: a drop
        from app.services.share_channel_send import MAX_UNACKED

        self.send_window = MAX_UNACKED            # pieces in flight per device
        self._health: tuple[float, dict[str, Any]] | None = None
        self._health_lock = threading.Lock()      # one check at a time; other callers wait for its answer
        self._sweeper: asyncio.Task | None = None
        self._closing: set[asyncio.Task] = set()   # room closes in flight (backend shutdown waits for them)
        # set by the authentication and transfer layers (M11+): what to do when a data channel opens or closes
        self.on_channel_open: Callable[[RoomHost, RtcLink], None] | None = None

    @property
    def signal_url(self) -> str:
        return self.pc.signal_url if self.pc is not None else self._signal_url

    @property
    def page_url(self) -> str:
        return (self.pc.public or "") if self.pc is not None else self._page_url

    @property
    def link_ready(self) -> bool:
        """Can an Anywhere link be shown? In the free setup only once the tunnel's new address resolves."""
        return self.pc.ready if self.pc is not None else True

    def link_ready_for(self, sess: "ShareSession") -> bool:
        """Same Wi-Fi links (the PC's own Wi-Fi address) work at once; Anywhere links once the address resolves."""
        if self.pc is not None and sess.network == "local":
            return True
        return self.link_ready

    def _tunnel_ready(self) -> None:
        for sess in self.share.open_sessions():
            if sess.network != "local":
                self.share.emit(sess, "link_ready")

    def _tunnel_lost(self) -> None:
        """cloudflared stopped while Anywhere shares were open: their links can't work anymore (a new tunnel has a
        new address), so they end, and the app says so. Same Wi-Fi shares don't use the tunnel."""
        for sess in self.share.open_sessions():
            if sess.network != "local":
                self.share.end_session(sess, "expired", "anywhere_down")
        if self.pc is not None and self.pc.keep and self.loop is not None:
            self.loop.call_soon_threadsafe(self.loop.call_later, WARM_RETRY_S, self._warm_soon)

    # ---- one Anywhere address per app run ---------------------------------------------------------------------
    def keep_warm(self, loop: asyncio.AbstractEventLoop) -> None:
        """App start: while sharing is on, the tunnel runs from now until the app quits (or sharing is turned off),
        so no share waits for a new address. Every share still gets its own code and its own key."""
        if self.pc is None:
            return
        self.loop = loop
        self.share.ctx.settings.on_change(
            lambda values: "sharing_enabled" in values and loop.call_soon_threadsafe(self._apply_keep))
        self._apply_keep()

    def _apply_keep(self) -> None:
        self.pc.keep = bool(self.share.ctx.settings.get("sharing_enabled"))
        if self.pc.keep:
            self._warm_soon()
        elif self.pc.tunnel_up:
            self.pc.stop_later()

    def _warm_soon(self) -> None:
        if self.pc is not None and self.pc.keep:
            asyncio.get_running_loop().create_task(self._warm(), name="share-tunnel-warm")

    async def _warm(self) -> None:
        try:
            await self.pc.ensure("internet")
        except Exception as e:  # offline, or cloudflared missing: try again later
            log.info("share_tunnel_warm_failed", error=e.__class__.__name__)
            if self.pc.keep and self.loop is not None:
                self.loop.call_later(WARM_RETRY_S, self._warm_soon)

    # ---- availability ---------------------------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """{available, reason} for GET /share/network: GET /health within 3 s, cached for 60 s. reason is
        "no_internet" when this PC has no network route at all, else "server_down". In the free setup (this PC is
        the server): whether cloudflared is there and the PC has a network; nothing is contacted."""
        if self.pc is not None:
            out = self.pc.available()
            if out["available"] and not has_route():
                out = {"available": False, "reason": "no_internet"}
            return out
        with self._health_lock:
            now = time.monotonic()
            if self._health is not None and now - self._health[0] < HEALTH_CACHE_S:
                return dict(self._health[1])
            out = self._check()
            self._health = (time.monotonic(), out)
            return dict(out)

    def _check(self) -> dict[str, Any]:
        """GET /health with a hard 3 s deadline: httpx's timeouts are per phase and name resolution has none, so
        the request runs in its own thread and is given up on (left to finish in the background) after 3 s."""
        result: dict[str, bool] = {}

        def probe():
            import httpx

            try:
                r = httpx.get(http_base(self.signal_url) + "/health", timeout=HEALTH_TIMEOUT_S,
                              follow_redirects=False)
                result["ok"] = r.status_code == 200 and r.json().get("ok") is True
            except Exception:
                result["ok"] = False

        t = threading.Thread(target=probe, name="share-anywhere-health", daemon=True)
        t.start()
        t.join(HEALTH_TIMEOUT_S)
        if result.get("ok"):
            return {"available": True, "reason": None}
        return {"available": False, "reason": "no_internet" if not has_route() else "server_down"}

    # ---- rooms ------------------------------------------------------------------------------------------------
    async def open(self, sess: "ShareSession") -> None:
        """Host the session's room (POST /share/sessions with mode "anywhere"). A taken slug gets a new one.
        ANYWHERE_UNAVAILABLE when the connection server can't be reached or refuses the room."""
        self.loop = asyncio.get_running_loop()
        if self.pc is not None:
            # the PC's own connection server, plus its Wi-Fi listener or the tunnel (ANYWHERE_UNAVAILABLE if not)
            await self.pc.ensure(sess.network)
        host = RoomHost(self, sess)
        result: str | None = None
        for _ in range(SLUG_TRIES):
            try:
                result = await host._connect()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("share_anywhere_unreachable", session_id=sess.id, error=e.__class__.__name__)
                self._health = (time.monotonic(), {"available": False,
                                                    "reason": "no_internet" if not has_route() else "server_down"})
                raise AppError("ANYWHERE_UNAVAILABLE", "Anywhere isn't available right now",
                               details={"reason": self._health[1]["reason"]}) from None
            if result != "slug_taken":
                break
            self.share.new_slug_for(sess)
        if result != "hosted":
            raise AppError("ANYWHERE_UNAVAILABLE", "Anywhere isn't available right now",
                           details={"reason": "server_refused"})
        self._health = (time.monotonic(), {"available": True, "reason": None})
        if not sess.is_open:  # ended while the room was being made (e.g. backend shutdown)
            host.task = None
            await host.close()
            raise AppError("SHARE_SESSION_NOT_FOUND", "This share doesn't exist (anymore)")
        self.hosts[sess.id] = host
        host.task = asyncio.create_task(host.run(), name="share-anywhere-room")
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(self._sweep_loop(), name="share-anywhere-sweeper")
        log.info("share_anywhere_hosted", session_id=sess.id, slug=sess.slug)

    def notify(self, sess: "ShareSession") -> None:
        """Allow, Deny, or the share's files changed: tell the device's page. Safe to call from any thread."""
        host, loop = self.hosts.get(sess.id), self.loop
        if host is None or loop is None or loop.is_closed():
            return

        def tell():
            for link in list(host.links.values()):
                if link.protocol is not None:
                    link.protocol.peer_changed()

        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            tell()
        else:
            try:
                loop.call_soon_threadsafe(tell)
            except RuntimeError:
                pass

    def stop(self, sess: "ShareSession") -> None:
        """The session ended (Done, expiry, shutdown): close its room. Safe to call from any thread."""
        host = self.hosts.pop(sess.id, None)
        loop = self.loop
        if loop is None or loop.is_closed() or (host is None and self.pc is None):
            return

        def start_close():
            if host is not None:
                task = loop.create_task(host.close(), name="share-anywhere-close")
                self._closing.add(task)
                task.add_done_callback(self._closing.discard)
            self._stop_tunnel_if_idle()  # the last share ended: the tunnel and the server stop after a grace

        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            start_close()
        else:
            try:
                loop.call_soon_threadsafe(start_close)
            except RuntimeError:  # the loop is shutting down
                pass

    def _stop_tunnel_if_idle(self) -> None:
        """After a grace, the PC stops what the open shares don't need anymore (Wi-Fi listener, tunnel, server)."""
        if self.pc is not None:
            self.pc.stop_later()

    def room_gone(self, sess: "ShareSession", code: str) -> None:
        """The connection server ended the room (it expired there, or it can't be had again)."""
        if sess.is_open:
            self.share.end_session(sess, "expired", "link_expired" if code == "expired" else "anywhere_down")

    async def aclose(self) -> None:
        """Backend shutdown (after ShareService ended the sessions): wait until every room is closed."""
        for h in list(self.hosts.values()):
            self.stop(h.sess)
        await asyncio.sleep(0)  # closes scheduled from other threads start now
        if self._closing:
            await asyncio.wait(list(self._closing), timeout=5)
        if self._sweeper is not None:
            self._sweeper.cancel()
        if self.pc is not None:
            await self.pc.aclose()

    async def _sweep_loop(self) -> None:
        """Expire and idle-close Anywhere sessions (the LAN share server's sweeper only runs with a LAN share)."""
        while self.share.open_sessions():
            await asyncio.sleep(2.0)
            try:
                self.share.sweep()
                self.share.check_paused()
            except Exception as e:  # no traceback: it could carry a path
                log.warning("share_sweep_failed", error=e.__class__.__name__)

    # ---- hooks for the layers above (auth, transfers) ---------------------------------------------------------
    def channel_open(self, host: RoomHost, link: RtcLink) -> None:
        from app.services.share_channel import ChannelProtocol

        log.info("share_anywhere_channel_open", session_id=host.sess.id)
        if link.protocol is None and not link.closed:
            link.protocol = ChannelProtocol(self, host, link)  # authentication first
        if self.on_channel_open is not None:
            self.on_channel_open(host, link)

    def channel_closed(self, host: RoomHost, link: RtcLink) -> None:
        if link.channel_gone:
            return
        link.channel_gone = True
        if link.protocol is not None:
            link.protocol.closed()

    def authenticated(self, host: RoomHost, link: RtcLink, protocol: Any) -> None:
        """A device passed the authentication: it keeps only this connection (an older one of the same device is
        closed), and the room is locked to it on the connection server (one device per link)."""
        for other in list(host.links.values()):
            if other is not link and other.share_peer_id == link.share_peer_id:
                if other.protocol is not None:
                    other.protocol.replaced()  # no peer_offline: the device is right here on the new one
                asyncio.ensure_future(host._drop(other))
        if host.lock_target != link.room_peer or host.locked_peer != link.room_peer:
            host.lock_target, host.locked_peer = link.room_peer, None
            asyncio.ensure_future(host.send({"t": "lock", "peer": link.room_peer}))  # resent until "locked"

    def link_url(self, sess: "ShareSession") -> str:
        """The link the user sends: the page on the connection server, with the key in the fragment only. Same Wi-Fi
        in the free setup: the PC's own Wi-Fi address (http://192.168.x.y:port), no tunnel."""
        base = self.pc.lan_url if self.pc is not None and sess.network == "local" else self.page_url
        return f"{base}/s/{sess.slug}#k={sess.key}"
