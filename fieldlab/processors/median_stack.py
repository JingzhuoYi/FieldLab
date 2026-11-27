from __future__ import annotations

import shutil
from pathlib import Path
from typing import List, Optional

import cv2
import numpy as np

from .base import StreamingProcessor


class MedianStackProcessor(StreamingProcessor):
    """
    Memory-safe Tiled/Striped Median Stack (景区去路人 / 去除移动物体).

    Why disk-backed + striped?
    - Holding 30 full 24MP float32 frames in RAM requires ~8.6 GB (OOM on Raspberry Pi).
    - Instead, each aligned frame is persisted as lossless uint16 raw binary on disk,
      while a compact proxy stack (<= 960px wide) stays in RAM for instant live preview.
    - During finalize(), frames are memmapped and median is computed in horizontal stripes,
      keeping peak RAM tiny while preserving full 16-bit precision.
    """

    def __init__(self, work_dir: Path, stripe_rows: int = 128, preview_max_edge: int = 960):
        super().__init__(work_dir)
        self.stripe_rows = stripe_rows
        self.preview_max_edge = preview_max_edge
        self._frame_files: List[Path] = []
        self._proxy_frames: List[np.ndarray] = []

    def add_frame(self, rgb_float: np.ndarray) -> None:
        self._count += 1
        if self._shape is None:
            self._shape = rgb_float.shape

        # 1. Persist lossless 16-bit frame to disk cache
        raw_path = self.work_dir / f"median_frame_{self._count:04d}.u16"
        u16 = np.clip(np.rint(rgb_float * 65535.0), 0, 65535).astype(np.uint16)
        u16.tofile(str(raw_path))
        self._frame_files.append(raw_path)

        # 2. Keep a small proxy copy in RAM for instant live preview
        h, w = rgb_float.shape[:2]
        scale = min(1.0, float(self.preview_max_edge) / float(max(h, w)))
        if scale < 1.0:
            proxy = cv2.resize(
                rgb_float,
                (max(1, int(w * scale)), max(1, int(h * scale))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            proxy = rgb_float.copy()
        self._proxy_frames.append(proxy.astype(np.float32))

    def get_live_preview(self) -> Optional[np.ndarray]:
        if not self._proxy_frames:
            return None
        if len(self._proxy_frames) == 1:
            return self._proxy_frames[0]
        stack = np.stack(self._proxy_frames, axis=0)
        return np.median(stack, axis=0).astype(np.float32)

    def finalize(self) -> np.ndarray:
        if not self._frame_files or self._shape is None:
            raise RuntimeError("No frames added to MedianStackProcessor.")

        h, w, c = self._shape
        if len(self._frame_files) == 1:
            mm = np.memmap(str(self._frame_files[0]), dtype=np.uint16, mode="r", shape=(h, w, c))
            out = mm.astype(np.float32) * (1.0 / 65535.0)
            del mm
            return np.clip(out, 0.0, 1.0)

        mmaps = [
            np.memmap(str(p), dtype=np.uint16, mode="r", shape=(h, w, c))
            for p in self._frame_files
        ]
        output = np.empty((h, w, c), dtype=np.float32)

        try:
            for y0 in range(0, h, self.stripe_rows):
                y1 = min(h, y0 + self.stripe_rows)
                stripe_stack = np.stack([m[y0:y1] for m in mmaps], axis=0)
                med_stripe = np.median(stripe_stack, axis=0)
                output[y0:y1] = med_stripe.astype(np.float32) * (1.0 / 65535.0)
        finally:
            for m in mmaps:
                del m

        return np.clip(output, 0.0, 1.0)

    def cleanup(self) -> None:
        self._proxy_frames.clear()
        for p in self._frame_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self._frame_files.clear()
        if self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)
