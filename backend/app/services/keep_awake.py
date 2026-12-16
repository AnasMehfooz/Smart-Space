"""Keep the PC awake while a share transfer runs (spec section 11, both modes). The display may still turn off.

Windows: SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) at the start, ES_CONTINUOUS alone when no
transfer runs anymore. Elsewhere it does nothing. The state belongs to the calling thread, so the calls go through
one small worker thread of their own (FastAPI calls us from many)."""

from __future__ import annotations

import queue
import sys
import threading

from app.logging_setup import get_logger

log = get_logger("share")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwake:
    def __init__(self) -> None:
        self.on = False
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def set(self, on: bool) -> None:
        with self._lock:
            if on == self.on:
                return
            self.on = on
            if sys.platform != "win32":
                return
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="share-keep-awake", daemon=True)
                self._thread.start()
            self._q.put(on)

    def _run(self) -> None:
        import ctypes

        while True:
            on = self._q.get()
            if on is None:
                return
            flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(flags)
            except Exception as e:
                log.warning("share_keep_awake_failed", error=e.__class__.__name__)

    def close(self) -> None:
        self.set(False)
        if self._thread is not None:
            self._q.put(None)
            self._thread.join(2)
            self._thread = None
