from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np

from .base import StreamingProcessor


VALID_BLEND_MODES = ("screen", "average", "multiply")


class DoubleExposureProcessor(StreamingProcessor):
    """
    Streaming Double / Multiple Exposure Synthesis (二次曝光 / 多重曝光).

    Blends 2 or more exposures into a single artistic composite in O(1) RAM:
    - `screen`   (滤色，默认): 1 - (1 - A)(1 - B) — 胶片经典重曝，暗部剪影自然透出第二张画面
    - `average`  (透明叠化)  : 柔和等权叠加，梦幻半透明叠影
    - `multiply` (正片叠底)  : A * B — 亮底剪影内嵌第二张纹理
    """

    def __init__(self, work_dir: Path, blend_mode: str = "screen"):
        super().__init__(work_dir)
        self.blend_mode = blend_mode if blend_mode in VALID_BLEND_MODES else "screen"
        self._canvas: Optional[np.ndarray] = None

    def add_frame(self, rgb_float: np.ndarray) -> None:
        self._count += 1
        frame = np.clip(rgb_float, 0.0, 1.0).astype(np.float32, copy=False)
        if self._canvas is None:
            self._shape = frame.shape
            self._canvas = frame.copy()
            return

        if self.blend_mode == "screen":
            # 1 - (1 - canvas) * (1 - frame)
            self._canvas = 1.0 - (1.0 - self._canvas) * (1.0 - frame)
        elif self.blend_mode == "multiply":
            self._canvas = self._canvas * frame
        else:
            # Running average (translucent double exposure)
            inv_n = np.float32(1.0 / self._count)
            self._canvas += (frame - self._canvas) * inv_n

    def get_live_preview(self) -> Optional[np.ndarray]:
        return self._canvas

    def finalize(self) -> np.ndarray:
        if self._canvas is None:
            raise RuntimeError("No frames added to DoubleExposureProcessor.")
        return np.clip(self._canvas, 0.0, 1.0)
