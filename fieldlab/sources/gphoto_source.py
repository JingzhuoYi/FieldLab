from __future__ import annotations

from contextlib import contextmanager
import logging
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

from ..core.io_image import is_supported_image, wait_until_file_stable
from .base import FrameCallback, FrameSource

logger = logging.getLogger(__name__)

SAVING_RE = re.compile(r"Saving file as (.+)$")
# Shown until a camera is actually connected; afterwards the detected model name is shown verbatim.
WAITING_LABEL = "等待相机连接"


class GPhoto2Source(FrameSource):
    """
    Passive USB-C tether listener for Sony A7M3 (ILCE-7M3) via `gphoto2`.

    Camera setup required on Sony A7M3:
      1. Setup -> USB Connection -> PC Remote
      2. Setup -> PC Remote Settings -> Still Img. Save Dest. -> PC + Camera

    Workflow:
      You compose, adjust settings, and press the physical shutter button on A7M3.
      `gphoto2 --wait-event-and-download --keep` receives each newly captured photo
      over USB-C (while keeping the original safely on the SD card) and emits it
      immediately to the streaming processing pipeline.
    """

    def __init__(
        self,
        download_dir: Path,
        on_frame: FrameCallback,
        gphoto2_bin: str = "gphoto2",
        auto_release_usb_lock: bool = True,
        on_reconnect: Optional[Callable[[], None]] = None,
    ):
        self.download_dir = download_dir
        self.on_frame = on_frame
        self.gphoto2_bin = gphoto2_bin
        self.auto_release_usb_lock = auto_release_usb_lock
        self.on_reconnect = on_reconnect
        self._was_disconnected: bool = False

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._usb_idle_event = threading.Event()
        self._usb_idle_event.set()
        self._pause_lock = threading.Lock()
        self._pause_depth = 0
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._connected: bool = False
        self._camera_model: str = WAITING_LABEL
        self._last_error: Optional[str] = None

    def _terminate_proc(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    @contextmanager
    def acquire_usb_control(self) -> Iterator[None]:
        """
        Temporarily pause passive `--wait-event-and-download` listening and release
        USB interface 0 so CameraController / AutoPilot can run gphoto2 commands
        without Error -53 conflicts. Automatically resumes listening on exit.
        """
        with self._pause_lock:
            self._pause_depth += 1
            self._pause_event.set()
            self._terminate_proc()
        self._usb_idle_event.wait(timeout=5.0)
        try:
            yield
        finally:
            with self._pause_lock:
                self._pause_depth = max(0, self._pause_depth - 1)
                if self._pause_depth == 0:
                    self._pause_event.clear()

    def start(self) -> None:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="GPhoto2Listener", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=4.0)

    def _release_os_usb_lock(self) -> None:
        if not self.auto_release_usb_lock:
            return
        sys_name = platform.system()
        if sys_name == "Darwin":
            # Modern macOS uses `ptpcamerad` & `icdd` (plus legacy `PTPCamera`),
            # which immediately hijack USB interface 0 whenever a camera connects or gphoto2 restarts.
            targets = ["ptpcamerad", "PTPCamera", "mscamerad-xpc", "icdd"]
            subprocess.run(
                ["killall", "-9", *targets],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            targets = ["gvfs-gphoto2-volume-monitor", "gvfsd-gphoto2"]
            subprocess.run(
                ["killall", "-9", *targets],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

    def _detect_camera(self) -> Optional[str]:
        if shutil.which(self.gphoto2_bin) is None:
            self._last_error = f"未找到 {self.gphoto2_bin}，请先安装 gphoto2"
            return None
        try:
            res = subprocess.run(
                [self.gphoto2_bin, "--auto-detect"],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            # Output format:
            # Model                          Port
            # ----------------------------------------------------------
            # Sony Alpha-A7 III (Control)    usb:001,004
            for ln in lines[2:]:
                if "usb:" in ln:
                    model = ln.split("usb:")[0].strip()
                    return model or "USB Camera"
        except Exception as exc:
            self._last_error = str(exc)
        return None

    def _loop(self) -> None:
        consecutive_failures = 0
        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                self._usb_idle_event.set()
                self._stop_event.wait(0.2)
                continue

            self._usb_idle_event.clear()
            self._release_os_usb_lock()
            model = self._detect_camera()
            if self._pause_event.is_set():
                self._usb_idle_event.set()
                continue
            if not model:
                self._connected = False
                self._was_disconnected = True
                self._camera_model = WAITING_LABEL
                consecutive_failures = 0
                self._usb_idle_event.set()
                self._stop_event.wait(2.5)
                continue

            # Kill macOS ptpcamerad AGAIN immediately before launching gphoto2 so launchd
            # cannot steal USB interface 0 in the window after --auto-detect.
            self._release_os_usb_lock()
            self._camera_model = WAITING_LABEL

            filename_pattern = str(self.download_dir / "a7m3_%Y%m%d_%H%M%S_%n.%C")
            cmd = [
                self.gphoto2_bin,
                "--wait-event-and-download=3600s",
                "--keep",
                "--filename",
                filename_pattern,
            ]
            claimed_ok = False
            saw_usb_claim_error = False
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                assert self._proc.stdout is not None
                for raw_line in self._proc.stdout:
                    if self._stop_event.is_set() or self._pause_event.is_set():
                        break
                    line = raw_line.strip()
                    if not line:
                        continue

                    if "Waiting for" in line:
                        claimed_ok = True
                        consecutive_failures = 0
                        self._connected = True
                        self._camera_model = model
                        self._last_error = None
                        if self._was_disconnected:
                            self._was_disconnected = False
                            if self.on_reconnect is not None:
                                try:
                                    self.on_reconnect()
                                except Exception:
                                    pass
                        logger.info("Connected & listening for shutter events: %s", model)
                        continue

                    m = SAVING_RE.search(line)
                    if m:
                        if not claimed_ok:
                            claimed_ok = True
                            consecutive_failures = 0
                            self._connected = True
                            self._camera_model = model
                            self._last_error = None
                        saved_path = Path(m.group(1).strip()).resolve()
                        if is_supported_image(saved_path):
                            wait_until_file_stable(saved_path, timeout_sec=10.0)
                            logger.info("Camera transferred frame: %s", saved_path.name)
                            self.on_frame(saved_path)
                    elif "Could not claim the USB device" in line or "Error (-53" in line:
                        saw_usb_claim_error = True
                        self._connected = False
                        self._camera_model = WAITING_LABEL
                        self._last_error = (
                            "USB 接口被 macOS (ptpcamerad) 或其他软件占用 (-53)，正在尝试自动释放。"
                            "若持续失败，请退出「照片/图像捕捉/Lightroom」并开关一次相机电源。"
                        )
                        logger.warning("gphoto2: %s", line)
                    elif "ERROR" in line.upper():
                        if not saw_usb_claim_error:
                            self._last_error = line
                        logger.warning("gphoto2: %s", line)

                rc = self._proc.wait(timeout=3.0)
                if self._pause_event.is_set():
                    # Voluntarily paused for AutoPilot / parameter control
                    consecutive_failures = 0
                elif rc != 0 or not claimed_ok:
                    self._connected = False
                    self._camera_model = WAITING_LABEL
                    consecutive_failures += 1
                else:
                    # Clean 3600s cycle completed; immediately re-arm without dropping status long
                    self._connected = False
                    consecutive_failures = 0
            except Exception as exc:
                if not self._pause_event.is_set():
                    self._connected = False
                    self._camera_model = WAITING_LABEL
                    consecutive_failures += 1
                    self._last_error = str(exc)
                    logger.warning("gphoto2 session interrupted: %s", exc)
            finally:
                self._proc = None
                self._usb_idle_event.set()

            if not self._stop_event.is_set() and not self._pause_event.is_set():
                backoff = min(5.0, 1.5 * consecutive_failures) if consecutive_failures > 0 else 0.2
                self._stop_event.wait(backoff)

    def status_dict(self) -> dict:
        return {
            "source_type": "gphoto2",
            "connected": self._connected,
            "camera_model": self._camera_model,
            "last_error": self._last_error,
        }
