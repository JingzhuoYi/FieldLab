from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
import yaml

from .models import StackMode


@dataclass
class PathsConfig:
    incoming_dir: str = "./data/incoming"
    output_dir: str = "./data/output"
    work_dir: str = "./data/work"


@dataclass
class PipelineConfig:
    default_mode: str = "mean"
    align_frames: bool = True
    idle_timeout_sec: float = 15.0
    min_frames: int = 2
    raw_half_size: bool = False
    preview_max_edge: int = 1280
    cleanup_work_files: bool = True


@dataclass
class OutputConfig:
    save_tiff_16bit: bool = True
    save_jpeg: bool = True
    jpeg_quality: int = 93
    jpeg_auto_levels: bool = True
    jpeg_contrast: float = 1.08
    jpeg_saturation: float = 1.10
    jpeg_sharpen: float = 0.35


@dataclass
class CameraConfig:
    gphoto2_bin: str = "gphoto2"
    auto_release_usb_lock: bool = True
    watch_poll_interval: float = 0.4


@dataclass
class WebConfig:
    # Default: only this computer can open the web console.
    host: str = "127.0.0.1"
    port: int = 8765
    # Set to true (or pass `--lan`) to let a phone on the same Wi-Fi connect.
    # The server then listens on all interfaces and requires an access token.
    allow_lan: bool = False
    # Optional fixed token for LAN access; empty = random token generated at each start.
    access_token: str = ""

    @property
    def bind_host(self) -> str:
        if self.allow_lan and self.host in ("127.0.0.1", "localhost", "::1"):
            return "0.0.0.0"
        return self.host


@dataclass
class AppConfig:
    paths: PathsConfig = field(default_factory=PathsConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    web: WebConfig = field(default_factory=WebConfig)
    base_dir: Path = field(default_factory=lambda: Path.cwd())

    def resolve_path(self, raw_path: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            return p
        return (self.base_dir / p).resolve()

    @property
    def incoming_path(self) -> Path:
        return self.resolve_path(self.paths.incoming_dir)

    @property
    def output_path(self) -> Path:
        return self.resolve_path(self.paths.output_dir)

    @property
    def work_path(self) -> Path:
        return self.resolve_path(self.paths.work_dir)

    def ensure_dirs(self) -> None:
        self.incoming_path.mkdir(parents=True, exist_ok=True)
        self.output_path.mkdir(parents=True, exist_ok=True)
        self.work_path.mkdir(parents=True, exist_ok=True)

    @property
    def default_stack_mode(self) -> StackMode:
        return StackMode(self.pipeline.default_mode.lower())


def load_config(config_path: Optional[str] = None) -> AppConfig:
    if config_path is None:
        default_candidate = Path.cwd() / "config.yaml"
        path = default_candidate if default_candidate.exists() else None
    else:
        path = Path(config_path).resolve()

    cfg = AppConfig()
    if path is None or not path.exists():
        cfg.ensure_dirs()
        return cfg

    cfg.base_dir = path.parent
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    if "paths" in data:
        cfg.paths = PathsConfig(**{k: v for k, v in data["paths"].items() if hasattr(PathsConfig, k)})
    if "pipeline" in data:
        cfg.pipeline = PipelineConfig(**{k: v for k, v in data["pipeline"].items() if hasattr(PipelineConfig, k)})
    if "output" in data:
        cfg.output = OutputConfig(**{k: v for k, v in data["output"].items() if hasattr(OutputConfig, k)})
    if "camera" in data:
        cfg.camera = CameraConfig(**{k: v for k, v in data["camera"].items() if hasattr(CameraConfig, k)})
    if "web" in data:
        cfg.web = WebConfig(**{k: v for k, v in data["web"].items() if hasattr(WebConfig, k)})

    cfg.ensure_dirs()
    return cfg
