"""Share Anywhere, sending over the data channel (BE-71 M12, spec section 14): pieces with SHA-256, want/have/bad,
back-pressure, a 50 MB file cut at about 40 % and resumed with only the missing pieces, file checks before every
piece, nothing before Allow, keep-alive, keep-awake. aiortc on both ends, a local connection server, no internet."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import wait_for
from tests.share_anywhere_utils import Browser
from tests.share_utils import add_file_rows, names, wait_event
from tests.test_share_anywhere import anywhere, signal  # noqa: F401  (fixtures)

MiB = 1024 * 1024


def _share(c, ctx, files: dict[str, bytes]):
    root = ctx.workspace.root()
    ids = add_file_rows(ctx, root, files)
    r = c.post("/api/v1/share/sessions", json={"mode": "anywhere", "direction": "send",
                                                "file_ids": list(ids.values())})
    assert r.status_code == 201, r.text
    return r.json(), ctx.share.get(r.json()["id"]), ids


async def _connect(signal, sess, rejoin=None, resume_token=None):
    b = Browser(signal.url, sess.slug, rejoin=rejoin)
    assert (await b.join())["t"] == "joined"
    await asyncio.wait_for(b.opened.wait(), 20)
    reply = await b.auth(sess.key, resume_token=resume_token)
    assert reply["t"] == "auth_ok", reply
    return b, reply


async def _allow(c, s, sess, b):
    peer = next(iter(sess.peers.values()))
    r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/allow")
    assert r.status_code == 204
    assert await b.recv_json("status") == {"t": "status", "peer_status": "allowed"}
    return peer, await b.recv_json("files")


def _phone(signal, sess, out_dir, pieces, stop_after=None, state=None):
    """The other device in its own process, like a real phone (two aiortc stacks in one Python process starve each
    other under load). It stores every verified piece in out_dir, like IndexedDB."""
    args = [sys.executable, "-m", "tests.anywhere_browser_proc", signal.url, sess.slug, sess.key, "0", str(pieces),
            str(out_dir), str(stop_after) if stop_after else "-", str(state)]
    return subprocess.Popen(args, stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parents[1])


def _result(proc) -> dict:
    out, _ = proc.communicate(timeout=300)
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return next(x for x in lines if x["t"] == "result")


@pytest.mark.timeout(400)
def test_a_50_mb_file_cut_at_40_percent_resumes_with_only_the_missing_pieces(anywhere, tmp_path):
    c, ctx, ids, events, signal = anywhere
    ctx.share.anywhere.silence_s = 3.0  # the phone vanishes without a goodbye: noticed by the silence rule
    data = os.urandom(50 * MiB)
    s, sess, _ = _share(c, ctx, {"Videos/Garden.mp4": data})
    pieces_dir, state = tmp_path / "pieces", tmp_path / "state.json"
    pieces_dir.mkdir()

    phone = _phone(signal, sess, pieces_dir, 50, stop_after=20, state=state)  # about 40 %, then mobile data off
    assert wait_for(lambda: sess.peers, 60)
    peer = next(iter(sess.peers.values()))
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/allow").status_code == 204
    first = _result(phone)
    assert first["end"] is None and first["stored"] >= 20
    have = {int(p.stem) for p in pieces_dir.glob("*.piece")}
    assert len(have) < 50
    wait_event(events, "peer_offline", 30)
    paused = wait_event(events, "transfer_paused", 10)

    phone = _phone(signal, sess, pieces_dir, 50, state=state)  # back: same device, resume_token, no second Allow
    second = _result(phone)
    assert second["end"] == {"t": "file_done", "f": 0}
    assert second["sent"] == [p for p in range(50) if p not in have]  # only the missing pieces, each once

    got = b"".join((pieces_dir / f"{p}.piece").read_bytes() for p in range(50))
    assert hashlib.sha256(got).digest() == hashlib.sha256(data).digest()
    done = wait_event(events, "transfer_done", 10)
    assert done["transfer_id"] == paused["transfer_id"]  # the same history row, continued
    assert names(events).count("peer_joined") == 1
    rows = c.get("/api/v1/share/transfers").json()["items"]
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == 50 * MiB
    assert rows[0]["mode"] == "anywhere" and rows[0]["direction"] == "send"


def test_a_corrupted_piece_is_sent_again_and_keeps_the_pc_awake(anywhere, monkeypatch):
    c, ctx, ids, events, signal = anywhere
    awake: list[bool] = []
    real = ctx.share.keep_awake.set
    monkeypatch.setattr(ctx.share.keep_awake, "set", lambda on: (awake.append(on), real(on)))
    data = os.urandom(3 * MiB + 123)
    s, sess, _ = _share(c, ctx, {"a.bin": data})

    async def go():
        b, _ = await _connect(signal, sess)
        await _allow(c, s, sess, b)
        out = await b.download(0, 4, corrupt={1: 2})
        assert out["end"]["t"] == "file_done"
        assert sorted(out["sent"]) == [0, 1, 1, 1, 2, 3]  # piece 1 again after each "bad" (the PC doesn't wait)
        assert len(out["pieces"][3]) == 123
        await b.close()
        return out["pieces"]

    pieces = asyncio.run(go())
    assert b"".join(pieces[p] for p in range(4)) == data
    wait_event(events, "transfer_done")
    assert True in awake and awake[-1] is False  # awake while it ran, released after


def test_a_piece_bad_too_often_fails_the_transfer(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess, _ = _share(c, ctx, {"a.bin": os.urandom(2 * MiB)})

    async def go():
        b, _ = await _connect(signal, sess)
        await _allow(c, s, sess, b)
        out = await b.download(0, 2, corrupt={0: 99})
        assert out["end"] == {"t": "error", "code": "transfer_failed", "f": 0}
        assert out["sent"].count(0) == 4  # the first try and 3 resends
        await b.close()

    asyncio.run(go())
    assert wait_event(events, "transfer_failed")["error"] == "transfer_failed"


def test_nothing_moves_before_allow_and_deny_closes(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess, _ = _share(c, ctx, {"a.bin": os.urandom(MiB)})

    async def go():
        b, reply = await _connect(signal, sess)
        assert reply["peer_status"] == "waiting_approval"
        b.send({"t": "want", "f": 0, "have": []})
        assert await b.recv() == {"t": "error", "code": "not_allowed", "f": 0}
        peer = next(iter(sess.peers.values()))
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/deny")
        assert r.status_code == 204
        assert await b.recv() == {"t": "status", "peer_status": "denied"}
        await b.closed()
        await b.close()

    asyncio.run(go())
    assert "transfer_started" not in names(events) and "peer_offline" not in names(events)


def test_a_file_changed_on_the_pc_stops_its_transfer(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess, _ = _share(c, ctx, {"Notes/plan.txt": os.urandom(12 * MiB), "same.bin": os.urandom(MiB)})
    path = ctx.workspace.root() / "Notes" / "plan.txt"

    async def go():
        b, _ = await _connect(signal, sess)
        await _allow(c, s, sess, b)
        out = await b.download(0, 12, stop_after=1)
        with open(path, "ab") as fh:  # the user edits the file meanwhile (pieces already in flight still arrive)
            fh.write(b"more")
        rest = await b.download(0, 12, have=out["pieces"])
        assert rest["end"] == {"t": "error", "code": "file_changed", "f": 0}
        b.send({"t": "want", "f": 0, "have": []})  # asking again doesn't help
        assert await b.recv_json("error") == {"t": "error", "code": "file_changed", "f": 0}
        other = await b.download(1, 1)  # the other file is fine
        assert other["end"]["t"] == "file_done"
        await b.close()

    asyncio.run(go())
    assert wait_event(events, "transfer_failed")["error"] == "file_changed"


def test_the_file_list_follows_the_share_and_bad_wants_are_refused(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess, _ = _share(c, ctx, {"a.bin": os.urandom(10)})
    more = add_file_rows(ctx, ctx.workspace.root(), {"b.bin": os.urandom(20)})

    async def go():
        b, _ = await _connect(signal, sess)
        await _allow(c, s, sess, b)
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/files",
                                    json={"file_ids": [more["b.bin"]]})
        assert r.status_code in (200, 201), r.text
        files = await b.recv_json("files")
        assert [f["name"] for f in files["files"]] == ["a.bin", "b.bin"]
        b.send({"t": "want", "f": 7, "have": []})
        assert await b.recv_json("error") == {"t": "error", "code": "file_not_found", "f": 7}
        b.send({"t": "want", "f": 0, "have": [[0, 5]]})  # outside the file
        assert await b.recv_json("error") == {"t": "error", "code": "bad_request", "f": 0}
        out = await b.download(1, 1)
        assert out["end"]["t"] == "file_done" and len(out["pieces"][0]) == 20
        await b.close()

    asyncio.run(go())


def test_silence_counts_as_a_drop(anywhere):
    c, ctx, ids, events, signal = anywhere
    ctx.share.anywhere.silence_s = 1.0
    s, sess, _ = _share(c, ctx, {"a.bin": os.urandom(10)})

    async def go():
        b, _ = await _connect(signal, sess)
        b.send({"t": "ping"})
        assert await b.recv() == {"t": "pong"}
        await b.closed(10)  # then nothing for over a second: the PC closes the connection
        await b.close()

    asyncio.run(go())
    assert wait_for(lambda: "peer_offline" in names(events), 10)


def test_deny_during_a_download_stops_the_bytes_at_once(anywhere):
    """Deny stops the sending between two 16 KB frames. What was already handed to the channel (at most the 4 MB
    buffer) is dropped with the connection half a second later, so the "denied" status behind it may be lost too:
    the page learns it when it reconnects."""
    c, ctx, ids, events, signal = anywhere
    s, sess, _ = _share(c, ctx, {"big.bin": os.urandom(24 * MiB)})

    async def go():
        b, reply = await _connect(signal, sess)
        peer, _ = await _allow(c, s, sess, b)
        await b.download(0, 24, stop_after=1)
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/deny")
        assert r.status_code == 204
        headers = 0
        while True:  # whatever still arrives
            try:
                m = await b.recv(3)
            except asyncio.TimeoutError:
                break
            if isinstance(m, dict) and m.get("t") == "piece":
                headers += 1
            if isinstance(m, dict) and m.get("t") == "status":
                assert m["peer_status"] == "denied"
        assert headers <= ctx.share.anywhere.send_window  # only pieces already in flight, never new ones
        rejoin = b.joined["rejoin"]
        await b.close()
        b2 = Browser(signal.url, sess.slug, rejoin=rejoin)
        first = await b2.join()
        if first["t"] == "joined":
            await asyncio.wait_for(b2.opened.wait(), 20)
            assert await b2.auth(sess.key, resume_token=reply["resume_token"]) == {"t": "error", "code": "denied"}
        await b2.close()

    asyncio.run(go())
    assert wait_event(events, "transfer_failed")["error"] == "denied"
    rows = c.get("/api/v1/share/transfers").json()["items"]
    assert len(rows) == 1 and rows[0]["status"] == "cancelled" and rows[0]["bytes_done"] < 24 * MiB


def test_removing_a_file_mid_download_cancels_it(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess, fids = _share(c, ctx, {"big.bin": os.urandom(8 * MiB)})

    async def go():
        b, _ = await _connect(signal, sess)
        await _allow(c, s, sess, b)
        out = await b.download(0, 8, stop_after=1)
        r = await asyncio.to_thread(c.delete, f"/api/v1/share/sessions/{s['id']}/files/{fids['big.bin']}")
        assert r.status_code in (200, 204), r.text
        rest = await b.download(0, 8, have=out["pieces"])
        assert rest["end"] == {"t": "error", "code": "file_not_found", "f": 0}
        await b.close()

    asyncio.run(go())
    rows = c.get("/api/v1/share/transfers").json()["items"]
    assert len(rows) == 1 and rows[0]["status"] == "cancelled"


def test_a_device_that_has_it_all_gets_file_done_without_a_new_row(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess, _ = _share(c, ctx, {"a.bin": os.urandom(2 * MiB)})

    async def go():
        b, _ = await _connect(signal, sess)
        await _allow(c, s, sess, b)
        for _ in range(5):
            b.send({"t": "want", "f": 0, "have": [[0, 1]]})
            assert await b.recv_json("file_done") == {"t": "file_done", "f": 0}
        b.send({"t": "want", "f": 0, "have": [[0, 0], [0, 1]]})  # overlapping ranges
        assert await b.recv_json("error") == {"t": "error", "code": "bad_request", "f": 0}
        await b.close()

    asyncio.run(go())
    assert c.get("/api/v1/share/transfers").json()["items"] == []


def test_a_long_file_list_is_split_under_16_kb(anywhere):
    c, ctx, ids, events, signal = anywhere
    files = {f"{'Ä' * 150}_{i:03d}.txt": b"x" for i in range(300)}
    s, sess, _ = _share(c, ctx, files)

    async def go():
        b, _ = await _connect(signal, sess)
        peer = next(iter(sess.peers.values()))
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/allow")
        assert r.status_code == 204
        got = []
        while True:
            m = await b.recv(10)
            if isinstance(m, dict) and m.get("t") == "files":
                import json as _json
                assert len(_json.dumps(m, separators=(",", ":"))) <= 16 * 1024
                got += m["files"]
                if not m.get("more"):
                    break
        assert len(got) == 300 and len({f["f"] for f in got}) == 300
        await b.close()

    asyncio.run(go())
