from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Set

from ..core.io_image import is_supported_image, wait_until_file_stable
from .base import FrameCallback, FrameSource

logger = logging.getLogger(__name__)


class FolderWatcherSource(FrameSource):
    """
    Cross-platform polling folder watcher (macOS & Raspberry Pi Linux).

    Detects new RAW/JPEG/TIFF files dropped into `watch_dir`, waits for each file
    to finish writing, and forwards it to the streaming pipeline callback.
    """

    def __init__(
        self,
        watch_dir: Path,
        on_frame: FrameCallback,
        poll_interval: float = 0.4,
        process_existing: bool = False,
    ):
        self.watch_dir = watch_dir
        self.on_frame = on_frame
        self.poll_interval = poll_interval
        self.process_existing = process_existing

        self._seen: Set[Path] = set()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> None:
        self.watch_dir.mkdir(parents=True, exist_ok=True)
        if not self.process_existing:
            for p in self.watch_dir.iterdir():
                if p.is_file() and is_supported_image(p):
                    self._seen.add(p.resolve())

        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="FolderWatcher", daemon=True)
        self._thread.start()
        logger.info("FolderWatcherSource started on %s", self.watch_dir)

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                candidates = sorted(
                    (p for p in self.watch_dir.iterdir() if p.is_file() and is_supported_image(p)),
                    key=lambda p: p.stat().st_mtime,
                )
                for p in candidates:
                    resolved = p.resolve()
                    if resolved in self._seen:
                        continue
                    if wait_until_file_stable(resolved, timeout_sec=10.0, check_interval=0.15):
                        self._seen.add(resolved)
                        logger.info("Detected new frame: %s", resolved.name)
                        self.on_frame(resolved)
            except Exception as exc:
                logger.warning("FolderWatcher error: %s", exc)
            self._stop_event.wait(self.poll_interval)

    def status_dict(self) -> dict:
        return {
            "source_type": "folder_watcher",
            "connected": self._running,
            "camera_model": f"文件夹监听 ({self.watch_dir.name})",
            "watch_dir": str(self.watch_dir),
        }
