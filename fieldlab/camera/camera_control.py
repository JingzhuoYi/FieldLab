from __future__ import annotations

import logging
import math
import platform
import re
import shutil
import subprocess
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..core.io_image import is_supported_image, wait_until_file_stable
from ..sources.gphoto_source import GPhoto2Source

logger = logging.getLogger(__name__)

SAVING_RE = re.compile(r"Saving file as (.+)$")

# Logical parameter name -> candidate gphoto2 config paths on Sony A7M3 / ILCE bodies
PARAM_CANDIDATES: Dict[str, List[str]] = {
    "iso": ["/main/imgsettings/iso", "/main/capturesettings/iso"],
    "shutterspeed": ["/main/capturesettings/shutterspeed"],
    "fnumber": [
        "/main/capturesettings/f-number",
        "/main/capturesettings/fnumber",
        "/main/capturesettings/aperture",
    ],
    "exposurecompensation": ["/main/capturesettings/exposurecompensation"],
    "whitebalance": ["/main/imgsettings/whitebalance"],
    "expprogram": [
        "/main/capturesettings/expprogram",
        "/main/capturesettings/exposuremetermode",
    ],
}


def parse_shutter_seconds(val: str) -> Optional[float]:
    """Parse Sony/gphoto2 shutter speed strings like '1/250', '1/125', '0.5', '2', '15\"'."""
    s = val.strip().lower().replace('"', "").replace("s", "").strip()
    if not s or "bulb" in s or "auto" in s:
        return None
    try:
        if "/" in s:
            num, den = s.split("/", 1)
            d = float(den)
            return float(num) / d if d > 0 else None
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def parse_ev_float(val: str) -> Optional[float]:
    """Parse gphoto2 exposure compensation strings like '-2.0', '+1.7', '0', '-2000'."""
    s = val.strip().replace("EV", "").replace("ev", "").strip()
    if not s:
        return None
    try:
        v = float(s)
        # Some Sony PTP tables represent EV in millistops (e.g. -2000 = -2.0 EV)
        if abs(v) > 20.0:
            v = v / 1000.0
        return v
    except ValueError:
        return None


def parse_iso_value(val: str) -> Optional[float]:
    """Parse ISO strings like '100', 'ISO 800', '12800' (returns None for 'Auto')."""
    s = val.strip().lower().replace("iso", "").strip()
    if not s or "auto" in s:
        return None
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def parse_fnumber_value(val: str) -> Optional[float]:
    """Parse aperture strings like '2.8', 'f/2.8', 'F4', '11'."""
    s = val.strip().lower().replace("f/", "").replace("f", "").strip()
    if not s or "auto" in s:
        return None
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def pick_closest_iso(current: str, choices: List[str], ev_delta: float) -> Optional[str]:
    """Pick ISO closest to `current_iso * 2^(ev_delta)` (+1 EV = double ISO)."""
    cur = parse_iso_value(current)
    if cur is None or not choices:
        return None
    target = cur * (2.0 ** float(ev_delta))
    best_choice: Optional[str] = None
    best_log_err = 1e9
    for ch in choices:
        v = parse_iso_value(ch)
        if v is None:
            continue
        err = abs(math.log2(v / target))
        if err < best_log_err:
            best_log_err = err
            best_choice = ch
    return best_choice


def pick_closest_fnumber(current: str, choices: List[str], ev_delta: float) -> Optional[str]:
    """
    Pick f-number closest to `current_f * 2^(-ev_delta / 2)`.
    Note: +1.0 EV => wider aperture (smaller f-number, e.g. f/4 -> f/2.8);
          -1.0 EV => narrower aperture (larger f-number, e.g. f/4 -> f/5.6).
    """
    cur = parse_fnumber_value(current)
    if cur is None or not choices:
        return None
    target = cur * (2.0 ** (-float(ev_delta) / 2.0))
    best_choice: Optional[str] = None
    best_log_err = 1e9
    for ch in choices:
        v = parse_fnumber_value(ch)
        if v is None:
            continue
        err = abs(math.log2(v / target))
        if err < best_log_err:
            best_log_err = err
            best_choice = ch
    return best_choice


