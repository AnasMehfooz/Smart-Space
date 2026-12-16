"""Share and Receive (BE-70 Same Wi-Fi, BE-71 Anywhere): sessions, peers, offers, uploads, history, and the share
server's life. Anywhere is a second transport for the same sessions (app/services/share_anywhere.py).

Sessions live in memory only: codes, keys and cookies are never written to disk, and a backend restart ends every
session. Only the history of transfers goes into the database (`share_transfers`). The LAN share server
(app/share_server.py) runs only while at least one Same Wi-Fi session is open.

Never log codes, keys, cookies, tokens, file names or file contents: log the session id, the slug and byte counts.
"""

from __future__ import annotations

import errno
import hmac
import os
import re
import secrets
import shutil
import socket
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.db import utcnow
from app.errors import AppError
from app.logging_setup import get_logger
from app.services.paths import is_within

if TYPE_CHECKING:
    from app.context import AppContext

log = get_logger("share")

TOPIC = "share"
LAN_TTL_S = 10 * 60            # a Same Wi-Fi link works for 10 minutes until a device has connected
ANYWHERE_TTL_S = 60 * 60       # an Anywhere link works for 1 hour until a device has connected
IDLE_TTL_S = 30 * 60           # an open session with no activity for 30 minutes closes itself
HOLD_S = 90                    # a held share (the app's popup is open) ends this long after the app's last keepalive
TOMBSTONE_S = 60 * 60          # an expired session answers 410 (not 404) for this long
MAX_CODE_ATTEMPTS = 5          # wrong codes (or keys) per session, then the session is locked
MAX_AUTH_FAILS = 3             # Anywhere: failed authentications per session, then the session is locked
WRONG_CODE_DELAY_S = 1.0       # per-IP delay after each wrong code
MAX_FILES_PER_SESSION = 500
MAX_PEERS_PER_SESSION = 20     # devices that may sit in "waiting for the PC" at the same time
SLUG_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i: the link is typed on another PC
LAN_SLUG_LEN = 4
ANYWHERE_SLUG_LEN = 8          # the link goes through our server, so the slug is longer than on the Wi-Fi
RECEIVED_DIR = "Received"
SWEEP_INTERVAL_S = 2.0
DOWNLOAD_CHUNK = 256 * 1024
UPLOAD_CHUNK_MAX = 4 * 1024 * 1024       # the page sends 4 MB chunks
DISK_RESERVE = 1024 ** 3                 # an offer must leave 1 GB free
MAX_FILES_PER_OFFER = 500
MAX_FILE_BYTES = 1 << 40
MAX_OFFERS_PER_PEER = 100

OPEN = ("waiting", "connected", "locked")


# Interfaces that are not the Wi-Fi/Ethernet the other device is on (section 7 of the spec).
VIRTUAL_ADAPTERS = ("vethernet", "virtualbox", "vmware", "wsl", "docker", "hyper-v", "loopback", "bluetooth")
PRIVATE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")


def lan_addresses() -> tuple[list[str], str | None]:
    """The PC's private IPv4 addresses on interfaces that are up (virtual adapters skipped where possible), and the
    preferred one: the address of the interface with the default route, else the first."""
    import ipaddress

    import psutil

    nets = [ipaddress.ip_network(n) for n in PRIVATE_NETS]
    try:
        stats = psutil.net_if_stats()
        all_addrs = psutil.net_if_addrs()
    except (OSError, RuntimeError):
        return [], None
    out: list[str] = []
    for name, addrs in all_addrs.items():
        if any(v in name.lower() for v in VIRTUAL_ADAPTERS):
            continue
        st = stats.get(name)
        if st is None or not st.isup:
            continue
        for a in addrs:
            if a.family != socket.AF_INET:
                continue
            try:
                ip = ipaddress.ip_address(a.address)
            except ValueError:
                continue
            if any(ip in n for n in nets) and a.address not in out:
                out.append(a.address)
    preferred = None
    try:  # the default-route trick: a UDP "connect" picks the outgoing interface and sends nothing
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        if ip in out:
            preferred = ip
    except OSError:
        pass
    return out, preferred or (out[0] if out else None)


# ---- safe names for received files (the name comes from another device; Part B uses the same rules) ------------
_UNSAFE_CHARS = re.compile(r'[<>:"|?*]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_NAME_CHARS = 200
WIN_MAX_PATH = 250   # a little below MAX_PATH (260)


def safe_name(raw: str) -> str:
    """A file name that is safe to create in Received/: only the last path part; no control or invisible format
    characters (bidi overrides), no <>:"|?*; no trailing dots/spaces; never "", "." or ".." (-> "file"); Windows
    reserved names (CON, COM1.txt...) get a "_" in front; at most 200 characters, keeping the extension."""
    name = re.split(r"[\\/]", str(raw))[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp"))
    name = _UNSAFE_CHARS.sub("", name).strip().rstrip(". ")
    if name in ("", ".", ".."):
        name = "file"
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED:
        name = "_" + name
    return fit_name(name, MAX_NAME_CHARS)


def name_len(s: str) -> int:
    """Length the file system counts: UTF-16 units on Windows (an emoji is 2), bytes elsewhere."""
    return len(s.encode("utf-16-le")) // 2 if os.name == "nt" else len(s.encode("utf-8", "surrogatepass"))


def fit_name(name: str, max_len: int) -> str:
    """Shorten a name to max_len (in name_len units), keeping its extension (if it has a sensible one). Cuts whole
    code points, so a surrogate pair is never split."""
    if name_len(name) <= max_len:
        return name or "file"
    stem, ext = os.path.splitext(name)
    if not ext or len(ext) > 20 or name_len(ext) >= max_len // 2:
        stem, ext = name, ""
    budget = max(1, max_len - name_len(ext))
    while stem and name_len(stem) > budget:
        stem = stem[:-1]
    return (stem.rstrip(". ") or "file") + ext


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class SharedFile:
    """A file picked for a send session: a snapshot taken when it was added (re-checked before every download)."""
    index: int
    file_id: int
    rel_path: str
    name: str
    size: int
    mtime_ns: int


@dataclass
class Peer:
    id: str
    label: str
    ip: str | None
    cookie: str | None = None
    resume_token: str | None = None
    connection: str | None = "lan"
    status: str = "waiting_approval"   # waiting_approval | allowed | denied


@dataclass
class Offer:
    """Receive: the files a device wants to send. The PC user accepts (allow) or declines (deny) it."""
    id: str
    peer_id: str
    files: list[dict[str, Any]]        # {name (safe), size, last_modified_ms}
    total_bytes: int
    status: str = "waiting_approval"   # waiting_approval | allowed | denied


@dataclass
class Upload:
    id: str
    peer_id: str
    offer_id: str
    name: str                          # already a safe name
    size: int
    last_modified_ms: int | None
    part_path: Path
    received: int = 0
    status: str = "waiting"            # waiting | uploading | done | failed | cancelled
    saved_rel_path: str | None = None
    transfer_id: int | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    pieces: set[int] = field(default_factory=set, repr=False)  # Anywhere: the 1 MiB pieces already written


MAX_SENT_RANGES = 64  # disjoint slices remembered per device and file (a flood of tiny Range requests stays cheap)


NO_ROW_SLICES_TTL_S = 30.0  # slices sent with no download running count into a new one only if this recent


def merge_range(ranges: list[list[int]], a: int, b: int) -> list[list[int]]:
    """[start, end) ranges with a..b added, sorted and merged. At most MAX_SENT_RANGES: past that the smallest
    other range is forgotten (the new slice belongs to a running download, so it is kept)."""
    merged: list[list[int]] = []
    for r in sorted([*ranges, [a, b]]):
        if merged and r[0] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], r[1])
        else:
            merged.append(list(r))
    while len(merged) > MAX_SENT_RANGES:
        merged.remove(min((r for r in merged if not (r[0] <= a and b <= r[1])), key=lambda r: r[1] - r[0]))
    return merged


