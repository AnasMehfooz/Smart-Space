"""Helpers for the Share and Receive tests: an app with a workspace whose files are in the database."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

from app.db import utcnow


def add_file_rows(ctx, root: Path, files: dict[str, bytes]) -> dict[str, int]:
    """Write files under the workspace root and insert their rows (as if indexed). Returns {rel_path: file_id}."""
    ids: dict[str, int] = {}
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if data is not None:
            p.write_bytes(data)
        st = p.stat() if p.exists() else None
        name = rel.rsplit("/", 1)[-1]
        with ctx.db.write() as conn:
            cur = conn.execute(
                "INSERT INTO files (rel_path, name, ext, kind, size_bytes, mtime_ns, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'document', ?, ?, 'indexed', ?, ?)",
                (rel, name, name.rsplit(".", 1)[-1].lower() if "." in name else "", st.st_size if st else 0,
                 st.st_mtime_ns if st else 0, utcnow(), utcnow()))
            ids[rel] = int(cur.lastrowid)
    return ids


def record_events(ctx, monkeypatch) -> list[tuple[str, dict]]:
    """Capture what the ShareService publishes (instead of going through the SSE stream)."""
    events: list[tuple[str, dict]] = []
    real = ctx.bus.publish

    def publish(topic, event, data):
        if topic == "share":
            events.append((event, data))
        real(topic, event, data)

    monkeypatch.setattr(ctx.bus, "publish", publish)
    return events


def names(events) -> list[str]:
    return [e for e, _ in events]


def wait_event(events, name: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for e, d in events:
            if e == name:
                return d
        time.sleep(0.02)
    raise AssertionError(f"no {name} event in {names(events)}")


def env(client, ctx, root, ids) -> SimpleNamespace:
    return SimpleNamespace(client=client, ctx=ctx, root=root, ids=ids)