def pick_closest_shutter(current: str, choices: List[str], ev_delta: float) -> Optional[str]:
    """
    Pick the shutter speed in `choices` closest to `current_sec * 2^(ev_delta)`.
    Note: +1.0 EV => 2x longer shutter time (brighter); -1.0 EV => 0.5x shorter (darker).
    """
    cur_sec = parse_shutter_seconds(current)
    if cur_sec is None or not choices:
        return None
    target_sec = cur_sec * (2.0 ** float(ev_delta))
    best_choice: Optional[str] = None
    best_log_err = 1e9
    for ch in choices:
        sec = parse_shutter_seconds(ch)
        if sec is None or sec <= 0:
            continue
        err = abs(math.log2(sec / target_sec))
        if err < best_log_err:
            best_log_err = err
            best_choice = ch
    return best_choice


def pick_closest_ev_comp(current: str, choices: List[str], ev_delta: float) -> Optional[str]:
    """Pick the exposure compensation option closest to `current_ev + ev_delta`."""
    cur_ev = parse_ev_float(current)
    if cur_ev is None or not choices:
        return None
    target_ev = cur_ev + float(ev_delta)
    best_choice: Optional[str] = None
    best_err = 1e9
    for ch in choices:
        ev = parse_ev_float(ch)
        if ev is None:
            continue
        err = abs(ev - target_ev)
        if err < best_err:
            best_err = err
            best_choice = ch
    return best_choice


def parse_gphoto_config_output(text: str) -> dict:
    """Parse `gphoto2 --get-config <path>` output into label, current, readonly, choices."""
    result: dict = {
        "label": "",
        "type": "",
        "readonly": False,
        "current": "",
        "choices": [],
    }
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Label:"):
            result["label"] = line.split(":", 1)[1].strip()
        elif line.startswith("Type:"):
            result["type"] = line.split(":", 1)[1].strip()
        elif line.startswith("Readonly:"):
            result["readonly"] = line.split(":", 1)[1].strip() == "1"
        elif line.startswith("Current:"):
            result["current"] = line.split(":", 1)[1].strip()
        elif line.startswith("Choice:"):
            # Format: "Choice: 0 1/250" or "Choice: 12 Auto"
            parts = line.split(None, 2)
            if len(parts) >= 3:
                result["choices"].append(parts[2].strip())
    return result


