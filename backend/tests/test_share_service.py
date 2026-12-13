"""ShareService unit tests (BE-70 M1): create, files, expiry, idle close, close, code check, purge scope."""

import re
import time

import pytest
from fastapi.testclient import TestClient

from app.errors import AppError
from app.main import create_app
from app.services import share as share_mod
from tests.conftest import auth
from tests.share_utils import add_file_rows, names, record_events


@pytest.fixture
def svc_env(config, tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(config)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = c.app.state.ctx
        ids = add_file_rows(ctx, root, {"Mietvertrag.pdf": b"%PDF-1.4 rent" * 100, "Notes/todo.txt": b"milk",
                                        "Backups/old.zip": b"zip"})
        yield ctx, root, ids, record_events(ctx, monkeypatch)


def test_create_send_session(svc_env):
    ctx, root, ids, _ = svc_env
    sess = ctx.share.create("lan", "send", [ids["Mietvertrag.pdf"], ids["Notes/todo.txt"]], "192.168.1.24")
    assert re.fullmatch(r"\d{6}", sess.code) and len(sess.key) >= 22  # 6 digits, >= 128-bit key
    assert re.fullmatch(f"[{share_mod.SLUG_ALPHABET}]{{4}}", sess.slug)
    assert abs(sess.expires_at - (time.time() + 600)) < 5
    assert [f.index for f in sess.files.values()] == [0, 1]
    assert sess.files[0].size == (root / "Mietvertrag.pdf").stat().st_size
    out = ctx.share.session_out(sess, 8731)
    assert out["url"] == f"http://192.168.1.24:8731/s/{sess.slug}" and out["qr_url"] == out["url"] + "#k=" + sess.key
    assert out["status"] == "waiting" and out["save_folder"] is None and out["expires_at"].endswith("Z")
    assert ctx.share.get(sess.id) is sess


def test_create_validation(svc_env, tmp_path):
    ctx, root, ids, _ = svc_env

    def code_of(*args):
        with pytest.raises(AppError) as e:
            ctx.share.create(*args)
        return e.value.code

    assert code_of("lan", "send", [999999], "h") == "FILE_NOT_FOUND"
    assert code_of("lan", "send", [], "h") == "VALIDATION_ERROR"
    assert code_of("lan", "receive", [ids["Mietvertrag.pdf"]], "h") == "VALIDATION_ERROR"
    assert code_of("anywhere", "send", [ids["Mietvertrag.pdf"]], "h") == "ANYWHERE_UNAVAILABLE"
    # a row pointing outside the workspace, and a file that is gone from disk
    (tmp_path / "secret.txt").write_text("x")
    out_ids = add_file_rows(ctx, root, {"../secret.txt": None, "gone.txt": b"x"})
    (root / "gone.txt").unlink()
    assert code_of("lan", "send", [out_ids["../secret.txt"]], "h") == "FILE_NOT_FOUND"
    assert code_of("lan", "send", [out_ids["gone.txt"]], "h") == "FILE_NOT_FOUND"
    # excluded after it was indexed
    with ctx.db.write() as conn:
        conn.execute("INSERT INTO exclusions (pattern, builtin) VALUES ('Backups/**', 0)")
    ctx.workspace._matcher = None
    assert code_of("lan", "send", [ids["Backups/old.zip"]], "h") == "FILE_NOT_FOUND"


def test_no_workspace(config):
    with TestClient(create_app(config)) as c:
        with pytest.raises(AppError) as e:
            c.app.state.ctx.share.create("lan", "receive", None, "h")
        assert e.value.code == "WORKSPACE_NOT_SET"


def test_add_and_remove_files_keep_indices(svc_env):
    ctx, _, ids, _ = svc_env
    sess = ctx.share.create("lan", "send", [ids["Mietvertrag.pdf"]], "h")
    ctx.share.add_files(sess.id, [ids["Notes/todo.txt"], ids["Mietvertrag.pdf"]])  # duplicate ignored
    assert [(f.index, f.file_id) for f in sess.files.values()] == [(0, ids["Mietvertrag.pdf"]), (1, ids["Notes/todo.txt"])]
    ctx.share.remove_file(sess.id, ids["Mietvertrag.pdf"])
    ctx.share.add_files(sess.id, [ids["Mietvertrag.pdf"]])
    assert sorted(sess.files) == [1, 2]  # an index is never reused
    with pytest.raises(AppError):
        ctx.share.remove_file(sess.id, 424242)
    recv = ctx.share.create("lan", "receive", None, "h")
    with pytest.raises(AppError):
        ctx.share.add_files(recv.id, [ids["Mietvertrag.pdf"]])
    assert ctx.share.session_out(recv, 1)["save_folder"] == "Received"


def test_link_expires_after_ten_minutes(svc_env):
    ctx, _, ids, events = svc_env
    sess = ctx.share.create("lan", "receive", None, "h")
    ctx.share.sweep(now=time.time() + 599)
    assert ctx.share.get(sess.id).status == "waiting"
    ctx.share.sweep(now=time.time() + 601)
    with pytest.raises(AppError) as e:
        ctx.share.get(sess.id)
    assert e.value.code == "SHARE_EXPIRED" and e.value.status == 410
    assert ("session_expired", {"session_id": sess.id, "reason": "link_expired"}) in events
    # the tombstone is forgotten after an hour: then it's just unknown
    ctx.share.sweep(now=time.time() + 601 + 3600)
    with pytest.raises(AppError) as e:
        ctx.share.get(sess.id)
    assert e.value.code == "SHARE_SESSION_NOT_FOUND"


def test_connected_session_closes_after_30_idle_minutes(svc_env):
    ctx, _, _, events = svc_env
    sess = ctx.share.create("lan", "receive", None, "h")
    sess.status = "connected"  # a device was allowed: the 10-minute link expiry no longer applies
    sess.peers["p1"] = share_mod.Peer("p1", "Pixel 8", None, status="allowed")
    ctx.share.sweep(now=time.time() + 25 * 60)
    assert sess.status == "connected"
    ctx.share.sweep(now=time.time() + 31 * 60)
    assert sess.status == "expired" and ("session_expired", {"session_id": sess.id, "reason": "idle"}) in events


def test_devices_the_pc_never_allowed_dont_keep_the_share_open(svc_env):
    ctx, _, _, events = svc_env
    sess = ctx.share.create("lan", "receive", None, "h")
    for i in range(3):  # unlocking again and again doesn't count as activity
        ctx.share.add_peer(sess, "Pixel 8", "192.168.1.30")
    assert sess.status == "connected"
    ctx.share.sweep(now=time.time() + 15 * 60)
    assert sess.status == "connected"  # someone joined just before the 10 minutes: the PC user gets time
    ctx.share.sweep(now=time.time() + 21 * 60)
    assert sess.status == "expired"
    assert ("session_expired", {"session_id": sess.id, "reason": "link_expired"}) in events


def test_close_deletes_part_files_and_cancels_transfers(svc_env):
    ctx, _, ids, events = svc_env
    sess = ctx.share.create("lan", "receive", None, "h")
    part = ctx.share.part_dir / "abc.part"
    part.write_bytes(b"half")
    peer = share_mod.Peer("p1", "Pixel 8", "192.168.1.30", status="allowed")
    sess.peers[peer.id] = peer
    sess.uploads["abc"] = share_mod.Upload("abc", "p1", "o1", "x.bin", 10, None, part, received=4, status="uploading")
    t = ctx.share.start_transfer(sess, "recv:abc", peer, "x.bin", 10)
    ctx.share.close(sess.id)
    assert not part.exists()
    with pytest.raises(AppError) as e:
        ctx.share.get(sess.id)
    assert e.value.code == "SHARE_SESSION_NOT_FOUND"
    row = ctx.db.query_one("SELECT status, error, finished_at FROM share_transfers WHERE id = ?", (t.id,))
    assert row["status"] == "cancelled" and row["finished_at"]
    assert names(events)[-2:] == ["transfer_failed", "session_closed"]
    with pytest.raises(AppError):
        ctx.share.close(sess.id)


def test_check_code_and_key(svc_env):
    ctx, *_ = svc_env
    sess = ctx.share.create("lan", "receive", None, "h")
    assert ctx.share.check_code(sess, sess.code, None)
    assert ctx.share.check_code(sess, f"{sess.code[:3]} {sess.code[3:]}", None)  # "482 915" as shown
    assert ctx.share.check_code(sess, None, sess.key)
    assert not ctx.share.check_code(sess, "000000" if sess.code != "000000" else "111111", None)
    assert not ctx.share.check_code(sess, None, sess.key[:-1] + "A" if sess.key[-1] != "A" else sess.key[:-1] + "B")
    assert not ctx.share.check_code(sess, None, None)


def test_old_part_files_are_cleaned_on_start(config):
    part_dir = config.tmp_dir / "share"
    part_dir.mkdir(parents=True)
    old, new = part_dir / "old.part", part_dir / "new.part"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    import os
    past = time.time() - 25 * 3600
    os.utime(old, (past, past))
    with TestClient(create_app(config)):
        pass
    # sessions live in memory: no .part file can be resumed after a restart, whatever its age
    assert not old.exists() and not new.exists()


def test_history_and_purge_scope(svc_env):
    ctx, _, _, _ = svc_env
    sess = ctx.share.create("lan", "receive", None, "h")
    peer = share_mod.Peer("p1", "iPhone", None, status="allowed")
    t = ctx.share.start_transfer(sess, "k", peer, "a.jpg", 5)
    ctx.share.progress(sess, t, 5, force=True)
    ctx.share.finish_transfer(sess, t, "done", saved_rel_path="Received/a.jpg")
    page = ctx.share.transfers(50, 0, "receive", "lan")
    assert page["total"] == 1 and page["items"][0]["saved_rel_path"] == "Received/a.jpg"
    assert page["items"][0]["bytes_done"] == 5 and page["items"][0]["status"] == "done"
    assert ctx.share.transfers(50, 0, "send", None)["total"] == 0
    res = ctx.purge.purge("shares", None, True)
    assert res["items_deleted"] == 1 and ctx.share.transfers(50, 0, None, None)["total"] == 0
