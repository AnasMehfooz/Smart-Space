"""The other device in its own process (like a real phone): join, authenticate, download one file, print JSON lines.
Used by the large-file tests: two aiortc stacks in one Python process starve each other under load.

    python -m tests.anywhere_browser_proc <signal_url> <slug> <key> <f> <pieces> <out_dir> [stop_after] [state.json]
"""

import asyncio
import json
import sys
import time
from pathlib import Path

from tests.share_anywhere_utils import Browser


def emit(**kw):
    print(json.dumps(kw), flush=True)


async def main(url, slug, key, f, pieces, out_dir, stop_after, state_path):
    out_dir = Path(out_dir)
    state = json.loads(Path(state_path).read_text()) if state_path and Path(state_path).exists() else {}
    b = Browser(url, slug, rejoin=state.get("rejoin"))
    first = await b.join()
    if first.get("t") != "joined":
        emit(t="join_failed", reply=first)
        return
    await asyncio.wait_for(b.opened.wait(), 30)
    reply = await b.auth(key, resume_token=state.get("resume_token"))
    emit(t="auth", reply={k: reply.get(k) for k in ("t", "peer_status")})
    if reply.get("t") != "auth_ok":
        return
    if state_path:
        Path(state_path).write_text(json.dumps({"rejoin": b.joined["rejoin"], "resume_token": reply["resume_token"]}))
    if reply["peer_status"] != "allowed":
        await b.recv_json("status", 60)
    await b.recv_json("files", 30)
    have = {int(p.stem): p.read_bytes() for p in out_dir.glob("*.piece")}
    t0 = time.time()

    class Saving(dict):  # store every verified piece on disk right away (like IndexedDB)
        def __setitem__(self, p, data):
            (out_dir / f"{p}.piece").write_bytes(data)
            super().__setitem__(p, data)

    saving = Saving(have)
    res = await b.download(f, pieces, stop_after=stop_after, timeout=600, _store=saving)
    emit(t="result", sent=res["sent"], end=res["end"], stored=len(res["pieces"]), seconds=round(time.time() - t0, 1))
    if stop_after is not None:
        import os
        os._exit(0)  # gone without a goodbye, like mobile data switched off
    await b.close()


if __name__ == "__main__":
    a = sys.argv[1:]
    asyncio.run(main(a[0], a[1], a[2], int(a[3]), int(a[4]), a[5], int(a[6]) if len(a) > 6 and a[6] != "-" else None,
                     a[7] if len(a) > 7 else None))