class CameraController:
    """
    Active remote camera controller for Sony A7M3 over USB-C (`gphoto2`).

    Coordinates cleanly with `GPhoto2Source` via `acquire_usb_control()` so manual
    passive shutter listening and remote parameter control / AutoPilot never fight
    over USB interface 0.
    """

    def __init__(
        self,
        gphoto_source: Optional[GPhoto2Source] = None,
        gphoto2_bin: str = "gphoto2",
        auto_release_usb_lock: bool = True,
    ):
        self.gphoto_source = gphoto_source
        self.gphoto2_bin = gphoto2_bin
        self.auto_release_usb_lock = auto_release_usb_lock
        self._op_lock = threading.RLock()
        self._resolved_paths: Dict[str, str] = {}

    def _release_os_usb_lock(self) -> None:
        if not self.auto_release_usb_lock:
            return
        sys_name = platform.system()
        if sys_name == "Windows":
            return
        targets = (
            ["ptpcamerad", "PTPCamera", "mscamerad-xpc", "icdd"]
            if sys_name == "Darwin"
            else ["gvfs-gphoto2-volume-monitor", "gvfsd-gphoto2"]
        )
        try:
            subprocess.run(
                ["killall", "-9", *targets],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except FileNotFoundError:
            pass

    def _usb_guard(self):
        return self.gphoto_source.acquire_usb_control() if self.gphoto_source else nullcontext()

    def _run_gphoto(self, args: List[str], timeout: float = 25.0) -> Tuple[int, str]:
        if shutil.which(self.gphoto2_bin) is None:
            return 127, f"未找到 {self.gphoto2_bin}"
        self._release_os_usb_lock()
        try:
            res = subprocess.run(
                [self.gphoto2_bin, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            combined = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
            return res.returncode, combined.strip()
        except subprocess.TimeoutExpired:
            return 124, "gphoto2 操作超时，请检查相机是否休眠或 USB 连接状态"
        except Exception as exc:
            return 1, str(exc)

    def _discover_paths_unlocked(self) -> Dict[str, str]:
        if self._resolved_paths:
            return self._resolved_paths
        rc, out = self._run_gphoto(["--list-config"], timeout=12.0)
        if rc != 0:
            return {}
        available = {ln.strip() for ln in out.splitlines() if ln.strip().startswith("/")}
        resolved: Dict[str, str] = {}
        for logical, candidates in PARAM_CANDIDATES.items():
            for cand in candidates:
                if cand in available:
                    resolved[logical] = cand
                    break
        self._resolved_paths = resolved
        return resolved

    def read_settings(self) -> dict:
        """Read current A7M3 exposure parameters and selectable choices."""
        with self._op_lock:
            with self._usb_guard():
                self._resolved_paths.clear()
                paths = self._discover_paths_unlocked()
                if not paths:
                    return {
                        "ok": False,
                        "connected": False,
                        "error": "未检测到相机或无法读取参数（请确认 A7M3 已开机并处于 USB 电脑遥控模式）",
                        "params": {},
                    }

                params: Dict[str, dict] = {}
                for logical, cfg_path in paths.items():
                    rc, out = self._run_gphoto(["--get-config", cfg_path], timeout=10.0)
                    if rc == 0:
                        parsed = parse_gphoto_config_output(out)
                        parsed["path"] = cfg_path
                        params[logical] = parsed

                return {
                    "ok": True,
                    "connected": True,
                    "error": None,
                    "params": params,
                }

    def set_settings(self, updates: Dict[str, str]) -> Tuple[bool, str]:
        """Set one or more camera parameters in a single gphoto2 call for speed."""
        if not updates:
            return True, "无修改项"
        with self._op_lock:
            with self._usb_guard():
                paths = self._discover_paths_unlocked()
                if not paths:
                    return False, "未检测到相机（请确认 A7M3 已连接并处于电脑遥控模式）"

                args: List[str] = []
                for key, value in updates.items():
                    cfg_path = paths.get(key)
                    if not cfg_path:
                        continue
                    args.extend(["--set-config-value", f"{cfg_path}={value}"])

                if not args:
                    return False, "当前相机不支持修改所选参数"

                rc, out = self._run_gphoto(args, timeout=15.0)
                if rc != 0:
                    return False, f"修改参数失败（提示：修改快门/光圈请将拨盘转到 M/S/A 档）: {out[:200]}"
                return True, "相机参数已更新"

    def capture_liveview(self, dest_path: Path) -> Tuple[bool, Optional[Path], str]:
        """
        Capture A7M3 live-view viewfinder frame WITHOUT firing the mechanical shutter!
        Great for zero-wear real-time metering and web framing preview.

        Note: `gphoto2 --capture-preview --filename <dir>/<name>` prepends `thumb_` to
        the basename on many versions (`<dir>/thumb_<name>`), so we parse the actual
        `Saving file as ...` output path.
        """
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self._op_lock:
            with self._usb_guard():
                rc, out = self._run_gphoto(
                    [
                        "--capture-preview",
                        "--force-overwrite",
                        "--filename",
                        str(dest_path),
                    ],
                    timeout=15.0,
                )
                actual_path: Optional[Path] = None
                for ln in out.splitlines():
                    m = SAVING_RE.search(ln.strip())
                    if m:
                        cand = Path(m.group(1).strip()).resolve()
                        if cand.exists():
                            actual_path = cand

                if actual_path is None:
                    for fallback in (dest_path, dest_path.parent / f"thumb_{dest_path.name}"):
                        if fallback.exists():
                            actual_path = fallback.resolve()
                            break

                if rc != 0 or actual_path is None:
                    return False, None, f"抓取实时取景失败: {out[:200]}"
                return True, actual_path, "OK"

    def capture_photo_and_download(
        self,
        dest_dir: Path,
        prefix: str = "auto",
        timeout: float = 45.0,
    ) -> Tuple[bool, Optional[Path], str]:
        """Trigger A7M3 shutter remotely, keep RAW on SD card, and download to `dest_dir`."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        pattern = str(dest_dir / f"{prefix}_%Y%m%d_%H%M%S_%n.%C")
        with self._op_lock:
            with self._usb_guard():
                rc, out = self._run_gphoto(
                    [
                        "--capture-image-and-download",
                        "--keep",
                        "--filename",
                        pattern,
                    ],
                    timeout=timeout,
                )
                saved_path: Optional[Path] = None
                for ln in out.splitlines():
                    m = SAVING_RE.search(ln.strip())
                    if m:
                        cand = Path(m.group(1).strip()).resolve()
                        if is_supported_image(cand):
                            saved_path = cand

                if rc != 0 or saved_path is None or not saved_path.exists():
                    return False, None, f"远程触发拍摄失败: {out[:240]}"

                wait_until_file_stable(saved_path, timeout_sec=10.0)
                return True, saved_path, "OK"
