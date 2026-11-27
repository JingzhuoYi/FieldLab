from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

import numpy as np


class StreamingProcessor(ABC):
    """Base interface for streaming on-the-fly landscape photo synthesis."""

    def __init__(self, work_dir: Path):
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._count: int = 0
        self._shape: Optional[tuple] = None
        # Human-readable, non-fatal notices (e.g. a panorama frame that could not be matched)
        self.warnings: list = []

    @property
    def frame_count(self) -> int:
        return self._count

    @property
    def shape(self) -> Optional[tuple]:
        return self._shape

    @abstractmethod
    def add_frame(self, rgb_float: np.ndarray) -> None:
        """Ingest one aligned RGB float32 frame in [0, 1]."""

    @abstractmethod
    def get_live_preview(self) -> Optional[np.ndarray]:
        """Return a current RGB float32 preview image (may be downscaled for speed)."""

    @abstractmethod
    def finalize(self) -> np.ndarray:
        """Compute and return the final full-resolution RGB float32 image in [0, 1]."""

    def cleanup(self) -> None:
        """Remove any temporary per-session files."""
        return None
