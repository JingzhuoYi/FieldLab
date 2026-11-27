from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

from .camera_control import (
    CameraController,
    pick_closest_ev_comp,
    pick_closest_fnumber,
    pick_closest_iso,
    pick_closest_shutter,
)
from ..core.config import AppConfig
from ..core.io_image import load_image_float32, save_preview_jpeg
from ..core.models import StackMode
from ..core.pipeline import StreamingPipeline

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AutoScenePreset:
    id: str
    title: str
    subtitle: str
    mode: str
    frames: int
    ev_step: float
    interval_sec: float
    align_default: bool
    raw_tip: str
    night_scene: bool = False


AUTO_SCENES: List[AutoScenePreset] = [
    AutoScenePreset(
        id="sunset_hdr_3",
        title="🌅 日出日落 HDR（3 张）",
        subtitle="±2.0 EV 自动包围曝光，保火烧云高光 + 提亮地面暗部",
        mode="hdr",
        frames=3,
        ev_step=2.0,
        interval_sec=0.5,
        align_default=True,
        raw_tip="推荐：压缩 RAW",
    ),
    AutoScenePreset(
        id="extreme_hdr_5",
        title="☀️ 极端逆光 HDR（5 张）",
        subtitle="±1.5 EV 五张覆盖 6 档光比，适合正对太阳 / 室内拍亮窗外",
        mode="hdr",
        frames=5,
        ev_step=1.5,
        interval_sec=0.5,
        align_default=True,
        raw_tip="推荐：压缩 RAW",
    ),
    AutoScenePreset(
        id="silky_water_10",
        title="🌊 丝滑慢门水流 / 流云（10 张）",
        subtitle="均值堆栈模拟 ND 滤镜拉丝效果，兼顾强力降噪",
        mode="mean",
        frames=10,
        ev_step=0.0,
        interval_sec=1.5,
        align_default=True,
        raw_tip="推荐：压缩 RAW",
    ),
    AutoScenePreset(
        id="lowlight_denoise_6",
        title="🌃 暗光纯净降噪（6 张）",
        subtitle="高感夜景/室内均值堆栈，噪点降低约 2.4 倍",
        mode="mean",
        frames=6,
        ev_step=0.0,
        interval_sec=1.2,
        align_default=True,
        raw_tip="推荐：压缩 RAW",
        night_scene=True,
    ),
    AutoScenePreset(
        id="crowd_clear_7",
        title="🧹 景区去路人（7 张）",
        subtitle="每隔 3 秒自动拍一张，中位数自动抹除走动游客",
        mode="median",
        frames=7,
        ev_step=0.0,
        interval_sec=3.0,
        align_default=True,
        raw_tip="推荐：压缩 RAW",
    ),
    AutoScenePreset(
        id="star_trails_20",
        title="✨ 星空星轨 / 车轨（20 张）",
        subtitle="最大值变亮叠加，逐张生长光轨且夜空不泛白",
        mode="max",
        frames=20,
        ev_step=0.0,
        interval_sec=1.5,
        align_default=False,
        raw_tip="建议：未压缩 RAW（防星点压缩伪影）",
        night_scene=True,
    ),
    AutoScenePreset(
        id="double_exp_2",
        title="🎨 创意二次曝光（2 张）",
        subtitle="拍第 1 张后留 5 秒重新构图拍第 2 张，滤色艺术融合",
        mode="double",
        frames=2,
        ev_step=0.0,
        interval_sec=5.0,
        align_default=False,
        raw_tip="推荐：压缩 RAW",
    ),
    AutoScenePreset(
        id="panorama_5",
        title="🏞️ 超宽全景接片（5 张）",
        subtitle="先自动测光锁死曝光，每隔 3 秒自动拍一张，期间匀速横移相机约 1/3 画面",
        mode="panorama",
        frames=5,
        ev_step=0.0,
        interval_sec=3.0,
        align_default=False,
        raw_tip="推荐：压缩 RAW",
    ),
]

SCENE_MAP: Dict[str, AutoScenePreset] = {s.id: s for s in AUTO_SCENES}


