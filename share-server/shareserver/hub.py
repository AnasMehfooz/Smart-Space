"""Rooms in memory: one per Anywhere share, keyed by its slug.

The PC hosts a room (/ws/host), the browser joins it (/ws/join/{slug}); the hub relays "signal" messages between
them as opaque JSON. Nothing here looks inside a signal, and nothing is written to disk.

A room is removed when the PC sends "close", when it expires (nobody got in within expires_in, at most 1 h), or 2
minutes after the PC's socket dropped. Why it ended is remembered for a while (a tombstone), so a late join gets
"expired" / "closed" / "host_offline" instead of "not_found". A PC that was offline (asleep) comes back with its
host_secret and gets the same room back (its lock, join history and expiry included); no one else can take a slug
that just ended.

One device per link: after the PC authenticated a device inside the encrypted channel it sends "lock"; from then
on only that device may join again (it proves it with the "rejoin" token the server gave it when it joined, so a
dropped phone can reconnect and resume). Everyone else gets "already_used".
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import Settings

log = logging.getLogger("shareserver")

SLUG_RE = re.compile(r"^[a-z0-9]{6,32}$")



def slug_hash(slug: str) -> str:
    """What logs carry instead of the slug."""
    return hashlib.sha256(slug.encode()).hexdigest()[:12]


def ice_servers(settings: Settings, stun: bool = True) -> list[dict]:
    """STUN only (no relay). stun=False: the room is for the same network only (host candidates, nothing asks a
    server outside)."""
    return [{"urls": list(settings.stun_urls)}] if stun and settings.stun_urls else []


class Socket(Protocol):
    async def send(self, msg: dict) -> None: ...
    async def close(self, code: int = 1000) -> None: ...


@dataclass
class Peer:
    id: str
    sock: Socket
    rejoin: str


@dataclass
class Room:
    slug: str
    secret: str
    ip: str
    expires_at: float
    host: Socket | None
    host_dropped_at: float | None = None
    peers: dict[str, Peer] = field(default_factory=dict)
    locked_peer: str | None = None
    locked_rejoin: str | None = None
    joins: deque = field(default_factory=deque)  # times of joins in the last hour
    rejoins: dict[str, str] = field(default_factory=dict)  # every device that joined: id -> rejoin token
    next_peer: int = 1
    stun: bool = True  # False: same network only, the devices get no STUN/TURN servers

    @property
    def tag(self) -> str:
        return slug_hash(self.slug)


def event(name: str, room: Room | None = None, **counts: Any) -> None:
    """Logs carry only the event, the slug hash and counts: never message bodies, slugs, secrets or IPs."""
    log.info("%s %s", name, " ".join([f"room={room.tag}" if room else ""] + [f"{k}={v}" for k, v in counts.items()]).strip())


class Hub:
    def __init__(self, settings: Settings, clock=time.monotonic):
        self.s = settings
        self.now = clock
        self.rooms: dict[str, Room] = {}
        self.tombstones: dict[str, tuple[str, float, Room]] = {}  # slug -> (reason, until, the ended room)
        self.ws_times: dict[str, deque] = {}  # ip -> times of WebSocket connections in the last minute

    # ---- limits -------------------------------------------------------------------------------------------
    def allow_socket(self, ip: str) -> bool:
        """At most max_ws_per_minute WebSocket connections per IP per minute."""
        now = self.now()
        q = self.ws_times.setdefault(ip, deque())
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= self.s.max_ws_per_minute:
            return False
        q.append(now)
        return True

    def rooms_of(self, ip: str) -> int:
        return sum(1 for r in self.rooms.values() if r.ip == ip)

    # ---- the PC ---------------------------------------------------------------------------------------------
    async def host(self, sock: Socket, ip: str, msg: dict) -> Room | None:
        """Handle the first message on /ws/host. Returns the room, or None after sending an error."""
        slug, secret, ttl = msg.get("slug"), msg.get("host_secret"), msg.get("expires_in")
        if (msg.get("t") != "host" or not isinstance(slug, str) or not SLUG_RE.match(slug)
                or not isinstance(secret, str) or not 16 <= len(secret) <= 256
                or not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0):
            await sock.send({"t": "error", "code": "bad_request"})
            return None
        now = self.now()
        room = self.rooms.get(slug)
        if room is not None:
            if not hmac.compare_digest(room.secret.encode(), secret.encode()):
                await sock.send({"t": "error", "code": "slug_taken"})
                return None
            old, room.host, room.host_dropped_at = room.host, sock, None  # the PC came back
            if old is not None and old is not sock:
                await _quiet_close(old, 4000)
            event("host_back", room, peers=len(room.peers))
        else:
            tomb = self.tombstones.get(slug)
            back = (tomb is not None and tomb[0] == "host_offline"
                    and hmac.compare_digest(tomb[2].secret.encode(), secret.encode()))
            if tomb is not None and not back:
                await sock.send({"t": "error", "code": "slug_taken"})  # never hand out a slug that just ended
                return None
            if self.rooms_of(ip) >= self.s.max_rooms_per_ip:
                await sock.send({"t": "error", "code": "too_many_rooms"})
                return None
            if back:  # the PC woke up: the same room again, still locked to its device, with its old expiry
                del self.tombstones[slug]
                room = tomb[2]
                room.host, room.host_dropped_at, room.ip = sock, None, ip
                event("room_back", room)
            else:
                room = Room(slug, secret, ip, now + min(ttl, self.s.room_ttl_max_s), sock,
                            stun=msg.get("network") != "local")
                event("room_open", room, rooms=len(self.rooms) + 1)
            self.rooms[slug] = room
        await sock.send({"t": "hosted"})
        await sock.send({"t": "ice", "iceServers": ice_servers(self.s, stun=room.stun)})
        for p in room.peers.values():  # browsers still connected while the PC was away (it may still have a
            await sock.send({"t": "peer_joined", "peer": p.id, "replay": True})  # live peer connection with them)
        return room

    async def from_host(self, room: Room, sock: Socket, msg: dict) -> bool:
        """A message from the PC. Returns False when the room is over and the socket should close."""
        if room.host is not sock or self.rooms.get(room.slug) is not room:
            return False
        t = msg.get("t")
        if t == "ping":
            await sock.send({"t": "pong"})
        elif t == "signal":
            p = room.peers.get(msg.get("peer"))
            if p is not None and "data" in msg:
                await _quiet_send(p.sock, {"t": "signal", "data": msg["data"]})
        elif t == "lock":
            # one device per link. The PC sends it after the device authenticated, and again each time its own
            # socket comes back, until the server answers "locked". The device's signaling socket may already be
            # closed (its peer connection lives on without it): it is locked by its id all the same
            pid = msg.get("peer")
            if pid is None and len(room.peers) == 1:
                pid = next(iter(room.peers))
            if room.locked_peer is None and isinstance(pid, str) and pid in room.rejoins:
                room.locked_peer, room.locked_rejoin = pid, room.rejoins[pid]
                for other in [q for q in room.peers.values() if q.id != pid]:  # anyone else still waiting
                    del room.peers[other.id]
                    await _quiet_send(other.sock, {"t": "error", "code": "already_used"})
                    await _quiet_close(other.sock, 4000)
                event("room_locked", room)
            if room.locked_peer is not None and room.locked_peer == pid:
                await sock.send({"t": "locked", "peer": pid})
            else:  # an id this room never had (the server restarted), or the room is locked to another device
                await sock.send({"t": "lock_failed", "peer": pid if isinstance(pid, str) else None})
        elif t == "close":
            await self.end(room, "closed")
            return False
        return True

    async def host_left(self, room: Room, sock: Socket) -> None:
        if room.host is sock and self.rooms.get(room.slug) is room:
            room.host, room.host_dropped_at = None, self.now()
            event("host_dropped", room, peers=len(room.peers))

    # ---- the browser ----------------------------------------------------------------------------------------
    async def join(self, sock: Socket, slug: str, rejoin: str | None) -> tuple[Room, Peer] | None:
        room = self.rooms.get(slug)
        if room is None:
            reason = self.tombstones.get(slug, ("not_found", 0, ""))[0]
            await sock.send({"t": "error", "code": reason})
            return None
        if room.host is None:
            await sock.send({"t": "error", "code": "host_offline"})
            return None
        now = self.now()
        while room.joins and room.joins[0] <= now - 3600:
            room.joins.popleft()
        if room.locked_peer is not None:
            if not (rejoin and room.locked_rejoin and hmac.compare_digest(rejoin.encode(), room.locked_rejoin.encode())):
                await sock.send({"t": "error", "code": "already_used"})
                return None
            pid = room.locked_peer  # the device that got in reconnects under its own id
            old = room.peers.pop(pid, None)
            if old is not None:
                await _quiet_close(old.sock, 4000)
            peer = Peer(pid, sock, room.locked_rejoin)
        else:
            if len(room.peers) >= self.s.max_browsers or len(room.joins) >= self.s.max_joins_per_hour:
                await sock.send({"t": "error", "code": "busy"})
                return None
            peer = Peer(f"p{room.next_peer}", sock, secrets.token_urlsafe(18))
            room.next_peer += 1
        room.joins.append(now)
        room.peers[peer.id] = peer
        room.rejoins[peer.id] = peer.rejoin
        await sock.send({"t": "joined", "peer": peer.id, "rejoin": peer.rejoin})
        await sock.send({"t": "ice", "iceServers": ice_servers(self.s, stun=room.stun)})
        await _quiet_send(room.host, {"t": "peer_joined", "peer": peer.id})
        event("peer_joined", room, peers=len(room.peers), joins=len(room.joins))
        return room, peer

    async def from_peer(self, room: Room, peer: Peer, msg: dict) -> bool:
        if room.peers.get(peer.id) is not peer or self.rooms.get(room.slug) is not room:
            return False
        t = msg.get("t")
        if t == "ping":
            await peer.sock.send({"t": "pong"})
        elif t == "signal" and "data" in msg and room.host is not None:
            await _quiet_send(room.host, {"t": "signal", "peer": peer.id, "data": msg["data"]})
        return True

    async def peer_left(self, room: Room, peer: Peer) -> None:
        if room.peers.get(peer.id) is peer:
            del room.peers[peer.id]
            if room.host is not None:
                await _quiet_send(room.host, {"t": "peer_left", "peer": peer.id})
            event("peer_left", room, peers=len(room.peers))

    # ---- ending -----------------------------------------------------------------------------------------------
    async def end(self, room: Room, reason: str) -> None:
        """Remove the room; open sockets get the reason and are closed."""
        if self.rooms.get(room.slug) is not room:
            return
        del self.rooms[room.slug]
        self.tombstones[room.slug] = (reason, self.now() + self.s.tombstone_s, room)
        for p in list(room.peers.values()):
            await _quiet_send(p.sock, {"t": "error", "code": reason})
            await _quiet_close(p.sock)
        room.peers.clear()
        if room.host is not None:
            if reason != "closed":
                await _quiet_send(room.host, {"t": "error", "code": reason})
            await _quiet_close(room.host)
            room.host = None
        event("room_end", room, reason=reason, rooms=len(self.rooms))

    async def sweep(self) -> None:
        """Expire rooms (nobody got in in time; the PC gone for 2 min) and forget old tombstones and IP counters."""
        now = self.now()
        for room in list(self.rooms.values()):
            if room.host is None and room.host_dropped_at is not None and now - room.host_dropped_at >= self.s.host_grace_s:
                await self.end(room, "host_offline")
            elif room.locked_peer is None and now >= room.expires_at:
                await self.end(room, "expired")
        for slug, (_, until, _secret) in list(self.tombstones.items()):
            if now >= until:
                del self.tombstones[slug]
        for ip, q in list(self.ws_times.items()):
            while q and q[0] <= now - 60:
                q.popleft()
            if not q:
                del self.ws_times[ip]

    async def shutdown(self) -> None:
        for room in list(self.rooms.values()):
            await self.end(room, "host_offline")


async def _quiet_send(sock: Socket | None, msg: dict) -> None:
    if sock is None:
        return
    try:
        await sock.send(msg)
    except Exception:  # the other side is gone; its own handler cleans up
        pass


async def _quiet_close(sock: Socket, code: int = 1000) -> None:
    try:
        await sock.close(code)
    except Exception:
        pass
