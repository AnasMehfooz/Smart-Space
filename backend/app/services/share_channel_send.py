"""Share Anywhere, sending (PC -> browser) on the data channel (spec section 14).

After Allow the PC lists the files, the browser asks for the pieces it is missing, the PC sends them:

    PC -> browser  {"t":"files","files":[{"f":0,"name":"Report.pdf","size":23907532,"pieces":23}]}
                   (a long list comes in several, each with "more":true but the last)
    browser -> PC  {"t":"want","f":0,"have":[[0,11]]}     pieces it already has: sorted ranges, both ends included
    PC -> browser  {"t":"piece","f":0,"p":12,"len":1048576,"sha256":"<hex>"}, then the bytes in binary frames
                   of up to 16 KB, in order (64 of them for a full piece)
    browser -> PC  {"t":"have","f":0,"p":12}               the SHA-256 matched and the piece is stored
                   {"t":"bad","f":0,"p":12}                it didn't: the piece is sent again, at most 3 times
    PC -> browser  {"t":"file_done","f":0}                 every piece is acknowledged
                   {"t":"error","code":"file_changed"|"file_not_found"|"transfer_failed","f":0}

Pieces are 1 MiB (the last one is shorter). Before each piece the file is checked again: still shared, same size
and mtime (like Part A). Nothing is queued whole: one piece is read at a time, and frames wait while the channel
has more than 4 MB buffered (they go on when it drops to 1 MB). A reconnecting device sends want again with what
it has, and only the missing pieces are sent. Progress and the history row are the same as Part A's downloads
(key "send:<peer>:<index>"), counted by acknowledged pieces.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.errors import AppError
from app.logging_setup import get_logger

if TYPE_CHECKING:
    from app.services.share import SharedFile, Transfer
    from app.services.share_channel import ChannelProtocol

log = get_logger("share")

PIECE = 1024 * 1024           # 1 MiB
FRAME = 16 * 1024             # every message on the channel is at most 16 KB
BUFFER_HIGH = 4 * 1024 * 1024  # pause when the channel holds more than this ...
BUFFER_LOW = 1024 * 1024       # ... and go on when it is down to this
MAX_RESENDS = 3               # a piece the browser reports bad this often: transfer_failed
MAX_HAVE_RANGES = 4096
FILES_MESSAGE_BUDGET = 14 * 1024   # a files message stays well within the 16 KB limit
MAX_UNACKED = 4               # pieces sent and not yet acknowledged; the next one waits (keeps the flight small)


def piece_count(size: int) -> int:
    return (size + PIECE - 1) // PIECE


def piece_len(size: int, p: int) -> int:
    return min(PIECE, size - p * PIECE)


def parse_ranges(raw: Any, pieces: int) -> set[int] | None:
    """The browser's "have": [[a, b], ...], both ends included, sorted and not overlapping, inside 0..pieces-1.
    None if malformed (so one message can't make the PC count the same pieces over and over)."""
    if raw is None:
        return set()
    if not isinstance(raw, list) or len(raw) > MAX_HAVE_RANGES:
        return None
    have: set[int] = set()
    last = -1
    for r in raw:
        if (not isinstance(r, list) or len(r) != 2 or not all(isinstance(x, int) and not isinstance(x, bool) for x in r)
                or not last < r[0] <= r[1] < pieces):
            return None
        have.update(range(r[0], r[1] + 1))
        last = r[1]
    return have


@dataclass
class Outgoing:
    """One file the browser asked for on this connection."""
    sf: "SharedFile"
    transfer: "Transfer"
    pieces: int
    acked: set[int] = field(default_factory=set)
    queue: list[int] = field(default_factory=list)   # pieces to send, in order
    sent: set[int] = field(default_factory=set)      # sent, waiting for have/bad
    bad: dict[int, int] = field(default_factory=dict)
    acked_bytes: int = 0

    def ack(self, p: int) -> None:
        if p not in self.acked:
            self.acked.add(p)
            self.acked_bytes += piece_len(self.sf.size, p)


class Sender:
    """Sends the session's files to one authenticated, allowed device."""

    def __init__(self, proto: "ChannelProtocol"):
        self.proto = proto
        self.share = proto.share
        self.sess = proto.sess
        self.files: dict[int, Outgoing] = {}
        self._wake = asyncio.Event()
        self._low = asyncio.Event()
        self._low.set()
        self.max_unacked = proto.svc.send_window
        ch = proto.link.channel
        ch.bufferedAmountLowThreshold = BUFFER_LOW
        ch.on("bufferedamountlow", self._low.set)
        self.task = asyncio.ensure_future(self._run())

    # ---- control messages ---------------------------------------------------------------------------------
    def files_messages(self) -> list[dict]:
        """The share's files, split so every message stays within the 16 KB limit ("more": another one follows)."""
        with self.share._lock:
            files = list(self.sess.files.values())
        entries = [{"f": sf.index, "name": sf.name, "size": sf.size, "pieces": piece_count(sf.size)} for sf in files]
        out: list[dict] = []
        batch: list[dict] = []
        size = 0
        for e in entries:
            n = len(json.dumps(e, separators=(",", ":"))) + 1
            if batch and size + n > FILES_MESSAGE_BUDGET:
                out.append({"t": "files", "files": batch, "more": True})
                batch, size = [], 0
            batch.append(e)
            size += n
        out.append({"t": "files", "files": batch})
        return out

    def on_control(self, msg: dict) -> bool:
        """Handle want/have/bad. Returns False if the message isn't one of them."""
        t = msg.get("t")
        if t not in ("want", "have", "bad"):
            return False
        f = msg.get("f")
        if not isinstance(f, int) or isinstance(f, bool):
            return True
        if t == "want":
            self._want(f, msg.get("have"))
        else:
            out, p = self.files.get(f), msg.get("p")
            if out is None or not isinstance(p, int) or isinstance(p, bool) or p not in out.sent:
                return True
            out.sent.discard(p)
            if not self._still_ok(out):  # declined, removed or ended meanwhile: nothing more for this file
                self.files.pop(f, None)
                return True
            self._have(out, p) if t == "have" else self._bad(out, p)
            self._wake.set()
        return True

    def _allowed(self) -> bool:
        peer = self.proto.peer
        return peer is not None and peer.status == "allowed" and self.sess.is_open

    def _still_ok(self, out: Outgoing) -> bool:
        """May bytes of this file still go out? Checked after every read and before every frame: Deny, removing the
        file and ending the session happen on other threads."""
        return (self.files.get(out.sf.index) is out and self._allowed() and self.proto.state == "ready"
                and self.sess.files.get(out.sf.index) is out.sf and out.transfer.status == "in_progress")

    def _want(self, f: int, raw_have: Any) -> None:
        peer = self.proto.peer
        if not self._allowed():
            self.proto.send({"t": "error", "code": "not_allowed", "f": f})
            return
        sf = self.sess.files.get(f)
        if sf is None:
            self.share.cancel_send(self.sess, f"send:{peer.id}:{f}")  # removed while the device was away
            self.proto.send({"t": "error", "code": "file_not_found", "f": f})
            return
        pieces = piece_count(sf.size)
        have = parse_ranges(raw_have, pieces)
        if have is None:
            self.proto.send({"t": "error", "code": "bad_request", "f": f})
            return
        out = self.files.get(f)
        if out is not None:  # asked again on the same connection: merge, keep track of the pieces in flight
            for p in have:
                out.ack(p)
            out.queue = [p for p in range(pieces) if p not in out.acked and p not in out.sent]
            self.share.progress(self.sess, out.transfer, out.acked_bytes, force=True)
            if len(out.acked) == pieces:
                self._done(out)
            self._wake.set()
            return
        key = f"send:{peer.id}:{sf.index}"
        try:
            self.share.verify_shared_file(sf)
        except AppError as e:
            return self._file_error(f, key, e)
        if len(have) == pieces and self.share._running_row(self.sess, key) is None:
            self.proto.send({"t": "file_done", "f": f})  # it has it all already: no new history row
            return
        t = self.share.start_send(self.sess, peer, sf)  # a resume continues the running row
        if t is None:  # declined or ended in the meantime
            self.proto.send({"t": "error", "code": "not_allowed", "f": f})
            return
        out = Outgoing(sf, t, pieces, queue=[p for p in range(pieces) if p not in have])
        for p in have:
            out.ack(p)
        self.files[f] = out
        self.share.progress(self.sess, t, out.acked_bytes, force=True)
        log.info("share_anywhere_want", session_id=self.sess.id, transfer_id=t.id, pieces=pieces,
                 missing=len(out.queue))
        if not out.queue:
            self._done(out)
        self._wake.set()

    def _have(self, out: Outgoing, p: int) -> None:
        out.ack(p)
        done = len(out.acked) == out.pieces
        self.share.progress(self.sess, out.transfer, out.acked_bytes, force=done)
        if done:
            self._done(out)

    def _bad(self, out: Outgoing, p: int) -> None:
        out.bad[p] = out.bad.get(p, 0) + 1
        log.warning("share_anywhere_bad_piece", session_id=self.sess.id, transfer_id=out.transfer.id)
        if out.bad[p] > MAX_RESENDS:
            self.files.pop(out.sf.index, None)
            self.proto.send({"t": "error", "code": "transfer_failed", "f": out.sf.index})
            self.share.finish_transfer(self.sess, out.transfer, "failed", error="transfer_failed")
            return
        out.queue.insert(0, p)
        self._wake.set()

    def _done(self, out: Outgoing) -> None:
        self.files.pop(out.sf.index, None)
        self.proto.send({"t": "file_done", "f": out.sf.index})
        self.share.finish_transfer(self.sess, out.transfer, "done")

    def _file_error(self, f: int, key: str, e: AppError) -> None:
        code = "file_changed" if e.code == "FILE_CHANGED" else "file_not_found"
        self.files.pop(f, None)
        self.proto.send({"t": "error", "code": code, "f": f})
        t = self.share._running_row(self.sess, key)
        if t is not None:
            self.share.finish_transfer(self.sess, t, "failed", error=code)

    # ---- the sending loop ---------------------------------------------------------------------------------
    def _next(self) -> tuple[Outgoing, int] | None:
        if sum(len(o.sent) for o in self.files.values()) >= self.max_unacked:
            return None  # wait for have/bad (they wake the loop)
        for f in sorted(self.files):
            out = self.files[f]
            if out.queue:
                return out, out.queue.pop(0)
        return None

    async def _run(self) -> None:
        try:
            while True:
                job = self._next()
                if job is None:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                await self._send_piece(*job)
        except asyncio.CancelledError:
            pass
        except Exception as e:  # never let a bug here leave a transfer silently stuck
            log.warning("share_anywhere_send_crashed", session_id=self.sess.id, error=e.__class__.__name__)
            self.proto.close()

    def _stop_file(self, out: Outgoing) -> None:
        """This file can't go on (Deny, removed from the share, session ended)."""
        sess, f = self.sess, out.sf.index
        if self.files.get(f) is out:
            self.files.pop(f, None)
        if sess.is_open and sess.files.get(f) is not out.sf and self._allowed():
            self.proto.send({"t": "error", "code": "file_not_found", "f": f})
        self.share.finish_transfer(sess, out.transfer, "cancelled", error="cancelled")

    async def _send_piece(self, out: Outgoing, p: int) -> None:
        sf = out.sf
        if not self._still_ok(out):
            return self._stop_file(out) if self.files.get(sf.index) is out else None
        try:
            data = await asyncio.to_thread(self.share.read_piece, self.sess, sf, p * PIECE, piece_len(sf.size, p))
        except AppError as e:
            return self._file_error(sf.index, out.transfer.key, e)
        if not self._still_ok(out):  # decided while the piece was being read
            return self._stop_file(out) if self.files.get(sf.index) is out else None
        out.sent.add(p)
        self.proto.send({"t": "piece", "f": sf.index, "p": p, "len": len(data),
                         "sha256": hashlib.sha256(data).hexdigest()})
        ch = self.proto.link.channel
        view = memoryview(data)
        for i in range(0, len(data), FRAME):
            while ch.bufferedAmount > BUFFER_HIGH:
                self._low.clear()
                await self._low.wait()
            if ch.readyState != "open" or not self._still_ok(out):
                if self.files.get(sf.index) is out and self.proto.state == "ready":
                    self._stop_file(out)
                return
            ch.send(bytes(view[i:i + FRAME]))
            out.transfer.last_bytes_at = time.monotonic()  # bytes are moving: no transfer_paused on a slow link

    def peer_changed(self) -> None:
        """Allow, Deny, or the share's files changed."""
        self._wake.set()

    def stop(self) -> None:
        self.task.cancel()
        self.files.clear()