def analyze_exposure(rgb_float: np.ndarray, night_scene: bool = False) -> dict:
    """
    Analyze exposure & dynamic range from a LiveView JPEG or decoded RAW frame.

    Returns histogram summary, over/under-exposure diagnosis, suggested EV delta
    (rounded to 1/3 stops), and recommended HDR bracket plan.
    """
    img = np.clip(rgb_float, 0.0, 1.0).astype(np.float32)
    lum = 0.2126 * img[..., 0] + 0.7152 * img[..., 1] + 0.0722 * img[..., 2]
    max_c = np.max(img, axis=2)

    sample_lum = lum[::2, ::2].ravel()
    sample_max = max_c[::2, ::2].ravel()

    mean_lum = float(np.mean(sample_lum))
    median_lum = float(np.median(sample_lum))
    p02 = float(np.percentile(sample_lum, 2))
    p99 = float(np.percentile(sample_lum, 99))

    clipped_hi_pct = float(np.mean(sample_max >= 0.97) * 100.0)
    clipped_lo_pct = float(np.mean(sample_lum <= 0.03) * 100.0)

    # Approximate dynamic range in linear stops (convert sRGB-like luminance via ^2.2)
    lin_hi = max(p99 ** 2.2, 1e-4)
    lin_lo = max(p02 ** 2.2, 1e-4)
    dr_stops = round(math.log2(lin_hi / lin_lo), 1)

    # Target exposure band (sRGB luminance)
    target_mid = 0.24 if night_scene else 0.44
    cur_lin = max(median_lum ** 2.2, 1e-3)
    target_lin = target_mid ** 2.2

    raw_ev_delta = math.log2(target_lin / cur_lin)
    # Protect highlights: if >3% blown out, pull down at least -0.7 EV even if median is dark
    if clipped_hi_pct > 4.0 and raw_ev_delta > -0.3:
        raw_ev_delta = min(raw_ev_delta, -1.0 if clipped_hi_pct > 10.0 else -0.67)
    elif clipped_hi_pct > 2.0 and raw_ev_delta > 0.3:
        raw_ev_delta = 0.0

    # Clamp and round to nearest 1/3 EV stop
    clamped_ev = max(-3.0, min(3.0, raw_ev_delta))
    suggested_ev = round(clamped_ev * 3.0) / 3.0

    # Verdict classification
    if clipped_hi_pct > 2.5 and clipped_lo_pct > 12.0:
        verdict = "high_contrast"
        verdict_label = "大光比场景（高光溢出 + 暗部偏黑，建议拍 HDR 包围）"
    elif clipped_hi_pct > 3.5 or (not night_scene and median_lum > 0.68):
        verdict = "overexposed"
        verdict_label = f"画面偏亮/高光过曝（建议压暗 {suggested_ev:+.1f} EV）"
    elif (not night_scene and median_lum < 0.24) or (night_scene and median_lum < 0.08):
        verdict = "underexposed"
        verdict_label = f"画面偏暗/欠曝（建议提亮 {suggested_ev:+.1f} EV）"
    else:
        verdict = "ok"
        suggested_ev = 0.0
        verdict_label = "曝光正常 ✅（可直接开拍）"

    # Recommend HDR bracket parameters automatically
    if clipped_hi_pct > 2.5 and clipped_lo_pct > 12.0:
        hdr_rec = {"frames": 5, "ev_step": 1.5, "text": "建议 5 张 ±1.5 EV（极端大光比）"}
    elif clipped_hi_pct > 1.2 or clipped_lo_pct > 8.0 or dr_stops >= 6.0:
        hdr_rec = {"frames": 3, "ev_step": 2.0, "text": "建议 3 张 ±2.0 EV（标准风光大光比）"}
    else:
        hdr_rec = {"frames": 3, "ev_step": 1.0, "text": "光比适中，单张或 3 张 ±1.0 EV 即可"}

    # 32-bin normalized histogram for UI visualization
    hist, _ = np.histogram(sample_lum, bins=32, range=(0.0, 1.0))
    hist_max = int(hist.max()) if hist.size else 1
    hist_norm = [round(int(v) / max(hist_max, 1), 3) for v in hist]

    return {
        "mean_lum": round(mean_lum, 3),
        "median_lum": round(median_lum, 3),
        "clipped_hi_pct": round(clipped_hi_pct, 2),
        "clipped_lo_pct": round(clipped_lo_pct, 2),
        "dynamic_range_stops": dr_stops,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "suggested_ev_delta": round(suggested_ev, 2),
        "hdr_recommendation": hdr_rec,
        "histogram": hist_norm,
    }


