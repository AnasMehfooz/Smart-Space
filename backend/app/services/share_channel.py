"""Share Anywhere: the protocol on the data channel "ss" (spec sections 13 and 14).

Text frames are JSON control messages, binary frames are file bytes; every message is at most 16 KB.

Authentication comes first (section 13). The key is in the link fragment, so the connection server never had it.
Both ends prove they know it, bound to the DTLS fingerprints each of them really sees:

    browser -> PC  {"t":"auth","v":1,"label":"Pixel 8","resume_token":"<only when reconnecting>",
                    "mac": b64(HMAC_SHA256(key, "ss-auth-v1|browser|" + fp_pc + "|" + fp_browser))}
    PC -> browser  {"t":"auth_ok","pc_name":"Home-PC","direction":"send","resume_token":"…","peer_status":"…",
                    "mac": b64(HMAC_SHA256(key, "ss-auth-v1|pc|" + fp_pc + "|" + fp_browser))}
                   or {"t":"auth_fail"}, then the channel closes

key is the UTF-8 text of the k value; fp_* is every a=fingerprint line of the PC's and the browser's SDP as one
canonical text (share_anywhere.fingerprint: "sha-256 AB:..,sha-512 CD:..", sorted); b64 is standard base64. A server that swapped the SDP to sit in the middle has its own
DTLS certificates, so the two sides see different fingerprints and the MACs don't match. Three failed
authentications lock the session.

One device per link: the first device that authenticates is the link's device. The PC answers any other with
{"t":"error","code":"already_used"} (even one that knows the key), and tells the server to "lock" the room to that
device, resending it until the server answers "locked". The resume_token lets the same device reconnect without a
second Allow; once the link has its device, failed attempts by others no longer count (they can't lock its session).

After authentication (section 14): the PC tells the page when the PC user decides,
{"t":"status","peer_status":"allowed"|"denied"}, then (send sessions, once allowed) lists the files and sends the
pieces the page asks for (share_channel_send.py). The page sends {"t":"ping"} every 10 s and gets {"t":"pong"};
no message for 30 s counts as a drop: the connection closes, transfers pause until the device reconnects.

Never log keys, MACs, tokens, labels, file names or file contents.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import unicodedata
from typing import TYPE_CHECKING, Any

from app.errors import AppError
from app.logging_setup import get_logger
from app.services.share_anywhere import fingerprint

if TYPE_CHECKING:
    from app.services.share import Peer
    from app.services.share_anywhere import AnywhereService, RoomHost, RtcLink

log = get_logger("share")

AUTH_TIMEOUT_S = 15.0         # the browser must authenticate this soon after the channel opened
MAX_TEXT = 16 * 1024          # every message on the channel is at most 16 KB (safe on Safari too)
LIST_BUDGET = 14 * 1024       # a list message stays well within that
PIECE = 1024 * 1024           # files move in 1 MiB pieces, each with its SHA-256
MAX_LABEL = 40
CLOSE_AFTER_FAIL_S = 0.5      # let auth_fail reach the browser before the connection closes
SILENCE_S = 30.0              # no message from a ready device for this long: treat it as a drop


def piece_count(size: int) -> int:
    return (size + PIECE - 1) // PIECE


def piece_len(size: int, p: int) -> int:
    return min(PIECE, size - p * PIECE)


def ranges(pieces: set[int]) -> list[list[int]]:
    out: list[list[int]] = []
    for p in sorted(pieces):
        if out and p == out[-1][1] + 1:
            out[-1][1] = p
        else:
            out.append([p, p])
    return out


def split(msg: dict, key: str, items: list[dict]) -> list[dict]:
    """msg with items under key, in as many messages as needed to stay under the limit ("more": another follows)."""
    out, batch, size = [], [], 0
    for it in items:
        n = len(json.dumps(it, separators=(",", ":"))) + 1
        if batch and size + n > LIST_BUDGET:
            out.append({**msg, key: batch, "more": True})
            batch, size = [], 0
        batch.append(it)
        size += n
    out.append({**msg, key: batch})
    return out


def auth_mac(key: str, who: str, fp_pc: str, fp_browser: str) -> str:
    msg = f"ss-auth-v1|{who}|{fp_pc}|{fp_browser}".encode()
    return base64.b64encode(hmac.new(key.encode(), msg, hashlib.sha256).digest()).decode()


def clean_label(raw: Any) -> str:
    """The device name the browser sends ("Pixel 8"): text only, no control or format characters, short."""
    if not isinstance(raw, str):
        return "Browser"
    s = "".join(ch for ch in raw if unicodedata.category(ch)[0] not in ("C", "Z") or ch == " ")
    s = " ".join(s.split())[:MAX_LABEL].strip()
    return s or "Browser"


class ChannelProtocol:
    """One authenticated (or authenticating) browser on one peer connection."""

    def __init__(self, svc: "AnywhereService", host: "RoomHost", link: "RtcLink"):
        self.svc = svc
        self.share = svc.share
        self.host = host
        self.sess = host.sess
        self.link = link
        self.state = "auth"           # auth | ready | closed
        self.peer: "Peer | None" = None
        self.online = False           # ready, and peer_offline not sent yet
        self.sender = None            # Sender, in a send session once authenticated
        self.receiver = None          # Receiver, in a receive session once authenticated
        self.told_status: str | None = None
        self.last_rx = 0.0
        self._watch: asyncio.TimerHandle | None = None
        self.loop = asyncio.get_running_loop()
        self._timer = self.loop.call_later(svc.auth_timeout_s, self._auth_timeout)
        link.channel.on("message", self._on_message)

    # ---- sending, closing ---------------------------------------------------------------------------------
    def send(self, msg: dict) -> None:
        ch = self.link.channel
        if ch.readyState == "open":
            ch.send(json.dumps(msg, separators=(",", ":")))

    def close(self, delay: float = 0.0) -> None:
        if self.state == "closed":
            return
        self.state = "closed"
        self._timer.cancel()
        self._stop()
        self._offline()

        def do_close():
            asyncio.ensure_future(self.host._drop(self.link))

        if delay:
            self.loop.call_later(delay, do_close)
        else:
            do_close()

    def closed(self) -> None:
        """The channel or the peer connection closed (the device dropped, or the session ended)."""
        self.state = "closed"
        self._timer.cancel()
        self._stop()
        self._offline()

    def _stop(self) -> None:
        if self.sender is not None:
            self.sender.stop()
        if self.receiver is not None:
            self.receiver.stop()
        if self._watch is not None:
            self._watch.cancel()
            self._watch = None

    def replaced(self) -> None:
        """The same device came back on a new connection: closing this old one is no peer_offline."""
        self.online = False

    def _offline(self) -> None:
        if self.online and self.peer is not None and self.sess.is_open:
            self.share.emit(self.sess, "peer_offline", peer_id=self.peer.id)
            self.share.pause_peer(self.sess, self.peer.id)
            log.info("share_anywhere_peer_offline", session_id=self.sess.id)
        self.online = False

    # ---- receiving ---------------------------------------------------------------------------------------
    def _on_message(self, m: Any) -> None:
        if self.state == "closed":
            return
        self.last_rx = self.loop.time()
        if isinstance(m, (bytes, bytearray)):
            if self.state != "ready":
                return self._fail()  # file bytes before authentication
            return self.on_binary(bytes(m))
        if not isinstance(m, str) or len(m) > MAX_TEXT:
            return self.close()
        try:
            msg = json.loads(m)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            return self._fail() if self.state == "auth" else self.close()
        if self.state == "auth":
            self._auth(msg)
        else:
            self.on_control(msg)

    def _auth_timeout(self) -> None:
        if self.state == "auth":
            log.info("share_anywhere_auth_timeout", session_id=self.sess.id)
            self.close()

    def _fail(self) -> None:
        self.send({"t": "auth_fail"})
        log.warning("share_anywhere_auth_failed", session_id=self.sess.id)
        self.close(CLOSE_AFTER_FAIL_S)
        if not self.sess.peers:  # once the link has its device, a stranger can't lock its session
            self.share.auth_failed(self.sess)

    def _auth(self, msg: dict) -> None:
        sess, pc = self.sess, self.link.pc
        mac = msg.get("mac")
        fp_pc = fingerprint(pc.localDescription.sdp if pc.localDescription else None)
        fp_browser = fingerprint(pc.remoteDescription.sdp if pc.remoteDescription else None)
        if msg.get("t") != "auth" or msg.get("v") != 1 or not isinstance(mac, str) or not fp_pc or not fp_browser:
            return self._fail()
        expected = auth_mac(sess.key, "browser", fp_pc, fp_browser)
        if not hmac.compare_digest(expected.encode(), mac.encode()):
            return self._fail()
        if not sess.is_open or sess.status == "locked":
            self.send({"t": "error", "code": "expired" if sess.status == "expired" else "closed"})
            return self.close(CLOSE_AFTER_FAIL_S)
        token = msg.get("resume_token")
        peer = self.share.peer_by_resume_token(sess, token if isinstance(token, str) else None)
        resumed = peer is not None
        if peer is None and self.sess.peers:  # the link already has its device: no other one, key or not
            self.send({"t": "error", "code": "already_used"})
            return self.close(CLOSE_AFTER_FAIL_S)
        if peer is not None and peer.status == "denied":
            self.send({"t": "error", "code": "denied"})
            return self.close(CLOSE_AFTER_FAIL_S)
        if peer is None:
            try:
                peer = self.share.add_peer(sess, clean_label(msg.get("label")))
            except AppError as e:
                self.send({"t": "error", "code": "already_used" if e.code == "SHARE_ALREADY_USED" else "closed"})
                return self.close(CLOSE_AFTER_FAIL_S)
        self._timer.cancel()
        self.state = "ready"
        self.online = True
        self.peer = peer
        self.link.share_peer_id = peer.id
        self.svc.authenticated(self.host, self.link, self)  # one connection per device; locks the room
        self.send({"t": "auth_ok", "pc_name": self.share.pc_name, "direction": sess.direction,
                   "resume_token": peer.resume_token, "peer_status": peer.status,
                   "mac": auth_mac(sess.key, "pc", fp_pc, fp_browser)})
        log.info("share_anywhere_authenticated", session_id=sess.id, resumed=resumed)
        self.told_status = peer.status
        self._schedule_watch()
        if sess.direction == "send":
            from app.services.share_channel_send import Sender

            self.sender = Sender(self)
            if peer.status == "allowed":  # a device that was allowed before it reconnected
                for m in self.sender.files_messages():
                    self.send(m)
        else:
            from app.services.share_channel_recv import Receiver

            self.receiver = Receiver(self)
            self.receiver.announce(waiting=True)  # after a reconnect: the PC's answers, and what it already has

    # ---- keep-alive ----------------------------------------------------------------------------------------
    def _schedule_watch(self) -> None:
        self._watch = self.loop.call_later(min(5.0, self.svc.silence_s / 3), self._check_silence)

    def _check_silence(self) -> None:
        self._watch = None
        if self.state != "ready":
            return
        if self.loop.time() - self.last_rx > self.svc.silence_s:
            log.info("share_anywhere_silent", session_id=self.sess.id)
            return self.close()
        self._schedule_watch()

    # ---- the PC user decided, or the share changed ---------------------------------------------------------
    def peer_changed(self) -> None:
        if self.state != "ready" or self.peer is None:
            return
        status = self.peer.status
        if status != self.told_status:
            self.told_status = status
            self.send({"t": "status", "peer_status": status})
            if status == "denied":
                self.online = False  # declined, not offline
                return self.close(CLOSE_AFTER_FAIL_S)
        if self.sender is not None and status == "allowed":
            for m in self.sender.files_messages():  # after Allow, and whenever the share's files change
                self.send(m)
            self.sender.peer_changed()
        if self.receiver is not None and status != "denied":
            self.receiver.peer_changed()

    # ---- after authentication (section 14: share_channel_send.py and share_channel_recv.py) ----------------
    def on_control(self, msg: dict) -> None:
        t = msg.get("t")
        if self.sender is not None and self.sender.on_control(msg):
            return
        if self.receiver is not None and self.receiver.on_control(msg):
            return
        if t == "ping":
            self.send({"t": "pong"})
        elif t == "conn" and self.peer is not None:
            self.share.set_connection(self.sess, self.peer, msg.get("type"))

    def on_binary(self, data: bytes) -> None:
        if self.receiver is not None:
            self.receiver.on_binary(data)
        else:
            self.close()  # nobody sends file bytes to a send session
