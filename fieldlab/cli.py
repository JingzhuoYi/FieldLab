from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path
from typing import List

from .camera.autopilot import AutoPilotEngine
from .camera.camera_control import CameraController
from .core.config import load_config
from .core.io_image import is_supported_image
from .core.models import StackMode
from .core.pipeline import StreamingPipeline
from .camera.simulator import CameraSimulator
from .sources import FolderWatcherSource, FrameSource, GPhoto2Source
from .web import FieldLabWebServer


def _setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def _keep_windows_awake() -> None:
    """While serving phones on Windows, stop the PC from sleeping (macOS launcher uses caffeinate)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        es_continuous, es_system_required = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)
    except Exception:  # never block startup over this
        pass


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.mode:
        cfg.pipeline.default_mode = args.mode
    if args.port:
        cfg.web.port = args.port
    if getattr(args, "lan", False):
        cfg.web.allow_lan = True
    if args.timeout is not None:
        cfg.pipeline.idle_timeout_sec = args.timeout
    if args.no_align:
        cfg.pipeline.align_frames = False
    if cfg.web.allow_lan:
        _keep_windows_awake()

    pipeline = StreamingPipeline(cfg)
    simulator = CameraSimulator(cfg.incoming_path)
    sources: List[FrameSource] = []
    gphoto_src: GPhoto2Source | None = None

    if args.source in ("watch", "both"):
        sources.append(
            FolderWatcherSource(
                watch_dir=cfg.incoming_path,
                on_frame=pipeline.enqueue_file,
                poll_interval=cfg.camera.watch_poll_interval,
            )
        )
    if args.source in ("gphoto2", "both"):
        gphoto_src = GPhoto2Source(
            download_dir=cfg.incoming_path,
            on_frame=pipeline.enqueue_file,
            gphoto2_bin=cfg.camera.gphoto2_bin,
            auto_release_usb_lock=cfg.camera.auto_release_usb_lock,
        )
        sources.append(gphoto_src)

    camera_ctrl = CameraController(
        gphoto_source=gphoto_src,
        gphoto2_bin=cfg.camera.gphoto2_bin,
        auto_release_usb_lock=cfg.camera.auto_release_usb_lock,
    )
    autopilot = AutoPilotEngine(cfg, pipeline, camera_ctrl)

    if gphoto_src is not None:
        def _on_camera_reconnect() -> None:
            pipeline.clear_live_preview(only_when_idle=True)
            autopilot.clear_liveview()

        gphoto_src.on_reconnect = _on_camera_reconnect

    pipeline.start()
    for s in sources:
        s.start()

    web = FieldLabWebServer(
        cfg,
        pipeline,
        sources,
        simulator,
        camera_controller=camera_ctrl,
        autopilot=autopilot,
    )
    web.start()

    print("=" * 64)
    print(f"  FieldLab 运行中! (模式: {cfg.pipeline.default_mode}, 输入源: {args.source})")
    print(f"  Web 控制台 : http://localhost:{cfg.web.port}")
    if web.allow_lan:
        print(f"  手机访问   : {web.lan_url()}")
        print(f"  扫码页     : http://127.0.0.1:{cfg.web.port}/pair")
        print("               （同一 Wi-Fi 下打开，网址自带访问口令，请勿分享给他人）")
    else:
        print("  手机访问   : 未开启（仅本机可用；需要时用 `python run.py --lan` 启动）")
    print(f"  入队目录   : {cfg.incoming_path}")
    print(f"  成片目录   : {cfg.output_path}")
    print("  按 Ctrl+C 安全退出。")
    print("=" * 64)

    stop_requested = False

    def _handle_sig(_sig, _frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        while not stop_requested:
            time.sleep(0.3)
    finally:
        print("\n正在优雅停止 FieldLab...")
        web.stop()
        for s in sources:
            s.stop()
        pipeline.stop(finalize_active=True)

    return 0


def cmd_process(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.no_align:
        cfg.pipeline.align_frames = False
    if args.half_size:
        cfg.pipeline.raw_half_size = True

    files: List[Path] = []
    for raw_item in args.inputs:
        p = Path(raw_item).expanduser().resolve()
        if p.is_dir():
            files.extend(sorted(c for c in p.iterdir() if c.is_file() and is_supported_image(c)))
        elif p.is_file() and is_supported_image(p):
            files.append(p)

    if not files:
        print("错误：未找到支持的图像文件（支持 .ARW/.DNG/.TIFF/.JPG/.PNG）。", file=sys.stderr)
        return 1

    mode = StackMode(args.mode.lower())
    pipeline = StreamingPipeline(cfg)
    result = pipeline.process_batch_sync(files, mode=mode)

    print(f"✅ 合成完成 ({result.mode.value}, {result.frame_count} 张, 耗时 {result.total_process_sec:.2f}s)")
    if result.tiff_path:
        print(f"   16-bit TIFF : {result.tiff_path}")
    if result.jpeg_path:
        print(f"   直出 JPEG   : {result.jpeg_path}")
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cfg.pipeline.idle_timeout_sec = 2.5
    mode = StackMode(args.mode.lower())
    cfg.pipeline.default_mode = mode.value

    pipeline = StreamingPipeline(cfg)
    watcher = FolderWatcherSource(cfg.incoming_path, on_frame=pipeline.enqueue_file, poll_interval=0.2)
    sim = CameraSimulator(cfg.incoming_path)

    pipeline.start()
    watcher.start()
    try:
        print(f"🧪 启动 {mode.value} 模拟拍摄 ({args.frames or '默认'} 张, 间隔 {args.interval}s)...")
        done_flag = [False]
        sim.run_async(
            mode=mode,
            num_frames=args.frames,
            interval_sec=args.interval,
            on_complete=lambda: done_flag.__setitem__(0, True),
        )
        while not done_flag[0]:
            time.sleep(0.2)
        pipeline.request_finalize()
        pipeline.wait_until_idle(timeout_sec=60.0)

        gallery = pipeline.get_status()["gallery"]
        if gallery:
            latest = gallery[0]
            print(f"✅ 模拟流式合成完成: {latest['session_id']} ({latest['frame_count']} 张)")
            print(f"   16-bit TIFF : {latest['tiff_path']}")
            print(f"   直出 JPEG   : {latest['jpeg_path']}")
    finally:
        watcher.stop()
        pipeline.stop(finalize_active=False)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fieldlab",
        description="FieldLab — 索尼微单随身计算摄影暗房（边拍边算堆栈 / HDR / 全景）",
    )
    parser.add_argument("--config", default=None, help="YAML 配置文件路径 (默认 ./config.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    lan_help = "允许同一 Wi-Fi 下的手机访问（启动时生成随机访问口令，网址中自带）"
    parser.add_argument("--lan", action="store_true", help=lan_help)

    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="启动后台流式监听引擎 + Web 控制台")
    p_run.add_argument(
        "--source",
        choices=["watch", "gphoto2", "both"],
        default="watch",
        help="输入源: watch(文件夹监听/模拟), gphoto2(A7M3 USB直连), both(两者同时)",
    )
    p_run.add_argument("--mode", choices=["mean", "max", "median", "hdr", "double", "panorama"], default=None)
    p_run.add_argument("--port", type=int, default=None, help="Web 控制台端口 (默认 8765)")
    p_run.add_argument("--timeout", type=float, default=None, help="空闲自动成片秒数 (0 为仅手动)")
    p_run.add_argument("--no-align", action="store_true", help="关闭自动微抖对齐")
    p_run.add_argument("--lan", action="store_true", default=argparse.SUPPRESS, help=lan_help)
    p_run.set_defaults(func=cmd_run)

    p_proc = sub.add_parser("process", help="离线批量合成已有 RAW/JPG 照片")
    p_proc.add_argument("--mode", choices=["mean", "max", "median", "hdr", "double", "panorama"], required=True)
    p_proc.add_argument("--no-align", action="store_true", help="关闭自动对齐")
    p_proc.add_argument("--half-size", action="store_true", help="RAW 半尺寸快速解码")
    p_proc.add_argument("inputs", nargs="+", help="图片文件或目录路径")
    p_proc.set_defaults(func=cmd_process)

    p_sim = sub.add_parser("simulate", help="无相机命令行端到端模拟测试")
    p_sim.add_argument("--mode", choices=["mean", "max", "median", "hdr", "double", "panorama"], default="mean")
    p_sim.add_argument("--frames", type=int, default=None, help="模拟拍摄张数")
    p_sim.add_argument("--interval", type=float, default=0.5, help="模拟传输间隔(秒)")
    p_sim.set_defaults(func=cmd_simulate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return int(args.func(args))
