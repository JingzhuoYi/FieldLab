from __future__ import annotations

import json
import logging
import mimetypes
import platform
import socket
import subprocess
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List, Optional

from ..camera.autopilot import AutoPilotEngine
from ..camera.camera_control import CameraController
from ..core.config import AppConfig
from ..core.io_image import is_supported_image, read_photo_info, render_thumbnail_jpeg
from ..core.models import StackMode
from ..core.pipeline import StreamingPipeline
from ..camera.simulator import CameraSimulator
from ..sources.base import FrameSource

logger = logging.getLogger(__name__)

STATIC_INDEX = Path(__file__).parent / "index.html"


def get_lan_ip() -> str:
    """Detect this machine's active LAN IPv4 address (macOS Wi-Fi or Raspberry Pi AP)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


class FieldLabWebServer:
    """
    Lightweight stdlib HTTP server for mobile/desktop field control, live preview,
    gallery management (rename/delete), and AutoPilot remote camera control.
    """

    def __init__(
        self,
        cfg: AppConfig,
        pipeline: StreamingPipeline,
        sources: List[FrameSource],
        simulator: CameraSimulator,
        camera_controller: Optional[CameraController] = None,
        autopilot: Optional[AutoPilotEngine] = None,
    ):
        self.cfg = cfg
        self.pipeline = pipeline
        self.sources = sources
        self.simulator = simulator
        self.camera_controller = camera_controller or CameraController(
            gphoto2_bin=cfg.camera.gphoto2_bin,
            auto_release_usb_lock=cfg.camera.auto_release_usb_lock,
        )
        self.autopilot = autopilot or AutoPilotEngine(cfg, pipeline, self.camera_controller)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> dict:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}

            def _serve_file(self, file_path: Path, download: bool = False) -> None:
                if not file_path.exists() or not file_path.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                    return
                mime, _ = mimetypes.guess_type(str(file_path))
                if not mime:
                    mime = "application/octet-stream"
                data = file_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                if download:
                    encoded_name = urllib.parse.quote(file_path.name)
                    self.send_header(
                        "Content-Disposition",
                        f"attachment; filename*=UTF-8''{encoded_name}",
                    )
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                route = parsed.path
                query = urllib.parse.parse_qs(parsed.query)

                if route == "/" or route == "/index.html":
                    html = STATIC_INDEX.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return

                if route == "/api/status":
                    status = server_ref.pipeline.get_status()
                    status["sources"] = [s.status_dict() for s in server_ref.sources]
                    status["simulator"] = server_ref.simulator.status_dict()
                    status["autopilot"] = server_ref.autopilot.status_dict()
                    status["incoming_dir"] = str(server_ref.cfg.incoming_path)
                    status["output_dir"] = str(server_ref.cfg.output_path)
                    self._send_json(status)
                    return

                if route == "/api/network":
                    ip = get_lan_ip()
                    port = int(server_ref.cfg.web.port)
                    self._send_json({
                        "ok": True,
                        "ip": ip,
                        "port": port,
                        "url": f"http://{ip}:{port}",
                    })
                    return

                if route == "/api/camera/settings":
                    res = server_ref.camera_controller.read_settings()
                    self._send_json(res)
                    return

                if route == "/api/import/thumb":
                    raw_path = query.get("path", [""])[0]
                    size_str = query.get("size", ["300"])[0]
                    try:
                        max_edge = max(80, min(1800, int(size_str)))
                    except ValueError:
                        max_edge = 300
                    target = Path(raw_path).expanduser()
                    if not raw_path or not target.exists() or not target.is_file() or not is_supported_image(target):
                        self.send_error(HTTPStatus.NOT_FOUND, "Thumbnail not found")
                        return
                    thumb_bytes = render_thumbnail_jpeg(target, max_edge=max_edge)
                    if not thumb_bytes:
                        self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "Failed to render thumbnail")
                        return
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(thumb_bytes)))
                    self.send_header("Cache-Control", "private, max-age=300")
                    self.end_headers()
                    self.wfile.write(thumb_bytes)
                    return

                if route == "/api/import/info":
                    raw_path = query.get("path", [""])[0]
                    target = Path(raw_path).expanduser()
                    if not raw_path or not target.exists() or not target.is_file() or not is_supported_image(target):
                        self._send_json({"ok": False, "error": "照片不存在"}, HTTPStatus.NOT_FOUND)
                        return
                    try:
                        self._send_json(read_photo_info(target))
                    except Exception as exc:
                        self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return

                if route == "/preview/live.jpg":
                    live_path = server_ref.cfg.output_path / "_live_preview.jpg"
                    self._serve_file(live_path, download=False)
                    return

                if route == "/preview/liveview.jpg":
                    lv_path = server_ref.cfg.output_path / "_liveview_meter.jpg"
                    self._serve_file(lv_path, download=False)
                    return

                if route.startswith("/files/"):
                    rel_path = urllib.parse.unquote(route[len("/files/"):]).lstrip("/")
                    out_root = server_ref.cfg.output_path.resolve()
                    target = (out_root / rel_path).resolve()
                    try:
                        target.relative_to(out_root)
                    except ValueError:
                        self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
                        return
                    if not target.exists():
                        # Fallback to direct filename inside out_root, JPEG/, or TIFF/
                        base = Path(rel_path).name
                        for cand in (out_root / base, out_root / "JPEG" / base, out_root / "TIFF" / base):
                            if cand.exists():
                                target = cand
                                break
                    download = query.get("download", ["0"])[0] == "1"
                    self._serve_file(target, download=download)
                    return

                self.send_error(HTTPStatus.NOT_FOUND, "Not found")

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                route = parsed.path
                body = self._read_json_body()

                if route == "/api/mode":
                    mode_str = str(body.get("mode", "")).lower()
                    try:
                        mode = StackMode(mode_str)
                    except ValueError:
                        self._send_json({"ok": False, "error": f"Invalid mode: {mode_str}"}, HTTPStatus.BAD_REQUEST)
                        return
                    server_ref.pipeline.set_mode(mode)
                    self._send_json({"ok": True, "mode": mode.value})
                    return

                if route == "/api/settings":
                    if "align_enabled" in body:
                        server_ref.pipeline.set_align_enabled(bool(body["align_enabled"]))
                    if "idle_timeout_sec" in body:
                        server_ref.pipeline.set_idle_timeout(float(body["idle_timeout_sec"]))
                    if "double_blend_mode" in body:
                        server_ref.pipeline.set_double_blend_mode(str(body["double_blend_mode"]))
                    if "panorama_projection" in body:
                        server_ref.pipeline.set_panorama_projection(str(body["panorama_projection"]))
                    self._send_json({"ok": True})
                    return

                if route == "/api/finalize":
                    triggered = server_ref.pipeline.request_finalize()
                    self._send_json({"ok": True, "triggered": triggered})
                    return

                if route == "/api/discard":
                    discarded = server_ref.pipeline.request_discard()
                    self._send_json({"ok": True, "discarded": discarded})
                    return

                if route == "/api/gallery/delete":
                    session_id = str(body.get("session_id", "")).strip()
                    ok, msg = server_ref.pipeline.delete_gallery_item(session_id)
                    self._send_json(
                        {"ok": ok, "message": msg},
                        HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if route == "/api/gallery/rename":
                    session_id = str(body.get("session_id", "")).strip()
                    new_name = str(body.get("new_name", "")).strip()
                    ok, msg, updated = server_ref.pipeline.rename_gallery_item(session_id, new_name)
                    self._send_json(
                        {"ok": ok, "message": msg, "item": updated},
                        HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if route == "/api/camera/settings":
                    updates = body.get("updates", {})
                    if not isinstance(updates, dict):
                        self._send_json({"ok": False, "error": "updates 必须为字典"}, HTTPStatus.BAD_REQUEST)
                        return
                    clean_updates = {str(k): str(v) for k, v in updates.items() if v is not None and str(v) != ""}
                    ok, msg = server_ref.camera_controller.set_settings(clean_updates)
                    self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                    return

                if route == "/api/autopilot/meter":
                    method = str(body.get("method", "liveview")).lower()
                    auto_apply = bool(body.get("auto_apply", True))
                    night_scene = bool(body.get("night_scene", False))
                    priority = str(body.get("exposure_priority", "shutterspeed")).lower()
                    ok, msg = server_ref.autopilot.start_auto_meter_async(
                        method="test_shot" if method == "test_shot" else "liveview",
                        auto_apply=auto_apply,
                        night_scene=night_scene,
                        exposure_priority=priority,
                    )
                    self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if route == "/api/autopilot/run":
                    scene_id = str(body.get("scene_id", "")).strip()
                    auto_meter = bool(body.get("auto_meter", True))
                    meter_method = str(body.get("meter_method", "liveview")).lower()
                    priority = str(body.get("exposure_priority", "shutterspeed")).lower()
                    custom_frames = int(body["frames"]) if body.get("frames") else None
                    custom_ev_step = float(body["ev_step"]) if body.get("ev_step") is not None else None
                    custom_interval = float(body["interval_sec"]) if body.get("interval_sec") is not None else None
                    ok, msg = server_ref.autopilot.start_scene_async(
                        scene_id=scene_id,
                        auto_meter=auto_meter,
                        meter_method="test_shot" if meter_method == "test_shot" else "liveview",
                        exposure_priority=priority,
                        custom_frames=custom_frames,
                        custom_ev_step=custom_ev_step,
                        custom_interval=custom_interval,
                    )
                    self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                    return

                if route == "/api/export/config":
                    base_dir = str(body.get("base_dir", "")).strip()
                    subfolder = str(body.get("subfolder", "")).strip()
                    layout = str(body.get("layout", "together")).strip()
                    ok, msg, extra = server_ref.pipeline.set_export_config(
                        base_dir=base_dir,
                        subfolder=subfolder,
                        layout=layout,
                    )
                    self._send_json(
                        {"ok": ok, "message": msg, **extra},
                        HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if route == "/api/import/pick_folder":
                    sys_name = platform.system()
                    try:
                        if sys_name == "Darwin":
                            res = subprocess.run(
                                ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择要批量合成的照片文件夹")'],
                                capture_output=True,
                                text=True,
                                timeout=60.0,
                                check=False,
                            )
                        elif sys_name == "Windows":
                            ps_cmd = (
                                "Add-Type -AssemblyName System.Windows.Forms; "
                                "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                                "$f.Description = '选择要批量合成的照片文件夹'; "
                                "if ($f.ShowDialog() -eq 'OK') { Write-Output $f.SelectedPath }"
                            )
                            res = subprocess.run(
                                ["powershell", "-NoProfile", "-Command", ps_cmd],
                                capture_output=True,
                                text=True,
                                timeout=60.0,
                                check=False,
                            )
                        else:
                            self._send_json({"ok": False, "error": "当前系统不支持原生弹窗，请直接粘贴本地文件夹路径"})
                            return
                        chosen = res.stdout.strip()
                        if res.returncode == 0 and chosen:
                            self._send_json({"ok": True, "folder": chosen})
                        else:
                            self._send_json({"ok": False, "error": "已取消选择"})
                    except Exception as exc:
                        self._send_json({"ok": False, "error": f"打开选文件夹窗口失败: {exc}"})
                    return

                if route == "/api/import/scan":
                    folder = str(body.get("folder", "")).strip()
                    recursive = bool(body.get("recursive", False))
                    res = server_ref.pipeline.scan_local_folder(folder, recursive=recursive)
                    self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                    return

                if route == "/api/import/folder":
                    folder = str(body.get("folder", "")).strip()
                    recursive = bool(body.get("recursive", False))
                    mode_str = str(body.get("mode", server_ref.pipeline.get_status()["active_mode"])).lower()
                    align_enabled = bool(body.get("align_enabled", True))
                    blend = str(body.get("double_blend_mode", "screen")).lower()
                    pano_proj = str(body.get("panorama_projection", "auto")).lower()
                    selected_files = body.get("selected_files")
                    if selected_files is not None and not isinstance(selected_files, list):
                        selected_files = None
                    sort_order = str(body.get("sort_order", "name")).lower()
                    try:
                        mode = StackMode(mode_str)
                    except ValueError:
                        self._send_json({"ok": False, "message": f"无效模式: {mode_str}"}, HTTPStatus.BAD_REQUEST)
                        return
                    ok, msg, extra = server_ref.pipeline.start_local_folder_import(
                        folder_path=folder,
                        mode=mode,
                        align_enabled=align_enabled,
                        double_blend_mode=blend,
                        panorama_projection=pano_proj,
                        recursive=recursive,
                        selected_files=selected_files,
                        sort_order=sort_order,
                    )
                    self._send_json(
                        {"ok": ok, "message": msg, **extra},
                        HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                    return

                if route == "/api/autopilot/cancel":
                    cancelled = server_ref.autopilot.cancel()
                    self._send_json({"ok": True, "cancelled": cancelled})
                    return

                # Keep backend simulate API for automated testing / CLI scripts (removed from Web UI)
                if route == "/api/simulate":
                    mode_str = str(body.get("mode", server_ref.pipeline.get_status()["active_mode"])).lower()
                    try:
                        mode = StackMode(mode_str)
                    except ValueError:
                        self._send_json({"ok": False, "error": f"Invalid mode: {mode_str}"}, HTTPStatus.BAD_REQUEST)
                        return
                    server_ref.pipeline.set_mode(mode)
                    started = server_ref.simulator.run_async(
                        mode=mode,
                        interval_sec=float(body.get("interval_sec", 0.7)),
                    )
                    self._send_json({"ok": started, "mode": mode.value})
                    return

                self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        self._httpd = ThreadingHTTPServer((self.cfg.web.host, int(self.cfg.web.port)), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="WebServer", daemon=True)
        self._thread.start()
        logger.info("Web UI listening at http://localhost:%d", self.cfg.web.port)

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
