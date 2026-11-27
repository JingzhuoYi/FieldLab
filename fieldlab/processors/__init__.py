from __future__ import annotations

from pathlib import Path

from ..core.models import StackMode
from .base import StreamingProcessor
from .double_exposure import DoubleExposureProcessor
from .hdr_fusion import HDRFusionProcessor
from .max_stack import MaxStackProcessor
from .mean_stack import MeanStackProcessor
from .median_stack import MedianStackProcessor
from .panorama import PANORAMA_PROJECTIONS, PanoramaProcessor


def create_processor(
    mode: StackMode,
    work_dir: Path,
    double_blend_mode: str = "screen",
    panorama_projection: str = "auto",
) -> StreamingProcessor:
    if mode == StackMode.MEAN:
        return MeanStackProcessor(work_dir)
    if mode == StackMode.MAX:
        return MaxStackProcessor(work_dir)
    if mode == StackMode.MEDIAN:
        return MedianStackProcessor(work_dir)
    if mode == StackMode.HDR:
        return HDRFusionProcessor(work_dir)
    if mode == StackMode.DOUBLE:
        return DoubleExposureProcessor(work_dir, blend_mode=double_blend_mode)
    if mode == StackMode.PANORAMA:
        return PanoramaProcessor(work_dir, projection=panorama_projection)
    raise ValueError(f"Unsupported stack mode: {mode}")


__all__ = [
    "StreamingProcessor",
    "MeanStackProcessor",
    "MaxStackProcessor",
    "MedianStackProcessor",
    "HDRFusionProcessor",
    "DoubleExposureProcessor",
    "PanoramaProcessor",
    "PANORAMA_PROJECTIONS",
    "create_processor",
]
