"""Send over the LAN (BE-70 M4): Allow before any byte, downloads with Range/ETag resume, re-checks, progress."""

import os
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import share as share_mod
from app.share_server import content_disposition, parse_range
from tests.conftest import auth
from tests.share_utils import add_file_rows, names, record_events, wait_event

LAN_HOST = "192.168.1.24"
DATA = bytes(range(256)) * 4000  # 1,024,000 bytes


@pytest.fixture
def dl(config, tmp_path, monkeypatch):
    monkeypatch.setattr(share_mod, "lan_addresses", lambda: ([LAN_HOST], LAN_HOST))
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(config)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = c.app.state.ctx
        ctx.share.wrong_code_delay = 0
        ids = add_file_rows(ctx, root, {"Report.pdf": DATA, "Mietvertrag_über 2024.pdf": b"%PDF", "empty.txt": b""})
        events = record_events(ctx, monkeypatch)

        def allowed_device(file_names=("Report.pdf",)):
            s = c.post("/api/v1/share/sessions", json={"direction": "send",
                                                       "file_ids": [ids[n] for n in file_names]}).json()
            slug = s["url"].rsplit("/", 1)[-1]
            d = TestClient(ctx.share.app, base_url=f"http://{LAN_HOST}:8731")
            assert d.post(f"/s/{slug}/auth", json={"code": s["code"]}).status_code == 200
            pid = wait_event(events, "peer_joined")["peer"]["id"]
            return s, slug, d, pid

        yield c, ctx, ids, root, events, allowed_device


def history(ctx):
    return [dict(r) for r in ctx.db.query("SELECT * FROM share_transfers ORDER BY id")]


def test_no_byte_before_allow_then_full_download(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    r = d.get(f"/s/{slug}/files/0")
    assert r.status_code == 403 and r.json()["error"]["code"] == "NOT_ALLOWED_YET"
    assert TestClient(ctx.share.app, base_url=f"http://{LAN_HOST}:1").get(f"/s/{slug}/files/0").status_code == 403
    assert history(ctx) == []
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow").status_code == 204
    r = d.get(f"/s/{slug}/files/0")
    assert r.status_code == 200 and r.content == DATA
    st = (root / "Report.pdf").stat()
    assert r.headers["accept-ranges"] == "bytes" and r.headers["etag"] == f'"{st.st_size}-{st.st_mtime_ns}"'
    assert r.headers["last-modified"].endswith("GMT") and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == "attachment; filename=\"Report.pdf\"; filename*=UTF-8''Report.pdf"
    assert r.headers["content-length"] == str(len(DATA)) and r.headers["cache-control"] == "no-store"
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)
    assert rows[0]["direction"] == "send" and rows[0]["file_id"] == ids["Report.pdf"] and rows[0]["finished_at"]
    started = wait_event(events, "transfer_started")
    assert started["file_name"] == "Report.pdf" and started["size_bytes"] == len(DATA) and started["mode"] == "lan"
    assert wait_event(events, "transfer_done")["transfer_id"] == rows[0]["id"] == started["transfer_id"]
    assert "transfer_progress" in names(events)


def test_range_resume_counts_into_the_same_transfer(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    r = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-999"})
    assert r.status_code == 206 and r.content == DATA[:1000]
    assert r.headers["content-range"] == f"bytes 0-999/{len(DATA)}"
    assert history(ctx)[0]["status"] == "in_progress"
    ctx.share.check_paused(stall_s=0)  # the phone's Wi-Fi went off
    assert wait_event(events, "transfer_paused")["bytes_done"] == 1000
    etag = r.headers["etag"]
    r = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=1000-", "If-Range": etag})
    assert r.status_code == 206 and r.content == DATA[1000:]
    assert r.headers["content-range"] == f"bytes 1000-{len(DATA) - 1}/{len(DATA)}"
    assert r.headers["content-length"] == str(len(DATA) - 1000)
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)
    # downloading it again from the start is a new transfer
    assert d.get(f"/s/{slug}/files/0").content == DATA
    assert len(history(ctx)) == 2


