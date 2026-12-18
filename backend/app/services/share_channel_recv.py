"""Share Anywhere, receiving (browser -> PC) on the data channel (spec section 14).

The page offers files, the PC user accepts (the same offer event and Accept as Part A), the page sends the pieces:

    browser -> PC  {"t":"offer","files":[{"name":"Garden.mp4","size":50540000,"last_modified":1718000000000}]}
                   (a long list in several messages, each with "more":true but the last; at most 500 files)
    PC -> browser  {"t":"offered","offer":"<id>"}            the PC user is asked now
                   {"t":"error","code":"disk_full"|"offer_pending"|"bad_request"}
    PC -> browser  {"t":"accepted","offer":"<id>","uploads":[{"u":"<id>","f":0,"size":50540000,"pieces":49,"have":[]}]}
                   or {"t":"declined","offer":"<id>"}
    browser -> PC  {"t":"piece","u":"<id>","p":12,"len":1048576,"sha256":"<hex>"}, then the bytes in binary
                   frames of up to 16 KB
    PC -> browser  {"t":"have","u":"<id>","p":12}  or  {"t":"bad","u":"<id>","p":12}  (send it again)
                   {"t":"file_done","u":"<id>"}             every piece is there; the file is in Received/
                   {"t":"error","code":"disk_full"|"save_failed"|"transfer_failed","u":"<id>"}

Pieces are 1 MiB (the last one shorter), in any order within AHEAD pieces of the first one the PC is missing (so a
page can't make the PC fill gigabytes of a file with zeros by sending its last piece first). Each piece's SHA-256 is checked before it is written at its
offset into tmp/share/<upload>.part and acknowledged. The PC keeps what it has in memory: a device that reconnects
(resume_token) gets "accepted" again with "have" filled in and sends only the rest. When every piece is there, the
finish step is Part A's: Received/, a safe and unused name, the sender's mtime, history, transfer_done, indexing.

The .part is opened for each piece (under the upload's lock) instead of once: on Windows an open file can't be
deleted, and Deny or the end of the session delete it.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any

from app.errors import AppError
from app.logging_setup import get_logger
from app.services.share_channel_send import PIECE, piece_count, piece_len

if TYPE_CHECKING:
    from app.services.share import Upload
    from app.services.share_channel import ChannelProtocol

log = get_logger("share")

MAX_OFFER_FILES = 500
MAX_PENDING_WRITES = 8        # verified pieces waiting to be written; a page that sends faster is closed
MAX_BAD = 3                   # a piece that arrives broken this often fails its upload
AHEAD = 64                    # pieces may come up to this far past the first missing one
LIST_BUDGET = 14 * 1024       # a list message stays well within the 16 KB limit
HEX64 = re.compile(r"[0-9a-f]{64}")
OFFER_ERRORS = {"DISK_FULL": "disk_full", "OFFER_PENDING": "offer_pending"}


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


class Receiver:
    """Receives files from one authenticated device in a receive session."""

    def __init__(self, proto: "ChannelProtocol"):
        self.proto = proto
        self.share = proto.share
        self.sess = proto.sess
        self.offer_parts: list[dict] = []     # an offer that comes in several messages
        self.announced: set[str] = set()      # offers this connection was told the answer to
        self.header: dict | None = None
        self.up: "Upload | None" = None
        self.buf = bytearray()
        self.bad: dict[tuple[str, int], int] = {}
        self.pending = 0
        self._writes: asyncio.Queue = asyncio.Queue()
        self.task = asyncio.ensure_future(self._writer())

    # ---- offers and answers ----------------------------------------------------------------------------------
    def _mine(self) -> list:
        peer = self.proto.peer
        with self.share._lock:
            return [o for o in self.sess.offers.values() if peer is not None and o.peer_id == peer.id]

    def _uploads_of(self, offer_id: str) -> list["Upload"]:
        with self.share._lock:
            return [u for u in self.sess.uploads.values() if u.offer_id == offer_id]

    def announce(self, waiting: bool = False) -> None:
        """Tell the page the PC's answers it hasn't heard on this connection: accepted (with what the PC already has,
        after a reconnect), declined, and with waiting=True (right after authenticating) the offers still waiting."""
        for o in self._mine():
            if o.id in self.announced:
                continue
            if o.status == "waiting_approval":
                if waiting:
                    self.proto.send({"t": "offered", "offer": o.id})
            elif o.status == "denied":
                self.announced.add(o.id)
                self.proto.send({"t": "declined", "offer": o.id})
            elif o.status == "allowed":
                self.announced.add(o.id)
                items = []
                for i, u in enumerate(self._uploads_of(o.id)):
                    if u.status in ("waiting", "uploading"):
                        items.append({"u": u.id, "f": i, "size": u.size, "pieces": piece_count(u.size),
                                      "have": ranges(u.pieces)})
                    elif u.status == "done":
                        items.append({"u": u.id, "f": i, "size": u.size, "pieces": piece_count(u.size), "done": True})
                for m in split({"t": "accepted", "offer": o.id}, "uploads", items):
                    self.proto.send(m)
                for u in self._uploads_of(o.id):
                    if u.size == 0 and u.status == "waiting":
                        self._writes.put_nowait(("write", u, None, b""))  # nothing to send: finish it now

    def _offer(self, msg: dict) -> None:
        files = msg.get("files")
        if not isinstance(files, list) or len(self.offer_parts) + len(files) > MAX_OFFER_FILES:
            self.offer_parts = []
            return self.proto.send({"t": "error", "code": "bad_request"})
        self.offer_parts += files
        if msg.get("more") is True:
            return
        parts, self.offer_parts = self.offer_parts, []
        clean = [{"name": f.get("name"), "size_bytes": f.get("size"), "last_modified": f.get("last_modified")}
                 if isinstance(f, dict) else None for f in parts]
        try:
            offer = self.share.make_offer(self.sess, self.proto.peer, clean)
        except AppError as e:
            return self.proto.send({"t": "error", "code": OFFER_ERRORS.get(e.code, "bad_request")})
        self.proto.send({"t": "offered", "offer": offer.id})

    # ---- pieces -----------------------------------------------------------------------------------------------
    def on_control(self, msg: dict) -> bool:
        t = msg.get("t")
        if t == "offer":
            self._offer(msg)
        elif t == "piece":
            self._piece_header(msg)
        elif t == "file_done":
            pass  # the PC knows when a file is complete
        else:
            return False
        return True

    def _piece_header(self, msg: dict) -> None:
        if self.header is not None:
            return self._protocol_error()  # a new header in the middle of a piece
        peer = self.proto.peer
        u, p, n, sha = msg.get("u"), msg.get("p"), msg.get("len"), msg.get("sha256")
        if (not isinstance(u, str) or not isinstance(p, int) or isinstance(p, bool) or not isinstance(n, int)
                or isinstance(n, bool) or not 0 < n <= PIECE or not isinstance(sha, str) or not HEX64.fullmatch(sha)):
            return self._protocol_error()
        with self.share._lock:
            up = self.sess.uploads.get(u)
        if up is not None and peer is not None and up.peer_id == peer.id and up.status == "done":
            # finished while the page was away (the old connection's last write): skip it, tell it so
            self.header, self.up, self.buf = msg, None, bytearray()
            self.proto.send({"t": "have", "u": u, "p": p})
            return self.proto.send({"t": "file_done", "u": u})
        if (up is None or peer is None or up.peer_id != peer.id or peer.status != "allowed"
                or up.status not in ("waiting", "uploading")):
            # cancelled, declined or unknown: its bytes are skipped (the page may have sent them before it heard)
            self.header, self.up, self.buf = msg, None, bytearray()
            return self.proto.send({"t": "error", "code": "unknown_upload", "u": u})
        if not 0 <= p < piece_count(up.size) or n != piece_len(up.size, p) or p >= self._first_missing(up) + AHEAD:
            return self._protocol_error()
        self.header, self.up, self.buf = msg, up, bytearray()

    def on_binary(self, data: bytes) -> None:
        h, up = self.header, self.up
        if h is None:
            return self._protocol_error()  # bytes with no piece header
        if up is None:  # skipping a piece for an upload that is gone
            self.buf += data
            if len(self.buf) > h["len"]:
                return self._protocol_error()
            if len(self.buf) == h["len"]:
                self.header, self.buf = None, bytearray()
            return
        self.buf += data
        if len(self.buf) > h["len"]:
            return self._protocol_error()
        t = self.sess.transfers.get(f"recv:{up.id}")
        if t is not None:
            t.last_bytes_at = time.monotonic()  # bytes are moving: no transfer_paused on a slow link
        if len(self.buf) < h["len"]:
            return
        data, p = bytes(self.buf), h["p"]
        self.header, self.up, self.buf = None, None, bytearray()
        if hashlib.sha256(data).hexdigest() != h["sha256"]:
            key = (up.id, p)
            self.bad[key] = self.bad.get(key, 0) + 1
            log.warning("share_anywhere_bad_piece", session_id=self.sess.id)
            if self.bad[key] > MAX_BAD:
                return self._writes.put_nowait(("fail", up, p, b""))  # off the loop: it takes the upload's lock
            return self.proto.send({"t": "bad", "u": up.id, "p": p})
        if p in up.pieces:
            return self.proto.send({"t": "have", "u": up.id, "p": p})  # a piece it sent again: already here
        if self.pending >= MAX_PENDING_WRITES:
            return self._protocol_error()  # faster than the disk, ignoring the window
        self._queue_write(up, p, data)

    @staticmethod
    def _first_missing(up: "Upload") -> int:
        p = 0
        while p in up.pieces:
            p += 1
        return p

    def _protocol_error(self) -> None:
        log.info("share_anywhere_protocol_error", session_id=self.sess.id)
        self.proto.close()

    # ---- writing (one piece at a time, in a worker thread) ---------------------------------------------------
    def _queue_write(self, up: "Upload", p: int, data: bytes) -> None:
        self.pending += 1  # only pieces count: they hold up to 1 MiB each
        self._writes.put_nowait(("write", up, p, data))

    async def _writer(self) -> None:
        try:
            while True:
                kind, up, p, data = await self._writes.get()
                counted = kind == "write" and p is not None
                try:
                    if kind == "fail":
                        result = await asyncio.to_thread(self._fail, up, "transfer_failed")
                    else:
                        result = await asyncio.to_thread(self._write, up, p, data)
                except AppError as e:
                    result = ("error", "disk_full" if e.code == "DISK_FULL" else "save_failed")
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # never let one bad write stop every later one
                    log.warning("share_anywhere_write_crashed", session_id=self.sess.id, error=e.__class__.__name__)
                    try:
                        await asyncio.to_thread(self._fail, up, "save_failed")
                    except Exception:
                        pass
                    result = ("error", "save_failed")
                finally:
                    if counted:
                        self.pending -= 1
                self._answer(up, p, result)
        except asyncio.CancelledError:
            pass

    def _answer(self, up: "Upload", p: int | None, result: tuple) -> None:
        kind = result[0]
        if kind == "have":
            self.proto.send({"t": "have", "u": up.id, "p": p})
        elif kind == "done" or (kind == "gone" and up.status == "done"):
            if p is not None:
                self.proto.send({"t": "have", "u": up.id, "p": p})
            self.proto.send({"t": "file_done", "u": up.id})
        elif kind == "error":
            self.proto.send({"t": "error", "code": result[1], "u": up.id})
        elif kind == "gone" and p is not None:  # cancelled or failed meanwhile: the page must not wait for it
            self.proto.send({"t": "error", "code": "unknown_upload", "u": up.id})

    def _write(self, up: "Upload", p: int | None, data: bytes) -> tuple:
        """Write one verified piece (worker thread). The last one finishes the file like Part A does."""
        share, sess, peer = self.share, self.sess, self.proto.peer
        with up.lock:
            if (not sess.is_open or peer is None or peer.status != "allowed"
                    or up.status not in ("waiting", "uploading")):
                return ("gone",)  # declined, cancelled or ended meanwhile: nothing more is written
            key = f"recv:{up.id}"
            t = sess.transfers.get(key)
            if t is None:
                t = share.start_transfer(sess, key, peer, up.name, up.size)
                up.transfer_id = t.id
                up.status = "uploading"
            if p is not None and p not in up.pieces:
                try:
                    with open(up.part_path, "r+b" if up.part_path.exists() else "w+b") as f:
                        f.seek(p * PIECE)
                        f.write(data)
                except OSError as e:
                    self._fail_locked(up, t, "disk_full" if e.errno == errno.ENOSPC else "save_failed")
                    log.warning("share_piece_write_failed", session_id=sess.id, error=e.__class__.__name__)
                    return ("error", "disk_full" if e.errno == errno.ENOSPC else "save_failed")
                up.pieces.add(p)
                up.received += len(data)
            complete = len(up.pieces) == piece_count(up.size)
            share.progress(sess, t, up.received, force=complete)
            if not complete:
                return ("have",)
            try:
                with open(up.part_path, "r+b" if up.part_path.exists() else "w+b") as f:
                    f.truncate(up.size)
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as e:
                self._fail_locked(up, t, "save_failed")
                log.warning("share_piece_write_failed", session_id=sess.id, error=e.__class__.__name__)
                return ("error", "save_failed")
            try:
                share._finish_upload(sess, up, t)  # Received/, safe name, mtime, history, indexing
            except AppError as e:
                if up.status == "cancelled":
                    return ("gone",)
                return ("error", "disk_full" if e.code == "DISK_FULL" else "save_failed")
            return ("done",)

    def _fail_locked(self, up: "Upload", t, code: str) -> None:
        from app.services.purge import safe_unlink

        up.status = "failed"
        try:
            safe_unlink(self.share.ctx, up.part_path)
        except (OSError, PermissionError):
            pass
        self.share.finish_transfer(self.sess, t, "failed", error=code)

    def _fail(self, up: "Upload", code: str) -> tuple:
        """Fail an upload (worker thread: it waits for the upload's lock and writes history)."""
        with up.lock:
            if up.status not in ("waiting", "uploading"):
                return ("gone",)
            t = self.sess.transfers.get(f"recv:{up.id}")
            if t is None:
                t = self.share.start_transfer(self.sess, f"recv:{up.id}", self.proto.peer, up.name, up.size)
            self._fail_locked(up, t, code)
        return ("error", code)

    def peer_changed(self) -> None:
        self.announce()

    def stop(self) -> None:
        self.task.cancel()