@dataclass
class Transfer:
    """One row of share_transfers while it runs (progress is kept here, the row is updated at the end)."""
    id: int
    session_id: str
    peer_id: str
    direction: str
    size: int
    bytes_done: int = 0
    status: str = "in_progress"
    key: str = ""  # its key in ShareSession.transfers
    last_bytes_at: float = field(default_factory=time.monotonic)
    last_emit: float = 0.0
    paused: bool = False


@dataclass
class ShareSession:
    id: str
    mode: str                          # lan | anywhere
    direction: str                     # send | receive
    slug: str
    key: str
    code: str | None
    host: str | None                   # the PC's address on the Wi-Fi when the session was made
    created_at: float
    expires_at: float
    files: dict[int, SharedFile] = field(default_factory=dict)   # by stable index (indices are never reused)
    next_index: int = 0
    failed_code_attempts: int = 0
    status: str = "waiting"            # waiting | connected | locked | closed | expired
    peers: dict[str, Peer] = field(default_factory=dict)
    offers: dict[str, Offer] = field(default_factory=dict)
    uploads: dict[str, Upload] = field(default_factory=dict)
    transfers: dict[str, Transfer] = field(default_factory=dict)  # key: "send:<peer>:<index>" or "recv:<upload>"
    # "send:<peer>:<index>" -> byte ranges sent for the running download, or (no download running) by lone Range
    # requests in the last NO_ROW_SLICES_TTL_S seconds, e.g. a segmented downloader that fetches the end first
    sent_ranges: dict[str, list[list[int]]] = field(default_factory=dict)
    sent_at: dict[str, float] = field(default_factory=dict)
    downloads_ended: dict[str, int] = field(default_factory=dict)  # per key; a stream begun before the last end
    #                                                                 counts for nothing
    last_activity: float = field(default_factory=time.time)
    ended_at: float | None = None
    # encrypted shares: "local" = the same network only (no STUN, the files never leave it), "internet" = anywhere
    network: str = "internet"
    hold: bool = False                 # lives while the app keeps it (keepalive), not by a fixed link time

    @property
    def is_open(self) -> bool:
        return self.status in OPEN

    def allowed_peer(self) -> Peer | None:
        return next((p for p in self.peers.values() if p.status == "allowed"), None)


