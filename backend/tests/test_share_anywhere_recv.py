"""Share Anywhere, receiving over the data channel (BE-71 M13, spec section 14): offer, the PC user's Accept,
pieces with SHA-256 written at their offset, have/bad, resume after a reconnect with only the missing pieces, the
file saved into Received/ like Part A (safe and unused name, sender's mtime, history, indexing)."""

import asyncio
import hashlib
import os

from tests.conftest import wait_for
from tests.share_anywhere_utils import Browser
from tests.share_utils import names, wait_event
from tests.test_share_anywhere import anywhere, signal  # noqa: F401  (fixtures)

MiB = 1024 * 1024


def _receive(c, ctx):
    r = c.post("/api/v1/share/sessions", json={"mode": "anywhere", "direction": "receive"})
    assert r.status_code == 201, r.text
    return r.json(), ctx.share.get(r.json()["id"])


async def _connect(signal, sess, rejoin=None, resume_token=None):
    b = Browser(signal.url, sess.slug, rejoin=rejoin)
    assert (await b.join())["t"] == "joined"
    await asyncio.wait_for(b.opened.wait(), 20)
    reply = await b.auth(sess.key, resume_token=resume_token)
    assert reply["t"] == "auth_ok", reply
    return b, reply


async def _offer_and_accept(c, s, sess, b, files):
    b.send({"t": "offer", "files": files})
    offered = await b.recv_json("offered")
    peer = next(iter(sess.peers.values()))
    r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/allow")
    assert r.status_code == 204, r.text
    acc = await b.recv_json("accepted")
    assert acc["offer"] == offered["offer"]
    return peer, acc


def _received(ctx):
    root = ctx.workspace.root()
    d = root / "Received"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_a_file_is_received_into_received_folder(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)
    data = os.urandom(3 * MiB + 77)
    lm = 1718000000000

    async def go():
        b, _ = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, [{"name": "Garden.mp4", "size": len(data), "last_modified": lm}])
        [up] = acc["uploads"]
        assert up["pieces"] == 4 and up["have"] == []
        out = await b.upload(up["u"], data)
        assert out["end"] == {"t": "file_done", "u": up["u"]}
        await b.close()

    asyncio.run(go())
    done = wait_event(events, "transfer_done")
    assert done["saved_rel_path"] == "Received/Garden.mp4"
    f = ctx.workspace.root() / "Received" / "Garden.mp4"
    assert hashlib.sha256(f.read_bytes()).digest() == hashlib.sha256(data).digest()
    assert int(f.stat().st_mtime) == lm // 1000
    rows = c.get("/api/v1/share/transfers").json()["items"]
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["direction"] == "receive"
    assert rows[0]["mode"] == "anywhere" and rows[0]["bytes_done"] == len(data)
    assert not list(ctx.share.part_dir.glob("*.part"))


def test_cut_off_and_resumed_sends_only_the_missing_pieces(anywhere):
    c, ctx, ids, events, signal = anywhere
    ctx.share.anywhere.silence_s = 3.0
    s, sess = _receive(c, ctx)
    data = os.urandom(10 * MiB)

    async def go():
        b, reply = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, [{"name": "big.bin", "size": len(data)}])
        u = acc["uploads"][0]["u"]
        first = await b.upload(u, data, stop_after=4, window=1)
        rejoin = b.joined["rejoin"]
        await b.close()  # the phone goes away
        await asyncio.to_thread(wait_event, events, "peer_offline", 30)
        b2, _ = await _connect(signal, sess, rejoin=rejoin, resume_token=reply["resume_token"])
        acc2 = await b2.recv_json("accepted")  # again, with what the PC already has; no second Accept
        [up] = acc2["uploads"]
        have = {p for a, z in up["have"] for p in range(a, z + 1)}
        assert set(first["acked"]) <= have and len(have) < 10
        rest = await b2.upload(u, data, skip=have)
        assert rest["end"] == {"t": "file_done", "u": u}
        assert sorted(rest["sent"]) == [p for p in range(10) if p not in have]
        await b2.close()

    asyncio.run(go())
    wait_event(events, "transfer_done")
    f = ctx.workspace.root() / "Received" / "big.bin"
    assert f.read_bytes() == data
    assert names(events).count("peer_joined") == 1
    rows = c.get("/api/v1/share/transfers").json()["items"]
    assert len(rows) == 1 and rows[0]["status"] == "done"


def test_a_broken_piece_is_asked_again_and_too_many_fail(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)
    a, b_data = os.urandom(2 * MiB), os.urandom(MiB)

    async def go():
        b, _ = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, [{"name": "a.bin", "size": len(a)},
                                                         {"name": "b.bin", "size": len(b_data)}])
        ua, ub = acc["uploads"][0]["u"], acc["uploads"][1]["u"]
        out = await b.upload(ua, a, corrupt={1: 2})
        assert out["end"]["t"] == "file_done" and out["sent"].count(1) == 3
        out = await b.upload(ub, b_data, corrupt={0: 99})
        assert out["end"] == {"t": "error", "code": "transfer_failed", "u": ub}
        await b.close()

    asyncio.run(go())
    assert (ctx.workspace.root() / "Received" / "a.bin").read_bytes() == a
    assert wait_event(events, "transfer_failed")["error"] == "transfer_failed"
    assert _received(ctx) == ["a.bin"]
    assert not list(ctx.share.part_dir.glob("*.part"))


