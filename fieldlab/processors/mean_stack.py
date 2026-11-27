from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np

from .base import StreamingProcessor


class MeanStackProcessor(StreamingProcessor):
    """
    Streaming Mean Stack (模拟 ND 慢门拉丝水流/流云、极低噪点).

    Uses Welford's online running mean in float32:
      mean_n = mean_{n-1} + (frame_n - mean_{n-1}) / n
    - Strictly O(1) RAM regardless of frame count (works for 10 or 500 frames on Raspberry Pi).
    - Live preview is immediately available after every frame with zero extra computation.
    """

    def __init__(self, work_dir: Path):
        super().__init__(work_dir)
        self._mean: Optional[np.ndarray] = None

    def add_frame(self, rgb_float: np.ndarray) -> None:
        self._count += 1
        if self._mean is None:
            self._shape = rgb_float.shape
            self._mean = rgb_float.astype(np.float32, copy=True)
        else:
            # In-place numerically stable running mean
            inv_n = np.float32(1.0 / self._count)
            diff = rgb_float - self._mean
            diff *= inv_n
            self._mean += diff

    def get_live_preview(self) -> Optional[np.ndarray]:
        return self._mean

    def finalize(self) -> np.ndarray:
        if self._mean is None:
            raise RuntimeError("No frames added to MeanStackProcessor.")
        return np.clip(self._mean, 0.0, 1.0)
