"""Share and Receive: sessions, peers, offers, uploads and history. The files travel over an encrypted WebRTC data
channel (app/services/share_anywhere.py), on the same Wi-Fi or through the PC's Cloudflare tunnel.

Sessions live in memory only: keys and tokens are never written to disk, and a backend restart ends every session.
Only the history of transfers goes into the database (`share_transfers`).

Never log keys, tokens, file names or file contents: log the session id, the slug and byte counts.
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
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.db.database import ns_to_iso, utcnow
from app.errors import AppError
from app.logging_setup import get_logger
from app.services.paths import is_within

if TYPE_CHECKING:
    from app.context import AppContext

log = get_logger("share")

TOPIC = "share"
LINK_TTL_S = 60 * 60           # a link works for 1 hour until a device has connected
IDLE_TTL_S = 30 * 60           # an open session with no activity for 30 minutes closes itself
HOLD_S = 90                    # a held share (the app's popup is open) ends this long after the app's last keepalive
TOMBSTONE_S = 60 * 60          # an expired session answers 410 (not 404) for this long
MAX_AUTH_FAILS = 3             # failed authentications per session, then the session is locked
MAX_FILES_PER_SESSION = 500
MAX_PEERS_PER_SESSION = 20     # devices that may sit in "waiting for the PC" at the same time
SLUG_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i: the link is typed on another PC
SLUG_LEN = 6  # the share's code: letters and digits, always both
RECEIVED_DIR = "Received"
DISK_RESERVE = 1024 ** 3                 # an offer must leave 1 GB free
MAX_FILES_PER_OFFER = 500
MAX_FILE_BYTES = 1 << 40
MAX_OFFERS_PER_PEER = 100

OPEN = ("waiting", "connected", "locked")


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
    resume_token: str | None = None    # the device reconnects with it (no second Allow)
    connection: str | None = None      # "direct" or "relay", reported by the device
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
    direction: str                     # send | receive
    slug: str
    key: str                           # the only secret, in the link's fragment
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
    last_activity: float = field(default_factory=time.time)
    ended_at: float | None = None
    # "local" = the same network only (no STUN, the files never leave it), "internet" = anywhere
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
            if slug.isalpha() or slug.isdigit():
                continue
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
        self.ctx.workspace.require_root()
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
    def create(self, direction: str, file_ids: list[int] | None, network: str = "internet",
               hold: bool = False) -> ShareSession:
        """Make a session in memory (the caller opens its room). Validates everything first."""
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
            sess = ShareSession(
                id=uuid.uuid4().hex, direction=direction, slug=self._new_slug(SLUG_LEN),
                key=secrets.token_urlsafe(18),  # 144 bits
                created_at=now, expires_at=now + (HOLD_S if hold else LINK_TTL_S), network=network, hold=hold)
            for sf in self._snapshot(sess, list(file_ids or [])):
                sf.index = sess.next_index
                sess.next_index += 1
                sess.files[sf.index] = sf
            self._sessions[sess.id] = sess
            self._by_slug[sess.slug] = sess
        log.info("share_session_created", session_id=sess.id, slug=sess.slug, direction=direction,
                 files=len(sess.files))
        return sess

    def new_slug_for(self, sess: ShareSession) -> None:
        """The connection server already has a room with this slug; take another one."""
        with self._lock:
            if self._by_slug.get(sess.slug) is sess:
                del self._by_slug[sess.slug]
            sess.slug = self._new_slug(SLUG_LEN)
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

    def open_sessions(self) -> list[ShareSession]:
        with self._lock:
            return [s for s in self._sessions.values() if s.is_open]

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
        self.end_session(sess, "closed")

    def end_session(self, sess: ShareSession, status: str, reason: str | None = None) -> None:
        """Close or expire: cancel running transfers, delete unfinished .part files, tell the app."""

        with self._lock:
            if not sess.is_open:
                return
            sess.status = status
            sess.ended_at = time.time()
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
        lookup and by AnywhereService's background task."""
        now = time.time() if now is None else now
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            if s.hold and s.is_open:
                # held by the app's keepalive only: no link time and no idle time of its own
                if now >= s.expires_at:
                    self.end_session(s, "expired", "link_expired" if s.status == "waiting" else "app_closed")
                continue
            if s.status in ("waiting", "locked") and now >= s.expires_at:
                self.end_session(s, "expired", "link_expired")
            elif s.status == "connected" and now - s.last_activity >= IDLE_TTL_S:
                self.end_session(s, "expired", "idle")
            elif s.status == "expired" and s.ended_at is not None and now - s.ended_at >= TOMBSTONE_S:
                with self._lock:
                    self._sessions.pop(s.id, None)
                    if self._by_slug.get(s.slug) is s:
                        del self._by_slug[s.slug]

    # ---- network, approval --------------------------------------------------------------------------------
    def network(self) -> dict[str, Any]:
        from app.services.share_tunnel import lan_host

        return {"connected": bool(lan_host()), "pc_name": self.pc_name, "anywhere": self.anywhere.status()}

    async def open_session(self, direction: str, file_ids: list[int] | None, network: str = "internet",
                           hold: bool = False) -> ShareSession:
        """POST /share/sessions: validate, make the session, then host its room on the PC's connection server."""
        if self.anywhere.pc is not None and not self.ctx.settings.get("sharing_enabled"):
            # GDPR: the user turns sharing on after the app said what Cloudflare sees
            raise AppError("SHARING_OFF", "Turn on sharing in Smart Space first")
        sess = self.create(direction, file_ids, network, hold)
        try:
            await self.anywhere.open(sess)
        except BaseException:
            self.end_session(sess, "closed")
            raise
        return sess

    # ---- the LAN share server ---------------------------------------------------------------------------
    async def aclose(self) -> None:
        """Backend shutdown: end every session and stop the connection server."""
        for s in self.open_sessions():
            self.end_session(s, "closed")
        await self.anywhere.aclose()
        self.keep_awake.close()

    # ---- devices (called by the data channel) -----------------------------------------------------------
    def add_peer(self, sess: ShareSession, label: str) -> Peer:
        """A device proved it has the key (inside the encrypted channel): it now waits for Allow on this PC. It gets
        a resume_token; its connection ("direct" or "relay") is known a moment later."""
        with self._lock:
            if not sess.is_open or sess.status == "locked":
                raise AppError("NOT_FOUND", "Not found")
            if sess.allowed_peer() is not None or len(sess.peers) >= MAX_PEERS_PER_SESSION:
                raise AppError("SHARE_ALREADY_USED", "This link is already used by another device")
            peer = Peer(uuid.uuid4().hex, label, resume_token=secrets.token_urlsafe(32))
            sess.peers[peer.id] = peer
            if sess.status == "waiting":
                sess.status = "connected"
        self.emit(sess, "peer_joined", peer={"id": peer.id, "label": peer.label, "status": peer.status,
                                              "connection": peer.connection})
        log.info("share_peer_joined", session_id=sess.id, slug=sess.slug)
        return peer

    def peer_by_resume_token(self, sess: ShareSession, token: str | None) -> Peer | None:
        """The device that got this resume_token in this session (it reconnects: no second Allow)."""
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
        """A device failed the authentication (wrong key, or someone in the middle). The 3rd failure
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
        """The device reported whether it is connected directly or through the relay."""
        if connection not in ("direct", "relay") or peer.connection == connection:
            return
        peer.connection = connection
        self.emit(sess, "peer_connection", peer_id=peer.id, connection=connection)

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
        """One piece of a shared file, read right after checking it is unchanged (size + mtime). Runs in a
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

    def start_send(self, sess: ShareSession, peer: Peer, sf: SharedFile) -> Transfer | None:
        """The running history row for this device and file, or a new one. Checked and made under the lock,
        so Deny, removing the file or ending the session can't slip in between (and miss the row). None if the
        device may not download it anymore."""
        key = f"send:{peer.id}:{sf.index}"
        with self._lock:
            if not sess.is_open or peer.status != "allowed" or sess.files.get(sf.index) is not sf:
                return None
            t = self.running_row(sess, key)
            return t if t is not None else self.start_transfer(sess, key, peer, sf.name, sf.size, file_id=sf.file_id)

    def cancel_send(self, sess: ShareSession, key: str) -> None:
        t = self.running_row(sess, key)
        if t is not None:
            self.finish_transfer(sess, t, "cancelled", error="cancelled")

    def running_row(self, sess: ShareSession, key: str) -> Transfer | None:
        with self._lock:
            t = sess.transfers.get(key)
            return t if t is not None and t.status == "in_progress" else None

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
        """The device wants to send these files; the PC user is asked to accept."""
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

    # ---- what a device's connection reads ------------------------------------------------------------------
    def shared_files(self, sess: ShareSession) -> list[SharedFile]:
        with self._lock:
            return list(sess.files.values())

    def offers_of(self, sess: ShareSession, peer: Peer | None) -> list[Offer]:
        with self._lock:
            return [o for o in sess.offers.values() if peer is not None and o.peer_id == peer.id]

    def uploads_of(self, sess: ShareSession, offer_id: str) -> list[Upload]:
        with self._lock:
            return [u for u in sess.uploads.values() if u.offer_id == offer_id]

    # ---- receive: pieces from the data channel (answers: ("have",), ("done",), ("gone",), ("error", code)) ------
    def upload(self, sess: ShareSession, upload_id: str) -> Upload | None:
        with self._lock:
            return sess.uploads.get(upload_id)

    def piece_arriving(self, sess: ShareSession, up: Upload) -> None:
        """Bytes of a piece are coming in: no transfer_paused on a slow link."""
        t = sess.transfers.get(f"recv:{up.id}")
        if t is not None:
            t.last_bytes_at = time.monotonic()

    def write_piece(self, sess: ShareSession, peer: Peer | None, up: Upload, p: int | None, offset: int,
                    data: bytes) -> tuple:
        """Write one verified piece at offset (worker thread). The last one finishes the file. p None: nothing to
        write, just finish if complete (an empty file)."""
        with up.lock:
            if (not sess.is_open or peer is None or peer.status != "allowed"
                    or up.status not in ("waiting", "uploading")):
                return ("gone",)  # declined, cancelled or ended meanwhile: nothing more is written
            key = f"recv:{up.id}"
            t = sess.transfers.get(key)
            if t is None:
                t = self.start_transfer(sess, key, peer, up.name, up.size)
                up.transfer_id = t.id
                up.status = "uploading"
            if p is not None and p not in up.pieces:
                try:
                    with open(up.part_path, "r+b" if up.part_path.exists() else "w+b") as f:
                        f.seek(offset)
                        f.write(data)
                except OSError as e:
                    code = "disk_full" if e.errno == errno.ENOSPC else "save_failed"
                    self._fail_locked(sess, up, t, code)
                    log.warning("share_piece_write_failed", session_id=sess.id, error=e.__class__.__name__)
                    return ("error", code)
                up.pieces.add(p)
                up.received += len(data)
            complete = up.received == up.size  # pieces are distinct and their lengths checked
            self.progress(sess, t, up.received, force=complete)
            if not complete:
                return ("have",)
            try:
                with open(up.part_path, "r+b" if up.part_path.exists() else "w+b") as f:
                    f.truncate(up.size)
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as e:
                self._fail_locked(sess, up, t, "save_failed")
                log.warning("share_piece_write_failed", session_id=sess.id, error=e.__class__.__name__)
                return ("error", "save_failed")
            try:
                self._finish_upload(sess, up, t)  # Received/, safe name, mtime, history, indexing
            except AppError as e:
                if up.status == "cancelled":
                    return ("gone",)
                return ("error", "disk_full" if e.code == "DISK_FULL" else "save_failed")
            return ("done",)

    def fail_upload(self, sess: ShareSession, peer: Peer | None, up: Upload, code: str) -> tuple:
        """Fail an upload (worker thread: it waits for the upload's lock and writes history)."""
        with up.lock:
            if up.status not in ("waiting", "uploading"):
                return ("gone",)
            t = sess.transfers.get(f"recv:{up.id}")
            if t is None:
                t = self.start_transfer(sess, f"recv:{up.id}", peer, up.name, up.size)
            self._fail_locked(sess, up, t, code)
        return ("error", code)

    def _fail_locked(self, sess: ShareSession, up: Upload, t: Transfer, code: str) -> None:
        from app.services.purge import safe_unlink

        up.status = "failed"
        try:
            safe_unlink(self.ctx, up.part_path)
        except (OSError, PermissionError):
            pass
        self.finish_transfer(sess, t, "failed", error=code)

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
                ("anywhere", sess.direction, peer.label, file_name, size, file_id, utcnow()))
            tid = int(cur.lastrowid)
        t = Transfer(tid, sess.id, peer.id, sess.direction, size, key=key)
        with self._lock:
            sess.transfers[key] = t
        self._update_awake()
        self.emit(sess, "transfer_started", transfer_id=tid, file_name=file_name, size_bytes=size,
                  direction=sess.direction, peer_label=peer.label)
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

    def transfers(self, limit: int, offset: int, direction: str | None) -> dict[str, Any]:
        sql_where, params = ("WHERE direction = ?", [direction]) if direction else ("", [])
        total = self.db.scalar(f"SELECT COUNT(*) FROM share_transfers {sql_where}", params) or 0
        rows = self.db.query(f"SELECT * FROM share_transfers {sql_where} ORDER BY started_at DESC, id DESC "
                             f"LIMIT ? OFFSET ?", [*params, limit, offset])
        return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}

    def clear_transfers(self) -> int:
        """DELETE /share/transfers: the history only (never files); rows of running transfers stay."""
        return self.db.execute("DELETE FROM share_transfers WHERE status != 'in_progress'").rowcount

    # ---- output -----------------------------------------------------------------------------------------
    def session_out(self, sess: ShareSession) -> dict[str, Any]:
        with self._lock:
            files = [{"file_id": f.file_id, "name": f.name, "size_bytes": f.size} for f in sess.files.values()]
            peers = [{"id": p.id, "label": p.label, "status": p.status, "connection": p.connection}
                     for p in sess.peers.values()]
        return {
            "id": sess.id, "direction": sess.direction, "status": sess.status,
            "url": self.anywhere.link_url(sess),  # the key is only in its fragment
            "expires_at": ns_to_iso(int(sess.expires_at * 1e9)), "files": files, "peers": peers,
            "save_folder": RECEIVED_DIR if sess.direction == "receive" else None,
            "network": sess.network, "hold": sess.hold, "link_ready": self.anywhere.link_ready_for(sess),
        }

