"""Keep the computer from idle-sleeping while phones are connected (outdoor mode)."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from typing import Optional

logger = logging.getLogger(__name__)


class KeepAwake:
    """Windows: SetThreadExecutionState on a dedicated thread. macOS: `caffeinate -i -w <pid>`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None

    @property
    def active(self) -> bool:
        return self._active

    def enable(self) -> None:
        with self._lock:
            if self._active:
                return
            try:
                if sys.platform == "win32":
                    self._stop.clear()
                    self._thread = threading.Thread(target=self._win_hold, name="KeepAwake", daemon=True)
                    self._thread.start()
                elif sys.platform == "darwin" and shutil.which("caffeinate"):
                    self._proc = subprocess.Popen(
                        ["caffeinate", "-i", "-w", str(os.getpid())],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                self._active = True
            except Exception as exc:  # never break the app over this
                logger.warning("Could not prevent sleep: %s", exc)

    def disable(self) -> None:
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=2.0)
                self._thread = None
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None

    def _win_hold(self) -> None:
        # The execution state belongs to the calling thread, so this thread stays alive while active.
        try:
            import ctypes

            es_continuous, es_system_required = 0x80000000, 0x00000001
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetThreadExecutionState(es_continuous | es_system_required)
            self._stop.wait()
            kernel32.SetThreadExecutionState(es_continuous)
        except Exception as exc:
            logger.warning("Could not prevent sleep: %s", exc)
