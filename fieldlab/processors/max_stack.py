from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np

from .base import StreamingProcessor


class MaxStackProcessor(StreamingProcessor):
    """
    Streaming Max / Lighten Stack (星轨、车轨、烟花).

    Updates a single float32 canvas in-place via element-wise max.
    - Strictly O(1) RAM.
    - Watch star trails or light trails grow live after every shutter click.
    """

    def __init__(self, work_dir: Path):
        super().__init__(work_dir)
        self._canvas: Optional[np.ndarray] = None

    def add_frame(self, rgb_float: np.ndarray) -> None:
        self._count += 1
        if self._canvas is None:
            self._shape = rgb_float.shape
            self._canvas = rgb_float.astype(np.float32, copy=True)
        else:
            np.maximum(self._canvas, rgb_float, out=self._canvas)

    def get_live_preview(self) -> Optional[np.ndarray]:
        return self._canvas

    def finalize(self) -> np.ndarray:
        if self._canvas is None:
            raise RuntimeError("No frames added to MaxStackProcessor.")
        return np.clip(self._canvas, 0.0, 1.0)