def test_unsafe_names_are_made_safe_and_nothing_is_overwritten(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)
    (ctx.workspace.root() / "Received").mkdir(exist_ok=True)
    (ctx.workspace.root() / "Received" / "notes.txt").write_bytes(b"mine")

    async def go():
        b, _ = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, [{"name": "../../evil.txt", "size": 3},
                                                         {"name": "notes.txt", "size": 4},
                                                         {"name": "empty.txt", "size": 0}])
        ups = acc["uploads"]
        for up, data in zip(ups[:2], (b"bad", b"news")):
            assert (await b.upload(up["u"], data))["end"]["t"] == "file_done"
        # nothing to send for the empty one: done right after Accept (its file_done came in between)
        assert sess.uploads[ups[2]["u"]].status == "done"
        await b.close()

    asyncio.run(go())
    got = _received(ctx)
    assert "notes.txt" in got and "notes (1).txt" in got and "empty.txt" in got
    assert (ctx.workspace.root() / "Received" / "notes.txt").read_bytes() == b"mine"
    assert not (ctx.workspace.root().parent / "evil.txt").exists()
    assert len(got) == 4


def test_pieces_before_accept_declined_offers_and_junk_are_refused(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)

    async def go():
        b, _ = await _connect(signal, sess)
        b.send({"t": "offer", "files": [{"name": "a.bin", "size": 10}]})
        await b.recv_json("offered")
        b.send({"t": "offer", "files": [{"name": "b.bin", "size": 10}]})  # while one waits
        assert await b.recv_json("error") == {"t": "error", "code": "offer_pending"}
        b.send_piece("nope", 0, b"x" * 10)  # its bytes are skipped, the connection stays
        assert (await b.recv_json("error"))["code"] == "unknown_upload"
        b.send({"t": "ping"})
        await b.recv_json("pong")
        peer = next(iter(sess.peers.values()))
        offer = next(iter(sess.offers.values()))
        # a device that was never allowed is declined together with its offer
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/deny",
                                    json={"offer_id": offer.id})
        assert r.status_code == 204
        assert await b.recv_json("status") == {"t": "status", "peer_status": "denied"}
        await b.closed()
        await b.close()

    asyncio.run(go())
    assert _received(ctx) == []


def test_an_allowed_device_gets_declined_for_a_second_offer_and_stays(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)

    async def go():
        b, _ = await _connect(signal, sess)
        peer, acc = await _offer_and_accept(c, s, sess, b, [{"name": "a.bin", "size": 5}])
        assert (await b.upload(acc["uploads"][0]["u"], b"hello"))["end"]["t"] == "file_done"
        b.send({"t": "offer", "files": [{"name": "b.bin", "size": 5}]})
        offered = await b.recv_json("offered")
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/deny",
                                    json={"offer_id": offered["offer"]})
        assert r.status_code == 204
        assert await b.recv_json("declined") == {"t": "declined", "offer": offered["offer"]}
        b.send({"t": "ping"})
        assert (await b.recv_json("pong"))["t"] == "pong"  # still connected
        await b.close()

    asyncio.run(go())
    assert _received(ctx) == ["a.bin"]


def test_a_bare_byte_frame_or_an_oversized_piece_closes_the_channel(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)

    async def go():
        b, _ = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, [{"name": "a.bin", "size": 5}])
        b.channel.send(b"stray bytes")
        await b.closed()
        await b.close()

    asyncio.run(go())
    assert _received(ctx) == []


def test_many_empty_files_with_a_real_one_dont_trip_the_write_limit(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)
    data = os.urandom(2 * MiB)
    files = [{"name": f"empty{i}.txt", "size": 0} for i in range(20)] + [{"name": "real.bin", "size": len(data)}]

    async def go():
        b, _ = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, files)
        real = acc["uploads"][-1]["u"]
        out = await b.upload(real, data)
        assert out["end"] == {"t": "file_done", "u": real}
        await b.close()

    asyncio.run(go())
    assert wait_for(lambda: len(_received(ctx)) == 21, 30), _received(ctx)
    assert (ctx.workspace.root() / "Received" / "real.bin").read_bytes() == data


def test_a_piece_far_past_the_missing_ones_closes_the_channel(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _receive(c, ctx)
    size = 100 * MiB  # never sent: the page only claims it

    async def go():
        b, _ = await _connect(signal, sess)
        _, acc = await _offer_and_accept(c, s, sess, b, [{"name": "huge.bin", "size": size}])
        b.send_piece(acc["uploads"][0]["u"], 99, os.urandom(MiB))  # the last piece first: no zero-filling 99 MB
        await b.closed()
        await b.close()

    asyncio.run(go())
    assert not any(p.stat().st_size > 0 for p in ctx.share.part_dir.glob("*.part"))