class AutoPilotEngine:
    """
    Active Auto-Control & Auto-Metering Engine ("自动版").

    Coexists cleanly with manual passive FieldLab mode:
    - Lets user read/modify A7M3 settings remotely (ISO, Shutter, Aperture, EV Comp)
    - Supports zero-shutter-wear LiveView metering (`gphoto2 --capture-preview`)
      AND RAW test-shot closed-loop metering
    - Executes one-click scene presets (automatic HDR exposure bracketing, interval
      slow-shutter stacking, crowd removal, star trails, double exposure) and feeds
      all captured frames straight into the shared `StreamingPipeline`.
    """

    def __init__(
        self,
        cfg: AppConfig,
        pipeline: StreamingPipeline,
        camera: CameraController,
    ):
        self.cfg = cfg
        self.pipeline = pipeline
        self.camera = camera

        self._lock = threading.RLock()
        self._running: bool = False
        self._cancel_event = threading.Event()
        self._task_label: str = ""
        self._progress_text: str = "待命中"
        self._step_current: int = 0
        self._step_total: int = 0
        self._last_error: Optional[str] = None
        self._last_meter: Optional[dict] = None
        self._liveview_version: int = 0
        self._liveview_path = self.cfg.output_path / "_liveview_meter.jpg"
        try:
            self._liveview_path.unlink(missing_ok=True)
        except OSError:
            pass

    def clear_liveview(self) -> None:
        with self._lock:
            self._last_meter = None
            self._liveview_version += 1
        try:
            self._liveview_path.unlink(missing_ok=True)
        except OSError:
            pass

    def list_scenes(self) -> List[dict]:
        return [asdict(s) for s in AUTO_SCENES]

    def status_dict(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "task_label": self._task_label,
                "progress_text": self._progress_text,
                "step_current": self._step_current,
                "step_total": self._step_total,
                "last_error": self._last_error,
                "last_meter": self._last_meter,
                "has_liveview": self._liveview_path.exists(),
                "liveview_version": self._liveview_version,
                "scenes": self.list_scenes(),
            }

    def cancel(self) -> bool:
        with self._lock:
            if not self._running:
                return False
            self._cancel_event.set()
            self._progress_text = "正在取消任务..."
            return True

    def _set_progress(self, text: str, cur: int = 0, total: int = 0) -> None:
        with self._lock:
            self._progress_text = text
            self._step_current = cur
            self._step_total = total

    def _apply_ev_shift(
        self,
        ev_delta: float,
        priority: str = "shutterspeed",
        settings_snapshot: Optional[dict] = None,
    ) -> Tuple[bool, str, dict]:
        """
        Shift camera exposure by `ev_delta` respecting the user's preferred priority:
        - `shutterspeed` (快门优先)
        - `iso`          (ISO 优先)
        - `fnumber`      (光圈优先)
        Falls back gracefully to other writable parameters (or EV comp in A/P mode)
        if the preferred parameter is read-only or already at its physical limit.
        """
        snap = settings_snapshot or self.camera.read_settings()
        if not snap.get("ok"):
            return False, snap.get("error") or "无法读取相机参数", {}

        params = snap.get("params", {})

        order_map = {
            "shutterspeed": ["shutterspeed", "iso", "fnumber", "exposurecompensation"],
            "iso": ["iso", "shutterspeed", "fnumber", "exposurecompensation"],
            "fnumber": ["fnumber", "shutterspeed", "iso", "exposurecompensation"],
        }
        candidates = order_map.get(priority, order_map["shutterspeed"])

        labels = {
            "shutterspeed": "快门",
            "iso": "ISO",
            "fnumber": "光圈",
            "exposurecompensation": "曝光补偿",
        }
        pickers = {
            "shutterspeed": pick_closest_shutter,
            "iso": pick_closest_iso,
            "fnumber": pick_closest_fnumber,
            "exposurecompensation": pick_closest_ev_comp,
        }

        for key in candidates:
            info = params.get(key, {})
            if not info or info.get("readonly") or not info.get("choices"):
                continue
            cur_val = info.get("current", "")
            target_val = pickers[key](cur_val, info.get("choices", []), ev_delta)
            if target_val and target_val != cur_val:
                ok, _ = self.camera.set_settings({key: target_val})
                if ok:
                    return True, f"{labels[key]}已调整: {cur_val} → {target_val}", {
                        "param": key,
                        "old": cur_val,
                        "new": target_val,
                    }

        return False, "未能调整曝光参数（可能已达上下限，或请将相机拨盘转到 M / A / S 档）", {}

    def _meter_once(self, method: str, night_scene: bool = False) -> Tuple[bool, Optional[dict], str]:
        """Run one metering capture (LiveView or RAW test-shot) and return exposure analysis."""
        tmp_path = self.cfg.work_path / "_meter_tmp.jpg"
        if method == "liveview":
            ok, path, msg = self.camera.capture_liveview(tmp_path)
            if not ok or path is None:
                return False, None, msg
            rgb = load_image_float32(path, half_size=False)
            save_preview_jpeg(rgb, self._liveview_path, max_edge=960)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            meter_dir = self.cfg.work_path / "_meter_shots"
            ok, path, msg = self.camera.capture_photo_and_download(meter_dir, prefix="meter")
            if not ok or path is None:
                return False, None, msg
            rgb = load_image_float32(path, half_size=True)
            save_preview_jpeg(rgb, self._liveview_path, max_edge=960)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

        analysis = analyze_exposure(rgb, night_scene=night_scene)
        analysis["method"] = method
        analysis["timestamp"] = time.time()
        with self._lock:
            self._last_meter = analysis
            self._liveview_version += 1
        return True, analysis, "OK"

    def run_auto_meter_sync(
        self,
        method: str = "liveview",
        auto_apply: bool = True,
        night_scene: bool = False,
        exposure_priority: str = "shutterspeed",
        max_rounds: int = 3,
    ) -> dict:
        """
        Closed-loop auto-metering:
        1. Grab LiveView frame (zero shutter wear) OR take 1 RAW test shot
        2. Analyze histogram & clipped highlights/shadows
        3. If over/under-exposed and `auto_apply=True`, adjust priority param (shutter/ISO/aperture) and re-verify!
        """
        history: List[dict] = []
        last_analysis: Optional[dict] = None
        for r in range(1, max_rounds + 1):
            if self._cancel_event.is_set():
                return {"ok": False, "error": "已取消", "rounds": history}

            self._set_progress(
                f"自动测光第 {r}/{max_rounds} 轮（{'实时取景器' if method == 'liveview' else 'RAW试拍'}）...",
                r,
                max_rounds,
            )
            ok, analysis, msg = self._meter_once(method=method, night_scene=night_scene)
            if not ok or analysis is None:
                with self._lock:
                    self._last_error = msg
                return {"ok": False, "error": msg, "rounds": history}

            last_analysis = analysis
            round_rec = {"round": r, "analysis": analysis, "adjustment": None}
            history.append(round_rec)

            ev_delta = float(analysis["suggested_ev_delta"])
            if not auto_apply or analysis["verdict"] == "ok" or abs(ev_delta) < 0.34:
                self._set_progress(f"测光完成：{analysis['verdict_label']}", r, max_rounds)
                return {"ok": True, "analysis": analysis, "rounds": history}

            if r < max_rounds:
                adj_ok, adj_msg, adj_detail = self._apply_ev_shift(ev_delta, priority=exposure_priority)
                round_rec["adjustment"] = adj_msg
                if not adj_ok:
                    self._set_progress(f"测光完成（未自动改参：{adj_msg}）", r, max_rounds)
                    return {"ok": True, "analysis": analysis, "warning": adj_msg, "rounds": history}
                self._set_progress(f"{adj_msg}，等待画面稳定并复核...", r, max_rounds)
                time.sleep(0.5)

        return {"ok": True, "analysis": last_analysis, "rounds": history}

    def start_auto_meter_async(
        self,
        method: str = "liveview",
        auto_apply: bool = True,
        night_scene: bool = False,
        exposure_priority: str = "shutterspeed",
    ) -> Tuple[bool, str]:
        with self._lock:
            if self._running:
                return False, "已有自动任务正在运行中"
            self._running = True
            self._cancel_event.clear()
            self._task_label = "实时取景自动测光" if method == "liveview" else "试拍闭环自动测光"
            self._last_error = None

        def _worker() -> None:
            try:
                res = self.run_auto_meter_sync(
                    method=method,
                    auto_apply=auto_apply,
                    night_scene=night_scene,
                    exposure_priority=exposure_priority,
                )
                if not res.get("ok"):
                    with self._lock:
                        self._last_error = res.get("error")
            finally:
                with self._lock:
                    self._running = False

        threading.Thread(target=_worker, name="AutoMeterWorker", daemon=True).start()
        return True, "已启动自动测光"

    def start_scene_async(
        self,
        scene_id: str,
        auto_meter: bool = True,
        meter_method: str = "liveview",
        exposure_priority: str = "shutterspeed",
        custom_frames: Optional[int] = None,
        custom_ev_step: Optional[float] = None,
        custom_interval: Optional[float] = None,
    ) -> Tuple[bool, str]:
        preset = SCENE_MAP.get(scene_id)
        if preset is None:
            return False, f"未知场景预设: {scene_id}"

        with self._lock:
            if self._running:
                return False, "已有自动拍摄任务正在运行中，请稍候或先取消"
            self._running = True
            self._cancel_event.clear()
            self._task_label = preset.title
            self._last_error = None
            self._progress_text = f"准备启动：{preset.title}..."

        frames = max(2, int(custom_frames or preset.frames))
        ev_step = float(custom_ev_step if custom_ev_step is not None else preset.ev_step)
        interval = max(0.3, float(custom_interval if custom_interval is not None else preset.interval_sec))

        threading.Thread(
            target=self._scene_worker,
            args=(preset, frames, ev_step, interval, auto_meter, meter_method, exposure_priority),
            name="AutoSceneWorker",
            daemon=True,
        ).start()
        return True, f"已启动 {preset.title}"

    def _scene_worker(
        self,
        preset: AutoScenePreset,
        frames: int,
        ev_step: float,
        interval: float,
        auto_meter: bool,
        meter_method: str,
        exposure_priority: str = "shutterspeed",
    ) -> None:
        orig_timeout = self.pipeline.get_status()["idle_timeout_sec"]
        restore_param: Optional[Tuple[str, str]] = None
        captured = 0

        try:
            # 1. Optional closed-loop auto-metering before burst
            if auto_meter:
                meter_res = self.run_auto_meter_sync(
                    method=meter_method,
                    auto_apply=True,
                    night_scene=preset.night_scene,
                    exposure_priority=exposure_priority,
                    max_rounds=3,
                )
                if self._cancel_event.is_set():
                    self._set_progress("已取消")
                    return
                if not meter_res.get("ok"):
                    with self._lock:
                        self._last_error = f"自动测光失败（{meter_res.get('error')}），停止拍摄"
                    self._set_progress("测光失败，已中止")
                    return

            # 2. Configure shared StreamingPipeline (disable idle timeout during controlled run)
            target_mode = StackMode(preset.mode)
            self.pipeline.set_mode(target_mode)
            self.pipeline.set_align_enabled(preset.align_default)
            self.pipeline.set_idle_timeout(0.0)

            # 3. Execute shooting sequence
            if target_mode == StackMode.HDR:
                snap = self.camera.read_settings()
                if not snap.get("ok"):
                    raise RuntimeError(snap.get("error") or "无法连接相机读取曝光参数")

                params = snap.get("params", {})
                shutter_info = params.get("shutterspeed", {})
                ev_info = params.get("exposurecompensation", {})

                # Symmetric bracket offsets: e.g. 3 frames ±2EV -> [-2, 0, +2]; 5 frames ±1.5EV -> [-3, -1.5, 0, +1.5, +3]
                half = (frames - 1) / 2.0
                offsets = [round((i - half) * ev_step, 2) for i in range(frames)]

                # Determine whether we bracket via shutter speed (M mode) or EV comp (A/P mode)
                use_shutter = bool(
                    shutter_info
                    and not shutter_info.get("readonly")
                    and shutter_info.get("choices")
                    and pick_closest_shutter(shutter_info.get("current", ""), shutter_info.get("choices", []), 1.0)
                )
                if use_shutter:
                    base_val = shutter_info["current"]
                    choices = shutter_info["choices"]
                    restore_param = ("shutterspeed", base_val)
                elif ev_info and not ev_info.get("readonly") and ev_info.get("choices"):
                    base_val = ev_info["current"]
                    choices = ev_info["choices"]
                    restore_param = ("exposurecompensation", base_val)
                else:
                    raise RuntimeError("相机当前档位不支持远程调节快门或曝光补偿（请将拨盘转到 M 或 A 档）")

                for idx, ev_off in enumerate(offsets, start=1):
                    if self._cancel_event.is_set():
                        break
                    if use_shutter:
                        target_val = pick_closest_shutter(base_val, choices, ev_off) or base_val
                        param_key = "shutterspeed"
                    else:
                        target_val = pick_closest_ev_comp(base_val, choices, ev_off) or base_val
                        param_key = "exposurecompensation"

                    self._set_progress(
                        f"HDR 第 {idx}/{frames} 张（{ev_off:+.1f} EV → {target_val}）拍摄中...",
                        idx,
                        frames,
                    )
                    ok_set, msg_set = self.camera.set_settings({param_key: target_val})
                    if not ok_set:
                        raise RuntimeError(msg_set)
                    time.sleep(0.25)

                    ok_cap, saved_path, msg_cap = self.camera.capture_photo_and_download(
                        self.cfg.incoming_path, prefix=f"auto_{preset.mode}"
                    )
                    if not ok_cap or saved_path is None:
                        raise RuntimeError(msg_cap)
                    captured += 1
                    self.pipeline.enqueue_file(saved_path)
                    if idx < frames and interval > 0:
                        self._cancel_event.wait(interval)
            else:
                # Mean / Max / Median / Double Exposure controlled sequence
                for idx in range(1, frames + 1):
                    if self._cancel_event.is_set():
                        break
                    self._set_progress(f"{preset.title}：正在拍摄第 {idx}/{frames} 张...", idx, frames)
                    ok_cap, saved_path, msg_cap = self.camera.capture_photo_and_download(
                        self.cfg.incoming_path, prefix=f"auto_{preset.mode}"
                    )
                    if not ok_cap or saved_path is None:
                        raise RuntimeError(msg_cap)
                    captured += 1
                    self.pipeline.enqueue_file(saved_path)
                    if idx < frames:
                        self._set_progress(
                            f"第 {idx}/{frames} 张已入队预处理，等待 {interval:.1f}s 拍下一张...",
                            idx,
                            frames,
                        )
                        self._cancel_event.wait(interval)

            if captured > 0:
                self._set_progress(f"全部 {captured} 张已拍摄完毕，正在最终合成 16-bit TIFF + JPEG...", frames, frames)
                self.pipeline.request_finalize()
                self.pipeline.wait_until_idle(timeout_sec=120.0)
                self._set_progress(f"✅ {preset.title} 合成完成！（共 {captured} 张）", frames, frames)
            else:
                self._set_progress("未拍摄照片，任务已结束")

        except Exception as exc:
            logger.exception("AutoPilot scene failed: %s", exc)
            with self._lock:
                self._last_error = str(exc)
            self._set_progress(f"任务中断：{exc}")
        finally:
            if restore_param is not None:
                key, orig_val = restore_param
                self.camera.set_settings({key: orig_val})
            self.pipeline.set_idle_timeout(orig_timeout)
            with self._lock:
                self._running = False