class ShareService:
    def __init__(self, ctx: "AppContext"):
        self.ctx = ctx
        self.db = ctx.db
        self._lock = threading.RLock()
        self._sessions: dict[str, ShareSession] = {}   # open sessions + expired tombstones
        self._by_slug: dict[str, ShareSession] = {}
        self.pc_name = socket.gethostname() or "this PC"
        self.part_dir = ctx.cfg.tmp_dir / "share"
        self.part_dir.mkdir(parents=True, exist_ok=True)
        self.wrong_code_delay = WRONG_CODE_DELAY_S
        self.server_port: int | None = None
        self.app = None                 # the share server's FastAPI app (built on first use)
        self._server = None
        self._server_task = None
        self._sweeper = None
        self._stop_task = None
        self._last_lan_end = 0.0  # time.monotonic() when a Same Wi-Fi share last ended (the stop grace counts from it)
        self._server_lock = None
        self._ip_next: dict[str, float] = {}
        from app.services.keep_awake import KeepAwake
        from app.services.share_anywhere import AnywhereService

        self.anywhere = AnywhereService(self)
        self.keep_awake = KeepAwake()
        self._cleanup_old_parts()

    # ---- helpers ----------------------------------------------------------------------------------------
    def emit(self, sess: ShareSession, event: str, **data: Any) -> None:
        self.ctx.bus.publish(TOPIC, event, {"session_id": sess.id, **data})

    def _new_slug(self, length: int) -> str:
        while True:
            slug = "".join(secrets.choice(SLUG_ALPHABET) for _ in range(length))
            if slug not in self._by_slug:
                return slug

    def _cleanup_old_parts(self) -> None:
        """On start: unfinished uploads from earlier runs. Sessions live in memory only, so no .part file can be
        resumed after a restart; all of them go (the spec asks for those older than 24 h, a subset)."""
        from app.services.purge import safe_unlink

        for p in self.part_dir.glob("*.part"):
            try:
                safe_unlink(self.ctx, p)
            except (OSError, PermissionError):
                pass

    # ---- files ------------------------------------------------------------------------------------------
    def _snapshot(self, sess: ShareSession, file_ids: list[int]) -> list[SharedFile]:
        """Check each id is a file of the workspace (known, on disk, inside the root, not excluded) and take a
        snapshot of its size and mtime. Anything else is FILE_NOT_FOUND."""
        root = self.ctx.workspace.require_root()
        matcher = self.ctx.workspace.matcher()
        out: list[SharedFile] = []
        seen = {f.file_id for f in sess.files.values()}
        for fid in file_ids:
            fid = int(fid)
            if fid in seen:
                continue
            seen.add(fid)
            row = self.db.query_one("SELECT id, rel_path, name, status FROM files WHERE id = ?", (fid,))
            if row is None or row["status"] == "deleted" or matcher.matches(row["rel_path"]):
                raise AppError("FILE_NOT_FOUND", f"File {fid} does not exist", details={"file_id": fid})
            st = self.check_file(row["rel_path"])
            if st is None:
                raise AppError("FILE_NOT_FOUND", f"File {fid} is no longer on disk", details={"file_id": fid})
            out.append(SharedFile(-1, fid, row["rel_path"], row["name"], st.st_size, st.st_mtime_ns))
        if len(sess.files) + len(out) > MAX_FILES_PER_SESSION:
            raise AppError("VALIDATION_ERROR", f"At most {MAX_FILES_PER_SESSION} files per share")
        return out

    def check_file(self, rel_path: str) -> os.stat_result | None:
        """stat() of a workspace file if it is still a regular file inside the root (symlinks resolved) and not in
        the app's own data folder; else None."""
        root = self.ctx.workspace.root()
        if root is None:
            return None
        try:
            root_r = root.resolve()
            path = (root_r / rel_path).resolve()
            if not path.is_relative_to(root_r) or is_within(path, self.ctx.cfg.data_dir):
                return None
            if not path.is_file():
                return None
            return path.stat()
        except (OSError, RuntimeError, ValueError):
            return None

    def resolve_file(self, rel_path: str) -> Path:
        return (self.ctx.workspace.require_root().resolve() / rel_path).resolve()

    # ---- sessions ---------------------------------------------------------------------------------------
    def create(self, mode: str, direction: str, file_ids: list[int] | None, host: str | None,
               network: str = "internet", hold: bool = False) -> ShareSession:
        """Make a session in memory (the caller starts the share server). Validates everything first."""
        if mode not in ("lan", "anywhere"):
            raise AppError("VALIDATION_ERROR", "mode must be 'lan' or 'anywhere'")
        if network not in ("local", "internet"):
            raise AppError("VALIDATION_ERROR", "network must be 'local' or 'internet'")
        if direction not in ("send", "receive"):
            raise AppError("VALIDATION_ERROR", "direction must be 'send' or 'receive'")
        self.ctx.workspace.require_root()
        if direction == "send" and not file_ids:
            raise AppError("VALIDATION_ERROR", "Pick at least one file to share")
        if direction == "receive" and file_ids:
            raise AppError("VALIDATION_ERROR", "A receive session has no files")
        now = time.time()
        with self._lock:
            lan = mode == "lan"
            sess = ShareSession(
                id=uuid.uuid4().hex, mode=mode, direction=direction,
                slug=self._new_slug(LAN_SLUG_LEN if lan else ANYWHERE_SLUG_LEN),
                key=secrets.token_urlsafe(18),  # 144 bits; Anywhere: the only secret, in the link fragment
                code=f"{secrets.randbelow(10**6):06d}" if lan else None, host=host if lan else None,
                created_at=now, expires_at=now + (HOLD_S if hold else LAN_TTL_S if lan else ANYWHERE_TTL_S),
                network=network, hold=hold)
            for sf in self._snapshot(sess, list(file_ids or [])):
                sf.index = sess.next_index
                sess.next_index += 1
                sess.files[sf.index] = sf
            self._sessions[sess.id] = sess
            self._by_slug[sess.slug] = sess
        log.info("share_session_created", session_id=sess.id, slug=sess.slug, mode=mode, direction=direction,
                 files=len(sess.files))
        return sess

    def new_slug_for(self, sess: ShareSession) -> None:
        """Anywhere: the connection server already has a room with this slug; take another one."""
        with self._lock:
            if self._by_slug.get(sess.slug) is sess:
                del self._by_slug[sess.slug]
            sess.slug = self._new_slug(ANYWHERE_SLUG_LEN)
            self._by_slug[sess.slug] = sess

    def get(self, session_id: str) -> ShareSession:
        """For the main API: an open session, else SHARE_SESSION_NOT_FOUND (404) or SHARE_EXPIRED (410)."""
        self.sweep()
        with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None or sess.status == "closed":
            raise AppError("SHARE_SESSION_NOT_FOUND", "This share doesn't exist (anymore)")
        if sess.status == "expired":
            raise AppError("SHARE_EXPIRED", "This share has expired")
        return sess

    def open_sessions(self, mode: str | None = None) -> list[ShareSession]:
        with self._lock:
            return [s for s in self._sessions.values() if s.is_open and (mode is None or s.mode == mode)]

    def add_files(self, session_id: str, file_ids: list[int]) -> ShareSession:
        sess = self.get(session_id)
        if sess.direction != "send":
            raise AppError("VALIDATION_ERROR", "Files can only be added to a send session")
        if not file_ids:
            raise AppError("VALIDATION_ERROR", "file_ids is empty")
        with self._lock:
            for sf in self._snapshot(sess, file_ids):
                sf.index = sess.next_index
                sess.next_index += 1
                sess.files[sf.index] = sf
            sess.last_activity = time.time()
        self.anywhere.notify(sess)
        return sess

    def remove_file(self, session_id: str, file_id: int) -> ShareSession:
        sess = self.get(session_id)
        if sess.direction != "send":
            raise AppError("VALIDATION_ERROR", "Files can only be removed from a send session")
        with self._lock:
            hit = [i for i, f in sess.files.items() if f.file_id == file_id]
            if not hit:
                raise AppError("FILE_NOT_FOUND", f"File {file_id} is not in this share", details={"file_id": file_id})
            for i in hit:
                del sess.files[i]
            running = [t for t in sess.transfers.values() if sess.mode == "anywhere" and t.status == "in_progress"
                       and t.direction == "send" and t.key.rsplit(":", 1)[-1] in {str(i) for i in hit}]
        for t in running:  # Anywhere: its downloads end now (a paused one too: the device may never come back for it)
            self.finish_transfer(sess, t, "cancelled", error="cancelled")
        self.anywhere.notify(sess)
        return sess

    def keepalive(self, session_id: str) -> None:
        """POST /share/sessions/{id}/keepalive: the app still shows this share. A held share ends HOLD_S after the
        last one (the app was closed or crashed), so a link never outlives the app's popup."""
        sess = self.get(session_id)
        if sess.hold:
            with self._lock:
                sess.expires_at = max(sess.expires_at, time.time() + HOLD_S)

    def close(self, session_id: str) -> None:
        """DELETE /share/sessions/{id}: the "Done" or "Cancel" button."""
        with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None or sess.status == "closed":
            raise AppError("SHARE_SESSION_NOT_FOUND", "This share doesn't exist (anymore)")
        self._end(sess, "closed")

    def end_session(self, sess: ShareSession, status: str, reason: str | None = None) -> None:
        self._end(sess, status, reason)

    def _end(self, sess: ShareSession, status: str, reason: str | None = None) -> None:
        """Close or expire: cancel running transfers, delete unfinished .part files, tell the app."""
        from app.services.purge import safe_unlink

        with self._lock:
            if not sess.is_open:
                return
            sess.status = status
            sess.ended_at = time.time()
            if sess.mode == "lan":
                self._last_lan_end = time.monotonic()
            if status == "closed":
                self._sessions.pop(sess.id, None)
                if self._by_slug.get(sess.slug) is sess:
                    del self._by_slug[sess.slug]
            uploads = [u for u in sess.uploads.values() if u.status != "done"]
        self._cancel_uploads(sess, uploads, "cancelled")  # waits for a chunk being written
        with self._lock:  # read now: a chunk that was being written may have started a transfer meanwhile
            transfers = [t for t in sess.transfers.values() if t.status == "in_progress"]
        for t in transfers:
            self.finish_transfer(sess, t, "cancelled", error="cancelled")
        if sess.mode == "anywhere":
            self.anywhere.stop(sess)  # close the peer connections, remove the room, close the socket
        self.emit(sess, "session_closed" if status == "closed" else "session_expired",
                  **({"reason": reason} if reason else {}))
        log.info("share_session_ended", session_id=sess.id, slug=sess.slug, status=status, reason=reason)

    def _cancel_uploads(self, sess: ShareSession, uploads: list[Upload], reason: str) -> None:
        """Cancel unfinished uploads: under each upload's lock (so a chunk being written finishes first), delete
        the .part and end its history row."""
        from app.services.purge import safe_unlink

        for u in uploads:
            with u.lock:
                if u.status == "done":
                    continue
                u.status = "cancelled"
                try:
                    safe_unlink(self.ctx, u.part_path)
                except (OSError, PermissionError):
                    log.warning("share_part_delete_failed", session_id=sess.id)
                t = sess.transfers.get(f"recv:{u.id}")
            if t is not None:
                self.finish_transfer(sess, t, "cancelled", error=reason)

    def sweep(self, now: float | None = None) -> None:
        """Expire links nobody used in time, close idle sessions and forget old tombstones. Cheap: called on every
        lookup and by the share server's background task."""
        now = time.time() if now is None else now
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            if s.hold and s.is_open:
                # held by the app's keepalive only: no link time and no idle time of its own
                if now >= s.expires_at:
                    self._end(s, "expired", "link_expired" if s.status == "waiting" else "app_closed")
                continue
            if s.status in ("waiting", "locked") and now >= s.expires_at:
                self._end(s, "expired", "link_expired")
            elif s.status == "connected" and s.allowed_peer() is None and now >= s.expires_at + LAN_TTL_S:
                # devices joined but the PC never allowed one: unlocking or offering doesn't keep it open forever
                self._end(s, "expired", "link_expired")
            elif s.status == "connected" and now - s.last_activity >= IDLE_TTL_S:
                self._end(s, "expired", "idle")
            elif s.status == "expired" and s.ended_at is not None and now - s.ended_at >= TOMBSTONE_S:
                with self._lock:
                    self._sessions.pop(s.id, None)
                    if self._by_slug.get(s.slug) is s:
                        del self._by_slug[s.slug]

    # ---- network, approval --------------------------------------------------------------------------------
    @property
    def port(self) -> int:
        """The share server's real port while it runs, else the one it will try first."""
        return self.server_port or self.ctx.cfg.share_port

    def network(self) -> dict[str, Any]:
        addresses, preferred = lan_addresses()
        return {"addresses": addresses, "preferred": preferred, "port": self.port, "connected": bool(preferred),
                "pc_name": self.pc_name, "anywhere": self.anywhere.status()}

    async def open_session(self, mode: str, direction: str, file_ids: list[int] | None, network: str = "internet",
                           hold: bool = False) -> ShareSession:
        """POST /share/sessions: validate, make the session, then start the share server if it isn't running (Same
        Wi-Fi) or host the session's room on the connection server (Anywhere; the PC only connects out)."""
        if mode == "anywhere" and self.anywhere.pc is not None and not self.ctx.settings.get("sharing_enabled"):
            # GDPR: the tunnel is Cloudflare's; the user turns sharing on after the app said what Cloudflare sees
            raise AppError("SHARING_OFF", "Turn on sharing in Smart Space first")
        if mode == "lan":
            _, preferred = lan_addresses()
            if not preferred:
                raise AppError("NO_NETWORK", "Connect to Wi-Fi to share")
        else:
            preferred = None
        sess = self.create(mode, direction, file_ids, preferred, network, hold)
        try:
            if mode == "lan":
                await self.ensure_server()
            else:
                await self.anywhere.open(sess)
        except BaseException:
            self._end(sess, "closed")
            raise
        return sess

    async def close_session(self, session_id: str) -> None:
        self.close(session_id)
        await self.stop_server_if_idle()

    # ---- the LAN share server ---------------------------------------------------------------------------
    def _bind(self) -> socket.socket:
        """Listen on SS_SHARE_PORT (8731) if it is free, else on any free port. On Windows the port is taken with
        SO_EXCLUSIVEADDRUSE so no other program can listen on it at the same time."""
        host, preferred = self.ctx.cfg.share_host, self.ctx.cfg.share_port
        last: OSError | None = None
        for port in ([preferred, 0] if preferred else [0]):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind((host, port))
                sock.set_inheritable(True)
                return sock
            except OSError as e:
                last = e
                sock.close()
        raise AppError("INTERNAL_ERROR", "Couldn't open a port for sharing",
                       details={"reason": last.__class__.__name__ if last else None})

    async def ensure_server(self) -> None:
        """Start the share server (a second uvicorn.Server in this event loop) unless it already runs."""
        import asyncio

        if self._server_lock is None:
            self._server_lock = asyncio.Lock()
        async with self._server_lock:
            if self._server is not None and self._server_task is not None and not self._server_task.done():
                return
            from app.share_server import ShareServer, create_share_app

            if self.app is None:
                self.app = create_share_app(self)
            sock = self._bind()
            server = ShareServer(self.app)
            task = asyncio.create_task(server.serve(sockets=[sock]), name="share-server")
            for _ in range(100):  # up to 5 s
                if server.started or task.done():
                    break
                await asyncio.sleep(0.05)
            if not server.started:
                server.should_exit = True
                sock.close()
                raise AppError("INTERNAL_ERROR", "The share server didn't start")
            self._server, self._server_task = server, task
            self.server_port = int(sock.getsockname()[1])
            self._sweeper = asyncio.create_task(self._sweep_loop(), name="share-sweeper")
            log.info("share_server_started", port=self.server_port)

    @property
    def server_running(self) -> bool:
        return self._server is not None and self._server_task is not None and not self._server_task.done()

    async def _sweep_loop(self) -> None:
        import asyncio

        while True:
            await asyncio.sleep(SWEEP_INTERVAL_S)
            try:
                self.sweep()
                self.check_paused()
                self._prune_ip_waits()
            except Exception as e:  # no traceback: it could carry a path
                log.warning("share_sweep_failed", error=e.__class__.__name__)
            if not self.open_sessions("lan"):
                left = self._grace_left()
                if left > 0:  # let open pages see "expired" / "stopped" for the grace after the last share ended
                    await asyncio.sleep(left)
                    continue
                break
        await self._stop_server()

    async def stop_server_if_idle(self) -> None:
        """Stop the share server once no Same Wi-Fi share is open, after a short grace in which open share pages
        learn that their share was stopped (the closed links answer 404, nothing else is served)."""
        import asyncio

        if self.open_sessions("lan"):
            return
        if self.ctx.cfg.share_stop_grace_s <= 0:
            await self._stop_server()
        elif self._stop_task is None or self._stop_task.done():
            self._stop_task = asyncio.create_task(self._stop_later(), name="share-server-stop")

    def _grace_left(self) -> float:
        return self.ctx.cfg.share_stop_grace_s - (time.monotonic() - self._last_lan_end)

    async def _stop_later(self) -> None:
        """Stop the server once no share is open and the last one ended at least the grace ago."""
        import asyncio

        while not self.open_sessions("lan"):  # a new share started meanwhile keeps the server
            left = self._grace_left()
            if left <= 0:
                await self._stop_server()
                return
            await asyncio.sleep(left)

    async def _stop_server(self) -> None:
        import asyncio

        server, task, sweeper = self._server, self._server_task, self._sweeper
        if server is None:
            return
        self._server = self._server_task = self._sweeper = None
        self.server_port = None
        server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except (asyncio.TimeoutError, Exception):
                server.force_exit = True
        if sweeper is not None and sweeper is not asyncio.current_task():
            sweeper.cancel()
        log.info("share_server_stopped")

    async def aclose(self) -> None:
        """Backend shutdown: end every session and stop the share server."""
        if self._stop_task is not None:
            self._stop_task.cancel()
        for s in self.open_sessions():
            self._end(s, "closed")
        await self.anywhere.aclose()
        await self._stop_server()
        self.keep_awake.close()

    # ---- devices (called by the share server) ----------------------------------------------------------
    def by_slug(self, slug: str) -> ShareSession:
        """The session behind a /s/{slug} link: 404 for unknown or closed (never says whether a slug existed),
        410 for expired, 423 for locked."""
        self.sweep()
        with self._lock:
            sess = self._by_slug.get(slug)
        if sess is None or sess.status == "closed" or sess.mode != "lan":
            raise AppError("NOT_FOUND", "Not found")
        if sess.status == "expired":
            raise AppError("SHARE_EXPIRED", "This link has expired")
        if sess.status == "locked":
            raise AppError("SHARE_LOCKED", "Too many wrong codes. This link is closed.")
        return sess

    def peer_for(self, sess: ShareSession, cookie: str | None) -> Peer | None:
        if not cookie:
            return None
        found = None
        with self._lock:
            peers = list(sess.peers.values())
        for p in peers:  # compare every one, in constant time
            if p.cookie and hmac.compare_digest(p.cookie.encode(), cookie.encode()):
                found = p
        return found

    def add_peer(self, sess: ShareSession, label: str, ip: str | None) -> Peer:
        """A device unlocked the link (right code or key): it now waits for Allow on this PC. Same Wi-Fi devices
        get a cookie; Anywhere devices (authenticated inside the encrypted channel) get a resume_token instead,
        and their connection ("direct" or "relay") is known a moment later."""
        with self._lock:
            if not sess.is_open or sess.status == "locked":
                raise AppError("NOT_FOUND", "Not found")
            if sess.allowed_peer() is not None or len(sess.peers) >= MAX_PEERS_PER_SESSION:
                raise AppError("SHARE_ALREADY_USED", "This link is already used by another device")
            if sess.mode == "lan":
                peer = Peer(uuid.uuid4().hex, label, ip, cookie=secrets.token_urlsafe(32))
            else:
                peer = Peer(uuid.uuid4().hex, label, None, resume_token=secrets.token_urlsafe(32), connection=None)
            sess.peers[peer.id] = peer
            if sess.status == "waiting":
                sess.status = "connected"
        self.emit(sess, "peer_joined", peer={"id": peer.id, "label": peer.label, "status": peer.status,
                                              "connection": peer.connection})
        log.info("share_peer_joined", session_id=sess.id, slug=sess.slug)
        return peer

    def peer_by_resume_token(self, sess: ShareSession, token: str | None) -> Peer | None:
        """Anywhere: the device that got this resume_token in this session (it reconnects: no second Allow)."""
        if not token:
            return None
        found = None
        with self._lock:
            peers = list(sess.peers.values())
        for p in peers:  # compare every one, in constant time
            if p.resume_token and hmac.compare_digest(p.resume_token.encode(), token.encode()):
                found = p
        return found

    def auth_failed(self, sess: ShareSession) -> int:
        """Anywhere: a device failed the authentication (wrong key, or someone in the middle). The 3rd failure
        locks the session: code_locked, and its room is closed. Returns the attempts left."""
        with self._lock:
            sess.failed_code_attempts += 1
            left = MAX_AUTH_FAILS - sess.failed_code_attempts
            lock_now = left <= 0 and sess.status in ("waiting", "connected")
            if lock_now:
                sess.status = "locked"
        if lock_now:
            self.anywhere.stop(sess)  # nobody can try again: the link is closed
            self.emit(sess, "code_locked")
            log.warning("share_code_locked", session_id=sess.id, slug=sess.slug)
        return max(0, left)

    def set_connection(self, sess: ShareSession, peer: Peer, connection: str) -> None:
        """Anywhere: the device reported whether it is connected directly or through the relay."""
        if connection not in ("direct", "relay") or peer.connection == connection:
            return
        peer.connection = connection
        self.emit(sess, "peer_connection", peer_id=peer.id, connection=connection)

    def wrong_code(self, sess: ShareSession, ip: str | None) -> int:
        """Count a wrong code or key; the 5th locks the session. Returns the attempts left."""
        import time as _t

        with self._lock:
            sess.failed_code_attempts += 1
            left = MAX_CODE_ATTEMPTS - sess.failed_code_attempts
            lock_now = left <= 0 and sess.status in ("waiting", "connected")
            if lock_now:
                sess.status = "locked"
            if ip:
                self._ip_next[ip] = _t.monotonic() + self.wrong_code_delay
        if lock_now:
            self.emit(sess, "code_locked")
            log.warning("share_code_locked", session_id=sess.id, slug=sess.slug)
        return max(0, left)

    def device_state(self, sess: ShareSession, peer: Peer) -> dict[str, Any]:
        """GET /s/{slug}/state: what the device's page needs. File names only after Allow."""
        out: dict[str, Any] = {"pc_name": self.pc_name, "direction": sess.direction, "peer_status": peer.status,
                               "session_status": sess.status}
        with self._lock:
            if sess.direction == "send":
                if peer.status == "allowed":
                    out["files"] = [{"index": f.index, "name": f.name, "size_bytes": f.size}
                                    for f in sess.files.values()]
            else:
                out["offers"] = [{"offer_id": o.id, "status": o.status, "total_bytes": o.total_bytes,
                                  "files": [{"name": f["name"], "size_bytes": f["size"]} for f in o.files]}
                                 for o in sess.offers.values() if o.peer_id == peer.id]
                out["uploads"] = [{"upload_id": u.id, "offer_id": u.offer_id, "name": u.name, "size_bytes": u.size,
                                   "received": u.received, "status": u.status}
                                  for u in sess.uploads.values() if u.peer_id == peer.id]
        return out

    # ---- send: downloads --------------------------------------------------------------------------------
    def verify_shared_file(self, sf: SharedFile) -> tuple[Path, os.stat_result]:
        """Right before a download: the file must still be in the index, not excluded, a regular file inside the
        workspace, and unchanged since it was shared (size + mtime)."""
        row = self.db.query_one("SELECT rel_path, status FROM files WHERE id = ?", (sf.file_id,))
        if (row is None or row["status"] == "deleted" or row["rel_path"] != sf.rel_path
                or self.ctx.workspace.matcher().matches(sf.rel_path)):
            raise AppError("FILE_NOT_FOUND", "This file is no longer shared")
        st = self.check_file(sf.rel_path)
        if st is None:
            raise AppError("FILE_NOT_FOUND", "This file is no longer on the PC")
        if st.st_size != sf.size or st.st_mtime_ns != sf.mtime_ns:
            raise AppError("FILE_CHANGED", "This file changed on the PC. Ask them to share it again.")
        return self.resolve_file(sf.rel_path), st

    def read_piece(self, sess: ShareSession, sf: SharedFile, offset: int, length: int) -> bytes:
        """Anywhere: one piece of a shared file, read right after checking it is unchanged (size + mtime). Runs in a
        worker thread; the file is open only while it is read, so the user can still move or delete it."""
        f = self.open_shared(sess, sf, self.resolve_file(sf.rel_path))
        try:
            f.seek(offset)
            data = f.read(length)
        except OSError as e:
            log.warning("share_read_failed", session_id=sess.id, error=e.__class__.__name__)
            raise AppError("FILE_NOT_FOUND", "This file can't be read on the PC right now") from None
        finally:
            f.close()
        if len(data) != length:
            raise AppError("FILE_CHANGED", "This file changed on the PC. Ask them to share it again.")
        return data

    def open_shared(self, sess: ShareSession, sf: SharedFile, path: Path):
        """Open the file before the response starts, so a locked or vanished file gets a clean error (and nothing
        with its name or path reaches the log)."""
        try:
            f = open(path, "rb")
        except OSError as e:
            log.warning("share_open_failed", session_id=sess.id, error=e.__class__.__name__)
            raise AppError("FILE_NOT_FOUND", "This file can't be read on the PC right now") from None
        st = os.fstat(f.fileno())
        if st.st_size != sf.size or st.st_mtime_ns != sf.mtime_ns:
            f.close()
            raise AppError("FILE_CHANGED", "This file changed on the PC. Ask them to share it again.")
        return f

    def download_transfer(self, sess: ShareSession, peer: Peer, sf: SharedFile, start: int) -> None:
        """Make the history row for a download that starts at byte 0, if none is running for this device and file.
        Range requests that continue it (a resume, a segmented downloader, in any order) count into the same row;
        a Range request alone (a tail probe, a seek) makes no row."""
        key = f"send:{peer.id}:{sf.index}"
        with self._lock:
            t = sess.transfers.get(key)
            if start != 0 or (t is not None and t.status == "in_progress"):
                return
            if time.monotonic() - sess.sent_at.get(key, 0.0) > NO_ROW_SLICES_TTL_S:
                sess.sent_ranges.pop(key, None)  # old seeks or probes don't count into a new download
            self.start_transfer(sess, key, peer, sf.name, sf.size, file_id=sf.file_id)

    def start_send(self, sess: ShareSession, peer: Peer, sf: SharedFile) -> Transfer | None:
        """Anywhere: the running history row for this device and file, or a new one. Checked and made under the lock,
        so Deny, removing the file or ending the session can't slip in between (and miss the row). None if the
        device may not download it anymore."""
        key = f"send:{peer.id}:{sf.index}"
        with self._lock:
            if not sess.is_open or peer.status != "allowed" or sess.files.get(sf.index) is not sf:
                return None
            t = self._running_row(sess, key)
            return t if t is not None else self.start_transfer(sess, key, peer, sf.name, sf.size, file_id=sf.file_id)

    def cancel_send(self, sess: ShareSession, key: str) -> None:
        t = self._running_row(sess, key)
        if t is not None:
            self.finish_transfer(sess, t, "cancelled", error="cancelled")

    def _running_row(self, sess: ShareSession, key: str) -> Transfer | None:
        with self._lock:
            t = sess.transfers.get(key)
            return t if t is not None and t.status == "in_progress" else None

    def _count_sent(self, sess: ShareSession, key: str, size: int, a: int, b: int,
                    row: Transfer | None, ended: int = 0) -> Transfer | None:
        """Record bytes a..b-1 as sent to this device and update the running row (looked up now, so a stream that
        began before the row existed counts too). row is the download that was running when this stream began: once
        that one has ended, the stream counts for nothing. ended is sess.downloads_ended[key] when the stream began:
        once a download ended since, the stream may have fed it, so it counts for nothing either. Returns the row if
        the whole file has now been sent."""
        with self._lock:
            t = sess.transfers.get(key)
            if t is not None and t.status != "in_progress":
                t = None
            if (row is not None and t is not row) or sess.downloads_ended.get(key, 0) != ended:
                return None  # a stream of an earlier download
            ranges = sess.sent_ranges[key] = merge_range(sess.sent_ranges.get(key, []), a, b)
            sess.sent_at[key] = time.monotonic()
            if t is None:
                return None
            sent = sum(e - s for s, e in ranges)
            whole = ranges == [[0, size]]
        self.progress(sess, t, sent, force=whole)
        return t if whole else None

    def iter_file(self, sess: ShareSession, peer: Peer, f, sf: SharedFile, start: int, end: int):
        """The bytes start..end (inclusive) of the open file f, 256 KB at a time, counted as progress. Runs in a
        worker thread (Starlette iterates a sync generator in the thread pool and asks for the next chunk only after
        the last one was sent). Stops if the share is closed, the file is removed from it, or the PC declines the
        device."""
        key = f"send:{peer.id}:{sf.index}"
        with self._lock:  # taken when the request arrives, not when the first chunk is read
            row = self._running_row(sess, key)  # the download this stream belongs to, if one is running
            ended = sess.downloads_ended.get(key, 0)
        return self._iter_file(sess, peer, f, sf, start, end, key, row, ended)

    def _iter_file(self, sess: ShareSession, peer: Peer, f, sf: SharedFile, start: int, end: int, key: str,
                   row: Transfer | None, ended: int):
        try:
            f.seek(start)
            pos, remaining = start, end - start + 1
            while remaining > 0:
                if not sess.is_open or sess.files.get(sf.index) is not sf or peer.status != "allowed":
                    t = sess.transfers.get(key)
                    if t is not None:  # closed, removed from the share, or declined: the download ends here
                        self.finish_transfer(sess, t, "cancelled", error="cancelled")
                    return
                if row is None:  # a stream that began with no download running joins the first one it meets
                    row = self._running_row(sess, key)
                try:
                    chunk = f.read(min(DOWNLOAD_CHUNK, remaining))
                except OSError as e:
                    log.warning("share_read_failed", session_id=sess.id, error=e.__class__.__name__)
                    if row is not None:  # only this stream's own download failed
                        self.finish_transfer(sess, row, "failed", error="read_failed")
                    return
                if not chunk:
                    break
                # counted when handed out, so a resume after a drop lines up with what the device has
                done = self._count_sent(sess, key, sf.size, pos, pos + len(chunk), row, ended)
                yield chunk
                pos += len(chunk)
                remaining -= len(chunk)
                if done is not None:  # only once the completing chunk was really sent
                    self.finish_transfer(sess, done, "done")
        finally:
            f.close()

    # ---- receive: offers, chunked uploads, finish -------------------------------------------------------
    def disk_free(self, path: Path) -> int:
        return shutil.disk_usage(path).free

    def pending_upload_bytes(self) -> int:
        """Bytes still to come for uploads the PC already accepted (all open sessions)."""
        with self._lock:
            return sum(max(0, u.size - u.received) for s in self._sessions.values() if s.is_open
                       for u in s.uploads.values() if u.status in ("waiting", "uploading"))

    def check_disk(self, total: int) -> None:
        """total more bytes + what accepted uploads still need + 1 GB must fit on the workspace and tmp drives."""
        need = total + self.pending_upload_bytes() + DISK_RESERVE
        root = self.ctx.workspace.require_root()
        for d in {str(root), str(self.part_dir)}:
            free = self.disk_free(Path(d))
            if free < need:
                raise AppError("DISK_FULL", "Not enough space on the PC for these files",
                               details={"needed_bytes": need, "free_bytes": free})

    def make_offer(self, sess: ShareSession, peer: Peer, files: Any) -> Offer:
        """POST /s/{slug}/offer: the device wants to send these files; the PC user is asked to accept."""
        if sess.direction != "receive":
            raise AppError("NOT_FOUND", "Not found")
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES_PER_OFFER:
            raise AppError("VALIDATION_ERROR", f"Send 1 to {MAX_FILES_PER_OFFER} files at a time")
        clean: list[dict[str, Any]] = []
        for f in files:
            name, size, lm = (f.get("name"), f.get("size_bytes"), f.get("last_modified")) if isinstance(f, dict) \
                else (None, None, None)
            if (not isinstance(name, str) or not 0 < len(name) <= 1024 or isinstance(size, bool)
                    or not isinstance(size, int) or not 0 <= size <= MAX_FILE_BYTES
                    or (lm is not None and (isinstance(lm, bool) or not isinstance(lm, (int, float))))):
                raise AppError("VALIDATION_ERROR", "Each file needs a name, size_bytes and optionally last_modified")
            clean.append({"name": safe_name(name), "size": size,
                          "last_modified_ms": int(lm) if lm is not None and 0 < lm < 4102444800000 else None})
        total = sum(f["size"] for f in clean)
        self.check_disk(total)
        with self._lock:
            if not sess.is_open:
                raise AppError("NOT_FOUND", "Not found")
            mine = [o for o in sess.offers.values() if o.peer_id == peer.id]
            if len(mine) >= MAX_OFFERS_PER_PEER:
                raise AppError("VALIDATION_ERROR", "Too many offers")
            if any(o.status == "waiting_approval" for o in mine):
                # never swap the offer the PC user is looking at for another one
                raise AppError("OFFER_PENDING", "Wait until the PC answers the files you sent")
            offer = Offer(uuid.uuid4().hex, peer.id, clean, total)
            sess.offers[offer.id] = offer
            if peer.status == "allowed":
                sess.last_activity = time.time()
        self.emit(sess, "offer", peer_id=peer.id, offer_id=offer.id, total_bytes=total,
                  files=[{"name": f["name"], "size_bytes": f["size"]} for f in clean])
        log.info("share_offer", session_id=sess.id, files=len(clean), total_bytes=total)
        return offer

    def upload_for(self, sess: ShareSession, peer: Peer, upload_id: str) -> Upload:
        with self._lock:
            up = sess.uploads.get(upload_id)
        if up is None or up.peer_id != peer.id or up.status in ("cancelled", "failed"):
            raise AppError("NOT_FOUND", "Unknown upload")
        return up

    def write_chunk(self, sess: ShareSession, peer: Peer, up: Upload, offset: int, data: bytes) -> dict[str, Any]:
        """PUT /uploads/{id}?offset=N: append a chunk at exactly the bytes received so far (runs in a worker
        thread). The last chunk finishes the file."""
        with up.lock:
            if not sess.is_open or up.status in ("cancelled", "failed"):
                raise AppError("NOT_FOUND", "Unknown upload")
            if up.status == "done":
                return {"received": up.received, "size_bytes": up.size, "status": up.status}
            if offset != up.received:
                raise AppError("UPLOAD_OFFSET_MISMATCH", "Continue from the bytes the PC already has",
                               details={"received": up.received})
            if offset + len(data) > up.size:
                raise AppError("VALIDATION_ERROR", "More bytes than the file's size", details={"received": up.received})
            if not data and up.size:
                return {"received": up.received, "size_bytes": up.size, "status": up.status}
            t = sess.transfers.get(f"recv:{up.id}")
            if t is None:
                t = self.start_transfer(sess, f"recv:{up.id}", peer, up.name, up.size)
                up.transfer_id = t.id
                up.status = "uploading"
            try:
                with open(up.part_path, "r+b" if up.part_path.exists() else "w+b") as f:
                    f.seek(offset)
                    f.write(data)
                    f.truncate(offset + len(data))
                    if offset + len(data) == up.size:
                        f.flush()
                        os.fsync(f.fileno())
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise AppError("DISK_FULL", "The PC's disk is full") from None
                log.warning("share_chunk_write_failed", session_id=sess.id, error=e.__class__.__name__)
                raise AppError("INTERNAL_ERROR", "Couldn't save this part of the file") from None
            up.received = offset + len(data)
            self.progress(sess, t, up.received, force=up.received == up.size)
            if up.received == up.size:
                self._finish_upload(sess, up, t)
            return {"received": up.received, "size_bytes": up.size, "status": up.status}

    def received_dir(self) -> Path:
        """<workspace root>/Received, created if needed, and really inside the root (not a link elsewhere)."""
        root = self.ctx.workspace.require_root().resolve()
        d = root / RECEIVED_DIR
        d.mkdir(exist_ok=True)
        rd = d.resolve()
        if not rd.is_relative_to(root) or not rd.is_dir() or is_within(rd, self.ctx.cfg.data_dir):
            raise AppError("INTERNAL_ERROR", "The Received folder isn't usable")
        return rd

    def _reserve(self, folder: Path, name: str) -> Path:
        """name, else "name (1).ext", "name (2).ext"... created empty with O_EXCL, so nothing is ever overwritten."""
        if os.name == "nt":  # stay below MAX_PATH (260) even in a deep workspace folder; " (9999)" may be added
            name = fit_name(name, max(16, WIN_MAX_PATH - name_len(str(folder)) - 1 - 7))
        stem, ext = os.path.splitext(name)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        for i in range(10000):
            cand = folder / (name if i == 0 else f"{stem} ({i}){ext}")
            if not cand.resolve().is_relative_to(folder):
                raise AppError("INTERNAL_ERROR", "Unsafe file name")
            try:
                os.close(os.open(cand, flags, 0o644))
                return cand
            except FileExistsError:
                continue
        raise AppError("INTERNAL_ERROR", "Too many files with this name")

    def _finish_upload(self, sess: ShareSession, up: Upload, t: Transfer) -> None:
        """All bytes are there (shared with Part B): move the .part into Received/ under a safe, unused name, set
        the sender's mtime, write the history and let the watcher index it. Called with up.lock held."""
        from app.services.paths import rel_of
        from app.services.purge import safe_unlink

        peer = sess.peers.get(up.peer_id)
        if not sess.is_open or peer is None or peer.status != "allowed":
            # stopped or declined while the last chunk was written: like any unfinished file
            up.status = "cancelled"
            try:
                safe_unlink(self.ctx, up.part_path)
            except (OSError, PermissionError):
                pass
            self.finish_transfer(sess, t, "cancelled", error="cancelled")
            raise AppError("NOT_FOUND", "Not found")
        target: Path | None = None
        tmp: Path | None = None
        part_left = False
        try:
            folder = self.received_dir()
            target = self._reserve(folder, up.name)
            try:
                os.replace(up.part_path, target)  # same drive: atomic, replaces only our empty placeholder
            except OSError:
                # the data folder is on another drive: copy next to the target first, so a failed copy never
                # leaves a cut-off file under the real name, then swap it in
                tmp = folder / f".{up.id}.part~"
                shutil.copyfile(up.part_path, tmp)
                os.replace(tmp, target)
                tmp = None
                part_left = True  # the file is saved; the .part is removed below, best effort
            if up.last_modified_ms:
                try:
                    ns = up.last_modified_ms * 1_000_000
                    os.utime(target, ns=(ns, ns))
                except (OSError, OverflowError, ValueError):
                    pass
        except Exception as e:
            up.status = "failed"
            for leftover in (tmp, target):  # both were created by us for this upload
                if leftover is not None:
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError:
                        pass
            try:
                safe_unlink(self.ctx, up.part_path)
            except (OSError, PermissionError):
                pass
            self.finish_transfer(sess, t, "failed", error="save_failed")
            log.warning("share_save_failed", session_id=sess.id, error=e.__class__.__name__)
            if isinstance(e, AppError):
                raise
            if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                raise AppError("DISK_FULL", "The PC's disk is full") from None
            raise AppError("INTERNAL_ERROR", "Couldn't save the file") from None
        if part_left:
            try:
                safe_unlink(self.ctx, up.part_path)
            except (OSError, PermissionError):
                log.warning("share_part_delete_failed", session_id=sess.id)
        rel = rel_of(self.ctx.workspace.require_root().resolve(), target)
        up.status = "done"
        up.saved_rel_path = rel
        self.finish_transfer(sess, t, "done", saved_rel_path=rel)
        self._index_later(target)

    def _index_later(self, path: Path) -> None:
        """The watcher indexes the new file like any other; if it isn't running, ask the indexer directly."""
        try:
            if self.ctx.watcher.running():
                self.ctx.watcher.touch(str(path))
            elif self.ctx.workspace.was_scanned():
                threading.Thread(target=self.ctx.indexer.check_path, args=(path,), name="share-index",
                                 daemon=True).start()
        except Exception as e:
            log.warning("share_index_failed", error=e.__class__.__name__)

    def ip_wait(self, ip: str | None) -> float:
        """Seconds this IP still has to wait after its last wrong code."""
        if not ip:
            return 0.0
        with self._lock:
            until = self._ip_next.get(ip, 0.0)
        return max(0.0, until - time.monotonic())

    def _prune_ip_waits(self) -> None:
        now = time.monotonic()
        with self._lock:
            for ip in [ip for ip, t in self._ip_next.items() if t < now]:
                del self._ip_next[ip]

    def _peer(self, sess: ShareSession, peer_id: str) -> Peer:
        peer = sess.peers.get(peer_id)
        if peer is None:
            raise AppError("NOT_FOUND", "This device isn't part of the share")
        return peer

    def _waiting_offer(self, sess: ShareSession, peer: Peer, offer_id: str | None) -> Offer | None:
        """The offer this decision is about (call with self._lock held). With an offer_id it must be that device's
        and still waiting, else OFFER_CHANGED (the PC's screen is out of date)."""
        if offer_id is None:
            return next((o for o in sess.offers.values()
                         if o.peer_id == peer.id and o.status == "waiting_approval"), None)
        offer = sess.offers.get(offer_id)
        if offer is None or offer.peer_id != peer.id or offer.status != "waiting_approval":
            raise AppError("OFFER_CHANGED", "These files were already answered or withdrawn")
        return offer

    def allow(self, session_id: str, peer_id: str, offer_id: str | None = None) -> None:
        """Send: the device may download now. Receive: accept that device's waiting offer (or exactly offer_id)."""
        sess = self.get(session_id)
        if sess.status == "locked":
            raise AppError("SHARE_LOCKED", "Too many wrong codes. This link is closed.")
        with self._lock:
            peer = self._peer(sess, peer_id)
            if peer.status == "denied":
                raise AppError("VALIDATION_ERROR", "This device was already declined")
            other = sess.allowed_peer()
            if other is not None and other is not peer:
                raise AppError("SHARE_ALREADY_USED", "Another device is already connected to this share")
            offer = self._waiting_offer(sess, peer, offer_id)
            if offer is not None:
                self.check_disk(offer.total_bytes)  # earlier offers may have been accepted since this one came
            peer.status = "allowed"
            for p in sess.peers.values():  # one device per session: the others can't get in anymore
                if p is not peer and p.status == "waiting_approval":
                    p.status = "denied"
            if offer is not None:
                self._accept_offer(sess, offer)
            sess.last_activity = time.time()
        self.anywhere.notify(sess)
        log.info("share_peer_allowed", session_id=sess.id)

    def deny(self, session_id: str, peer_id: str, offer_id: str | None = None) -> None:
        """Send: the device can't download (a running download stops). Receive: decline its waiting offer; a device
        that was never allowed is declined with it."""
        sess = self.get(session_id)
        with self._lock:
            peer = self._peer(sess, peer_id)
            offer = self._waiting_offer(sess, peer, offer_id)
            if offer is not None:
                offer.status = "denied"
            if peer.status != "allowed" or offer is None:  # an allowed sender's later offer: only that offer
                peer.status = "denied"
            sess.last_activity = time.time()
            denied = peer.status == "denied"
            downloads = [t for t in sess.transfers.values() if denied and t.peer_id == peer.id
                         and t.direction == "send" and t.status == "in_progress"]
            uploads = [u for u in sess.uploads.values() if denied and u.peer_id == peer.id
                       and u.status in ("waiting", "uploading")]
        for t in downloads:  # its downloads stop now (iter_file also checks the peer between chunks)
            self.finish_transfer(sess, t, "cancelled", error="denied")
        self._cancel_uploads(sess, uploads, "denied")
        self.anywhere.notify(sess)
        log.info("share_peer_denied", session_id=sess.id)

    def _accept_offer(self, sess: ShareSession, offer: Offer) -> None:
        """Turn an accepted offer into uploads the device can PUT chunks to (call with self._lock held)."""
        offer.status = "allowed"
        for f in offer.files:
            uid = uuid.uuid4().hex
            sess.uploads[uid] = Upload(uid, offer.peer_id, offer.id, f["name"], f["size"],
                                       f.get("last_modified_ms"), self.part_dir / f"{uid}.part")

    # ---- transfers (history) ----------------------------------------------------------------------------
    def start_transfer(self, sess: ShareSession, key: str, peer: Peer, file_name: str, size: int,
                       file_id: int | None = None) -> Transfer:
        """Insert an in_progress history row and tell the app (transfer_started)."""
        with self.db.write() as conn:
            cur = conn.execute(
                "INSERT INTO share_transfers (mode, direction, peer_label, file_name, size_bytes, bytes_done, status, "
                "file_id, started_at) VALUES (?, ?, ?, ?, ?, 0, 'in_progress', ?, ?)",
                (sess.mode, sess.direction, peer.label, file_name, size, file_id, utcnow()))
            tid = int(cur.lastrowid)
        t = Transfer(tid, sess.id, peer.id, sess.direction, size, key=key)
        with self._lock:
            sess.transfers[key] = t
        self._update_awake()
        self.emit(sess, "transfer_started", transfer_id=tid, file_name=file_name, size_bytes=size,
                  direction=sess.direction, peer_label=peer.label, mode=sess.mode)
        return t

    def progress(self, sess: ShareSession, t: Transfer, bytes_done: int, force: bool = False) -> None:
        """Record progress; at most ~4 transfer_progress events per second per transfer."""
        now = time.monotonic()
        t.bytes_done = max(t.bytes_done, bytes_done)
        t.last_bytes_at = now
        t.paused = False
        sess.last_activity = time.time()
        if force or now - t.last_emit >= 0.25:
            t.last_emit = now
            self.emit(sess, "transfer_progress", transfer_id=t.id, bytes_done=t.bytes_done, size_bytes=t.size)

    def finish_transfer(self, sess: ShareSession, t: Transfer, status: str, error: str | None = None,
                        saved_rel_path: str | None = None) -> None:
        with self._lock:
            if t.status != "in_progress":
                return
            t.status = status
            if t.key.startswith("send:"):  # a later download from byte 0 starts afresh
                sess.sent_ranges.pop(t.key, None)
                sess.sent_at.pop(t.key, None)
                sess.downloads_ended[t.key] = sess.downloads_ended.get(t.key, 0) + 1
        self.db.execute(
            "UPDATE share_transfers SET status = ?, bytes_done = ?, error = ?, saved_rel_path = COALESCE(?, "
            "saved_rel_path), finished_at = ? WHERE id = ?",
            (status, t.bytes_done, error, saved_rel_path, utcnow(), t.id))
        self._update_awake()
        if status == "done":
            self.emit(sess, "transfer_done", transfer_id=t.id,
                      **({"saved_rel_path": saved_rel_path} if saved_rel_path else {}))
        else:
            self.emit(sess, "transfer_failed", transfer_id=t.id, error=error or status)
        log.info("share_transfer_ended", session_id=sess.id, transfer_id=t.id, status=status,
                 bytes_done=t.bytes_done, size_bytes=t.size)

    def _update_awake(self) -> None:
        """Keep the PC awake while any transfer runs (section 11)."""
        with self._lock:  # set while holding it: two threads can't apply their answers in the wrong order
            running = any(t.status == "in_progress" for s in self._sessions.values() for t in s.transfers.values())
            self.keep_awake.set(running)

    def pause_peer(self, sess: ShareSession, peer_id: str) -> None:
        """The device went offline: its running transfers are paused until it reconnects."""
        with self._lock:
            ts = [t for t in sess.transfers.values() if t.peer_id == peer_id and t.status == "in_progress"
                  and not t.paused]
            for t in ts:
                t.paused = True
        for t in ts:
            self.emit(sess, "transfer_paused", transfer_id=t.id, bytes_done=t.bytes_done)

    def check_paused(self, stall_s: float = 15.0) -> None:
        """transfer_paused when a running transfer got no bytes for 15 s (the device lost the connection)."""
        now = time.monotonic()
        for s in self.open_sessions():
            for t in list(s.transfers.values()):
                if t.status == "in_progress" and not t.paused and now - t.last_bytes_at >= stall_s:
                    t.paused = True
                    self.emit(s, "transfer_paused", transfer_id=t.id, bytes_done=t.bytes_done)

    def transfers(self, limit: int, offset: int, direction: str | None, mode: str | None) -> dict[str, Any]:
        where, params = [], []
        if direction:
            where.append("direction = ?")
            params.append(direction)
        if mode:
            where.append("mode = ?")
            params.append(mode)
        sql_where = ("WHERE " + " AND ".join(where)) if where else ""
        total = self.db.scalar(f"SELECT COUNT(*) FROM share_transfers {sql_where}", params) or 0
        rows = self.db.query(f"SELECT * FROM share_transfers {sql_where} ORDER BY started_at DESC, id DESC "
                             f"LIMIT ? OFFSET ?", [*params, limit, offset])
        return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}

    def clear_transfers(self) -> int:
        """DELETE /share/transfers: the history only (never files); rows of running transfers stay."""
        return self.db.execute("DELETE FROM share_transfers WHERE status != 'in_progress'").rowcount

    # ---- output -----------------------------------------------------------------------------------------
    def session_out(self, sess: ShareSession, port: int | None) -> dict[str, Any]:
        if sess.mode == "anywhere":  # the link the user sends; the key is only in its fragment
            url = qr_url = self.anywhere.link_url(sess)
        else:
            url = f"http://{sess.host}:{port}/s/{sess.slug}" if sess.host and port else None
            qr_url = f"{url}#k={sess.key}" if url else None
        with self._lock:
            files = [{"file_id": f.file_id, "name": f.name, "size_bytes": f.size} for f in sess.files.values()]
            peers = [{"id": p.id, "label": p.label, "status": p.status, "connection": p.connection}
                     for p in sess.peers.values()]
        return {
            "id": sess.id, "mode": sess.mode, "direction": sess.direction, "status": sess.status,
            "url": url, "qr_url": qr_url, "code": sess.code,
            "expires_at": _iso(sess.expires_at), "files": files, "peers": peers,
            "save_folder": RECEIVED_DIR if sess.direction == "receive" else None,
            "network": sess.network if sess.mode == "anywhere" else None, "hold": sess.hold,
            "link_ready": self.anywhere.link_ready_for(sess) if sess.mode == "anywhere" else True,
        }

    def check_code(self, sess: ShareSession, code: str | None, key: str | None) -> bool:
        """Constant-time check of the 6-digit code or the QR key."""
        ok = False
        if key:
            ok = hmac.compare_digest(key.encode(), sess.key.encode())
        elif code and sess.code:
            ok = hmac.compare_digest("".join(code.split()).encode(), sess.code.encode())
        return ok
