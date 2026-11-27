from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class StackMode(str, Enum):
    MEAN = "mean"        # 平均值堆栈：模拟 ND 慢门（拉丝水流/流云）、降噪
    MAX = "max"          # 最大值/变亮堆栈：星轨、车轨、烟花
    MEDIAN = "median"    # 中位数堆栈：景区去路人/移动物体
    HDR = "hdr"          # HDR 曝光融合：日出日落大光比风光
    DOUBLE = "double"    # 二次曝光 / 多重曝光：两张或多张创意画面融合
    PANORAMA = "panorama"  # 全景接片：多张大视野自动拼接与无缝融合


MODE_LABELS: Dict[StackMode, str] = {
    StackMode.MEAN: "均值慢门 / 降噪 (Mean)",
    StackMode.MAX: "星轨 / 车轨变亮 (Max)",
    StackMode.MEDIAN: "中位数去路人 (Median)",
    StackMode.HDR: "大光比 HDR 融合 (HDR)",
    StackMode.DOUBLE: "二次 / 多重曝光 (Double)",
    StackMode.PANORAMA: "全景接片合成 (Panorama)",
}


class SessionStatus(str, Enum):
    IDLE = "idle"
    RECEIVING = "receiving"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class FrameRecord:
    index: int
    filename: str
    path: str
    received_at: float
    process_time_sec: float = 0.0
    align_dx: float = 0.0
    align_dy: float = 0.0
    align_angle_deg: float = 0.0


@dataclass
class SessionResult:
    session_id: str
    mode: StackMode
    frame_count: int
    started_at: float
    finished_at: float
    tiff_path: Optional[str] = None
    jpeg_path: Optional[str] = None
    preview_path: Optional[str] = None
    width: int = 0
    height: int = 0
    total_process_sec: float = 0.0
    align_enabled: bool = True
    error: Optional[str] = None
    frames: List[FrameRecord] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "mode": self.mode.value,
            "mode_label": MODE_LABELS.get(self.mode, self.mode.value),
            "frame_count": self.frame_count,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "tiff_path": self.tiff_path,
            "jpeg_path": self.jpeg_path,
            "preview_path": self.preview_path,
            "width": self.width,
            "height": self.height,
            "total_process_sec": round(self.total_process_sec, 2),
            "align_enabled": self.align_enabled,
            "error": self.error,
        }