def test_range_edge_cases(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device(("Report.pdf", "empty.txt"))
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    r = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=-100"})
    assert r.status_code == 206 and r.content == DATA[-100:]
    r = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes={len(DATA)}-"})
    assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{len(DATA)}"
    r = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=10-20", "If-Range": '"other-version"'})
    assert r.status_code == 200 and r.content == DATA  # stale partial copy: whole file
    r = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-1,5-6"})
    assert r.status_code == 200 and len(r.content) == len(DATA)  # several ranges: whole file
    head = d.head(f"/s/{slug}/files/0")
    assert head.status_code == 200 and head.headers["content-length"] == str(len(DATA)) and head.content == b""
    e = d.get(f"/s/{slug}/files/1")
    assert e.status_code == 200 and e.content == b""
    assert d.get(f"/s/{slug}/files/7").status_code == 404
    assert d.get(f"/s/{slug}/files/abc").status_code == 422


def test_changed_removed_or_excluded_file_is_refused(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device(("Report.pdf", "Mietvertrag_über 2024.pdf"))
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    p = root / "Report.pdf"
    p.write_bytes(DATA + b"more")
    r = d.get(f"/s/{slug}/files/0")
    assert r.status_code == 409 and r.json()["error"]["code"] == "FILE_CHANGED"
    assert "changed on the PC" in r.json()["error"]["message"]
    # same size, new mtime: still changed
    p.write_bytes(DATA)
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    assert d.get(f"/s/{slug}/files/0").status_code == 409
    other = ids["Mietvertrag_über 2024.pdf"]
    with ctx.db.write() as conn:
        conn.execute("INSERT INTO exclusions (pattern, builtin) VALUES ('Mietvertrag*', 0)")
    ctx.workspace._matcher = None
    assert d.get(f"/s/{slug}/files/1").status_code == 404
    with ctx.db.write() as conn:
        conn.execute("DELETE FROM exclusions WHERE pattern = 'Mietvertrag*'")
        conn.execute("DELETE FROM files WHERE id = ?", (other,))
    ctx.workspace._matcher = None
    assert d.get(f"/s/{slug}/files/1").status_code == 404
    assert history(ctx) == []  # nothing was sent


def test_removed_from_share_and_closed_session(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device(("Report.pdf", "Mietvertrag_über 2024.pdf"))
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    c.delete(f"/api/v1/share/sessions/{s['id']}/files/{ids['Report.pdf']}")
    assert d.get(f"/s/{slug}/files/0").status_code == 404
    st = d.get(f"/s/{slug}/state").json()
    assert [f["index"] for f in st["files"]] == [1]
    r = d.get(f"/s/{slug}/files/1")
    assert r.status_code == 200 and r.content == b"%PDF"
    assert "filename*=UTF-8''Mietvertrag_%C3%BCber%202024.pdf" in r.headers["content-disposition"]
    assert 'filename="Mietvertrag__ber 2024.pdf"' in r.headers["content-disposition"]
    c.delete(f"/api/v1/share/sessions/{s['id']}")
    assert d.get(f"/s/{slug}/files/1").status_code == 404


def test_receive_session_has_no_downloads(dl):
    c, ctx, ids, root, events, _ = dl
    s = c.post("/api/v1/share/sessions", json={"direction": "receive"}).json()
    slug = s["url"].rsplit("/", 1)[-1]
    d = TestClient(ctx.share.app, base_url=f"http://{LAN_HOST}:8731")
    d.post(f"/s/{slug}/auth", json={"code": s["code"]})
    pid = wait_event(events, "peer_joined")["peer"]["id"]
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    assert d.get(f"/s/{slug}/files/0").status_code == 404


@pytest.mark.parametrize("header,size,expected", [
    (None, 10, None), ("bytes=0-", 10, (0, 9)), ("bytes=2-4", 10, (2, 4)), ("bytes=5-100", 10, (5, 9)),
    ("bytes=-3", 10, (7, 9)), ("bytes=-30", 10, (0, 9)), ("bytes=10-", 10, "unsatisfiable"),
    ("bytes=-0", 10, "unsatisfiable"), ("bytes=4-2", 10, None), ("items=0-1", 10, None), ("bytes=a-b", 10, None),
    ("bytes=0-1,3-4", 10, None), ("bytes=0-", 0, "unsatisfiable"),
])
def test_parse_range(header, size, expected):
    assert parse_range(header, size) == expected


def test_content_disposition():
    assert content_disposition('a"b\\c;d.txt') == "attachment; filename=\"a_b_c_d.txt\"; filename*=UTF-8''a%22b%5Cc%3Bd.txt"


# ---- review fixes ----------------------------------------------------------------------------------------------
def test_deny_stops_a_running_download(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    f = ctx.share.open_shared(sess, sf, root / "Report.pdf")
    ctx.share.download_transfer(sess, peer, sf, 0)
    gen = ctx.share.iter_file(sess, peer, f, sf, 0, sf.size - 1)
    assert len(next(gen)) == 256 * 1024
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/deny").status_code == 204
    assert list(gen) == []  # nothing more after the PC said no
    row = history(ctx)[0]
    assert row["status"] == "cancelled" and row["error"] == "denied"
    assert d.get(f"/s/{slug}/files/0").status_code == 403


def test_a_file_that_cant_be_opened_gets_a_clean_error(dl, monkeypatch):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")

    def locked(*a, **k):
        raise PermissionError(13, "Permission denied", str(root / "Report.pdf"))

    monkeypatch.setattr(share_mod, "open", locked, raising=False)
    r = d.get(f"/s/{slug}/files/0")
    assert r.status_code == 404 and r.json()["error"]["code"] == "FILE_NOT_FOUND"
    assert "Report" not in r.text
    assert history(ctx) == []


def test_tail_probes_dont_mark_a_download_done(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    assert d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=-100"}).status_code == 206
    assert history(ctx) == []  # a seek or probe alone isn't a download
    d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-999"})
    d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=-100"})
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "in_progress"
    assert ctx.share.get(s["id"]).transfers[f"send:{pid}:0"].bytes_done == 1100  # two slices, not the whole file
    d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=1000-"})
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)


def test_resume_after_a_drop_mid_chunk_is_counted(dl):
    """The device got 2 chunks, the connection dropped, the browser resumes where its file ends."""
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    ctx.share.download_transfer(sess, peer, sf, 0)
    gen = ctx.share.iter_file(sess, peer, ctx.share.open_shared(sess, sf, root / "Report.pdf"), sf, 0, sf.size - 1)
    got = next(gen) + next(gen)
    gen.close()  # the phone's Wi-Fi went off
    r = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes={len(got)}-"})
    assert got + r.content == DATA
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)


def test_segmented_download_out_of_order_is_done(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    a = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-99"}).content
    c2 = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=512000-"}).content
    b = d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=100-511999"}).content
    assert a + b + c2 == DATA
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done"


def test_removing_a_file_from_the_share_ends_its_download(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    ctx.share.download_transfer(sess, peer, sf, 0)
    gen = ctx.share.iter_file(sess, peer, ctx.share.open_shared(sess, sf, root / "Report.pdf"), sf, 0, sf.size - 1)
    next(gen)
    c.delete(f"/api/v1/share/sessions/{s['id']}/files/{ids['Report.pdf']}")
    assert list(gen) == []
    assert history(ctx)[0]["status"] == "cancelled"


def test_segmented_download_second_half_first(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    half = len(DATA) // 2
    r2 = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes={half}-"})
    assert history(ctx) == []  # alone it could be a probe
    r1 = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes=0-{half - 1}"})
    assert r1.content + r2.content == DATA
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)


def _stream(ctx, sess, peer, sf, root, start, end=None):
    end = sf.size - 1 if end is None else end
    ctx.share.download_transfer(sess, peer, sf, start)
    return ctx.share.iter_file(sess, peer, ctx.share.open_shared(sess, sf, root / "Report.pdf"), sf, start, end)


def test_a_tail_stream_that_began_before_the_row_counts(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    half = 512 * 1024
    tail = _stream(ctx, sess, peer, sf, root, half)
    first = next(tail)  # the tail stream is running, no row yet
    head = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes=0-{half - 1}"}).content  # the row starts now
    rest = b"".join(tail)
    assert head + first + rest == DATA
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)


def test_not_done_until_the_last_chunk_was_sent(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    gen = _stream(ctx, sess, peer, sf, root, 0)
    got = b""
    while len(got) < len(DATA):
        got += next(gen)  # the last chunk was handed out...
    gen.close()  # ...but the connection dropped while it was being sent
    assert got == DATA and history(ctx)[0]["status"] == "in_progress"
    r = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes={len(DATA) - 1000}-"})  # the browser resumes
    assert r.content == DATA[-1000:]
    assert history(ctx)[0]["status"] == "done"


def test_many_tiny_range_requests_stay_cheap(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    t0 = time.perf_counter()
    for i in range(1, 2001):
        assert len(b"".join(_stream(ctx, sess, peer, sf, root, 2 * i, 2 * i))) == 1
    assert len(sess.sent_ranges[f"send:{pid}:0"]) <= share_mod.MAX_SENT_RANGES
    assert time.perf_counter() - t0 < 30


def test_concurrent_slices_are_all_counted(dl):
    import sys
    import threading

    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    ctx.share.download_transfer(sess, peer, sf, 0)
    key = f"send:{pid}:0"
    n = 50
    step = sf.size // n
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        ths = [threading.Thread(target=ctx.share._count_sent,
                                args=(sess, key, sf.size, i * step, sf.size if i == n - 1 else (i + 1) * step,
                                      sess.transfers[key]))
               for i in range(n)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
    finally:
        sys.setswitchinterval(old)
    assert sess.sent_ranges[key] == [[0, sf.size]]


def test_a_stream_of_a_finished_download_counts_for_nothing_later(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    a, b = _stream(ctx, sess, peer, sf, root, 0), _stream(ctx, sess, peer, sf, root, 0)
    next(b)  # a second request for the same download (a browser retry) is running too
    assert b"".join(a) == DATA and history(ctx)[0]["status"] == "done"
    b"".join(b)  # it keeps going after the download is done
    assert d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-999"}).content == DATA[:1000]  # later: 1000 bytes
    rows = history(ctx)
    assert len(rows) == 2 and rows[1]["status"] == "in_progress"
    assert ctx.share.get(s["id"]).transfers[f"send:{pid}:0"].bytes_done == 1000


def test_a_failed_download_leaves_nothing_for_the_next(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    half = 512 * 1024
    a = _stream(ctx, sess, peer, sf, root, 0, half - 1)
    next(a)
    assert b"".join(_stream(ctx, sess, peer, sf, root, half)) == DATA[half:]  # the second half is sent

    class Broken:
        def __init__(self, f): self.f = f
        def seek(self, *x): return self.f.seek(*x)
        def read(self, n): raise OSError("disk")
        def close(self): self.f.close()

    broken = Broken(ctx.share.open_shared(sess, sf, root / "Report.pdf"))
    assert list(ctx.share.iter_file(sess, peer, broken, sf, 262144, half - 1)) == []  # a read fails
    a.close()
    assert history(ctx)[0]["status"] == "failed"
    d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes=0-{half - 1}"})  # a new download gets the first half only
    rows = history(ctx)
    assert len(rows) == 2 and rows[1]["status"] == "in_progress"
    assert sess.transfers[f"send:{pid}:0"].bytes_done == half


def test_many_old_probes_dont_stop_a_full_download_from_being_done(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    for i in range(share_mod.MAX_SENT_RANGES + 5):
        p = 800000 + 3 * i
        assert d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes={p}-{p}"}).status_code == 206
    assert d.get(f"/s/{slug}/files/0").content == DATA
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "done" and rows[0]["bytes_done"] == len(DATA)


def test_old_probes_dont_count_into_a_new_download(dl, monkeypatch):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    assert d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=1000-"}).status_code == 206  # a probe, no row
    sess = ctx.share.get(s["id"])
    key = f"send:{pid}:0"
    sess.sent_at[key] -= share_mod.NO_ROW_SLICES_TTL_S + 1  # ...long ago
    d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-999"})
    rows = history(ctx)
    assert len(rows) == 1 and rows[0]["status"] == "in_progress" and sess.transfers[key].bytes_done == 1000


def test_a_lone_stream_stops_counting_once_its_download_ended(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    half = 512 * 1024
    lone = _stream(ctx, sess, peer, sf, root, half)  # a Range stream with no download running
    next(lone)
    assert d.get(f"/s/{slug}/files/0").content == DATA  # a full download runs and ends while it streams
    next(lone)  # it joins that download...
    assert history(ctx)[0]["status"] == "done"
    b"".join(lone)  # ...and counts for nothing once it ended
    r = d.get(f"/s/{slug}/files/0", headers={"Range": f"bytes=0-{half + 262144 - 1}"})  # a new partial download
    assert r.status_code == 206
    rows = history(ctx)
    assert len(rows) == 2 and rows[1]["status"] == "in_progress"


def test_a_read_error_fails_only_the_streams_own_download(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]

    class FailsLater:
        def __init__(self, f): self.f, self.n = f, 0
        def seek(self, *x): return self.f.seek(*x)
        def read(self, n):
            self.n += 1
            if self.n > 1:
                raise OSError("disk")
            return self.f.read(n)
        def close(self): self.f.close()

    ctx.share.download_transfer(sess, peer, sf, 0)
    old = ctx.share.iter_file(sess, peer, FailsLater(ctx.share.open_shared(sess, sf, root / "Report.pdf")), sf, 0,
                              sf.size - 1)
    next(old)  # belongs to the first download
    assert d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=262144-"}).status_code == 206  # which then ends
    assert history(ctx)[0]["status"] == "done"
    d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-999"})  # a second download is running
    list(old)  # the old stream's read fails
    assert history(ctx)[1]["status"] == "in_progress"


def test_a_request_made_during_a_download_belongs_to_it(dl):
    c, ctx, ids, root, events, allowed_device = dl
    s, slug, d, pid = allowed_device()
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow")
    sess = ctx.share.get(s["id"])
    peer, sf = sess.peers[pid], sess.files[0]
    a = _stream(ctx, sess, peer, sf, root, 0)
    b = _stream(ctx, sess, peer, sf, root, 0)  # arrives while a runs; its first chunk is only read later
    assert b"".join(a) == DATA and history(ctx)[0]["status"] == "done"
    assert b"".join(b) == DATA  # sent after that download ended: counts for nothing
    d.get(f"/s/{slug}/files/0", headers={"Range": "bytes=0-999"})
    rows = history(ctx)
    assert len(rows) == 2 and rows[1]["status"] == "in_progress"
