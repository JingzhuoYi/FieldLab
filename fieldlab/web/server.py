from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import mimetypes
import platform
import secrets
import socket
import subprocess
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from http.cookies import SimpleCookie
from typing import List, Optional, Set

from ..camera.autopilot import AutoPilotEngine
from ..camera.camera_control import CameraController
from ..core.config import AppConfig
from ..core.keep_awake import KeepAwake
from ..core.io_image import is_supported_image, read_photo_info, render_thumbnail_jpeg
from ..core.models import StackMode
from ..core.pipeline import StreamingPipeline
from ..camera.simulator import CameraSimulator
from ..sources.base import FrameSource
from .pair_page import render_icon_png, render_pair_page
from .qr import qr_svg

logger = logging.getLogger(__name__)

STATIC_INDEX = Path(__file__).parent / "index.html"

LOOPBACK_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
TOKEN_COOKIE = "fl_token"
TOKEN_FILE_NAME = ".fieldlab_lan_token"
# Phones keep the pairing for ~400 days (the maximum modern browsers allow).
TOKEN_COOKIE_MAX_AGE = 400 * 24 * 3600


def get_mdns_hostname() -> Optional[str]:
    """Bonjour name such as 'My-MacBook.local' (stays the same when the IP changes)."""
    try:
        if platform.system() == "Darwin":
            res = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=2.0)
            name = res.stdout.strip()
            if res.returncode == 0 and name:
                return f"{name}.local"
        name = socket.gethostname().split(".")[0]
        return f"{name}.local" if name else None
    except Exception:
        return None


def _host_without_port(host_header: str) -> str:
    """'example:8765' -> 'example', '[::1]:8765' -> '::1'."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end > 0 else h
    if h.count(":") == 1:
        return h.split(":", 1)[0]
    return h


def _is_loopback_addr(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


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
        self._handler_cls = None
        self._lan_switch_lock = threading.Lock()
        self.keep_awake = KeepAwake()

        # LAN access is opt-in. When enabled, every non-local request must carry the access
        # token (URL ?token=..., cookie, or X-FieldLab-Token header). The token is stored in
        # a private file next to config.yaml so phones stay paired across restarts.
        self.allow_lan = bool(getattr(cfg.web, "allow_lan", False))
        self.token_path = Path(cfg.base_dir) / TOKEN_FILE_NAME
        self.access_token: Optional[str] = self._load_or_create_token() if self.allow_lan else None
        self._mdns_host: Optional[str] = get_mdns_hostname() if self.allow_lan else None
        self._icon_cache: dict = {}
        self._roots_lock = threading.Lock()
        # Folders the thumbnail / photo-info endpoints may read from (grows when the user scans a folder).
        self._import_roots: Set[Path] = {cfg.incoming_path.resolve(), cfg.output_path.resolve()}

    @property
    def bind_host(self) -> str:
        if not self.allow_lan:
            return "127.0.0.1"
        host = (self.cfg.web.host or "").strip()
        if not host or _is_loopback_addr(host) or host == "localhost":
            return "0.0.0.0"
        return host

    def _save_token(self, token: str) -> None:
        try:
            self.token_path.write_text(token + "\n", encoding="utf-8")
            self.token_path.chmod(0o600)
        except OSError as exc:
            logger.warning("Could not save LAN token to %s (%s); phones will need re-pairing next start", self.token_path, exc)

    def _load_or_create_token(self) -> str:
        try:
            tok = self.token_path.read_text(encoding="utf-8").strip()
            if len(tok) >= 20 and all(c.isalnum() or c in "-_" for c in tok):
                return tok
        except OSError:
            pass
        tok = secrets.token_urlsafe(18)
        self._save_token(tok)
        return tok

    def reset_token(self) -> str:
        """Issue a new token; every previously paired phone must scan the QR code again."""
        tok = secrets.token_urlsafe(18)
        self._save_token(tok)
        self.access_token = tok
        return tok

    def lan_url(self, host: Optional[str] = None) -> str:
        url = f"http://{host or get_lan_ip()}:{int(self.cfg.web.port)}/"
        if self.access_token:
            url += f"?token={self.access_token}"
        return url

    def network_info(self) -> dict:
        ip = get_lan_ip()
        port = int(self.cfg.web.port)
        if not self.allow_lan:
            return {"ok": True, "lan_enabled": False, "ip": ip, "port": port, "url": f"http://127.0.0.1:{port}"}
        return {
            "ok": True,
            "lan_enabled": True,
            "ip": ip,
            "port": port,
            "has_network": not ip.startswith("127."),
            "url": self.lan_url(ip),
            "mdns_url": self.lan_url(self._mdns_host) if self._mdns_host else None,
        }

    def set_lan_enabled(self, enabled: bool) -> bool:
        """Turn phone (LAN) access on/off while running by re-binding the listener.

        Returns the resulting state. On a bind failure it falls back to local-only.
        """
        with self._lan_switch_lock:
            enabled = bool(enabled)
            if enabled == self.allow_lan and self._httpd is not None:
                return self.allow_lan
            if enabled:
                self.access_token = self._load_or_create_token()
                if self._mdns_host is None:
                    self._mdns_host = get_mdns_hostname()
            self.allow_lan = enabled
            self.cfg.web.allow_lan = enabled
            self._stop_listener()
            try:
                self._start_listener()
            except OSError as exc:
                logger.warning("Could not switch phone access to %s (%s); falling back to local-only", enabled, exc)
                self.allow_lan = False
                self.cfg.web.allow_lan = False
                self._start_listener()
            if self.allow_lan:
                self.keep_awake.enable()
                logger.info("Phone access ON: %s", self.lan_url())
            else:
                self.keep_awake.disable()
                logger.info("Phone access OFF (local-only)")
            return self.allow_lan

    def icon_png(self, size: int) -> bytes:
        if size not in self._icon_cache:
            self._icon_cache[size] = render_icon_png(size)
        return self._icon_cache[size]

    def manifest(self, with_token: bool) -> dict:
        start = f"/?token={self.access_token}" if (with_token and self.access_token) else "/"
        return {
            "name": "FieldLab",
            "short_name": "FieldLab",
            "start_url": start,
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#0A090C",
            "theme_color": "#0A090C",
            "icons": [
                {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        }

    def add_import_root(self, folder: str) -> None:
        try:
            p = Path(folder).expanduser().resolve()
        except (OSError, RuntimeError):
            return
        if p.is_dir():
            with self._roots_lock:
                self._import_roots.add(p)

    def is_import_path_allowed(self, target: Path) -> bool:
        try:
            resolved = target.expanduser().resolve()
        except (OSError, RuntimeError):
            return False
        with self._roots_lock:
            roots = list(self._import_roots)
        export_base = getattr(self.pipeline, "_export_base_dir", None)
        if export_base:
            try:
                roots.append(Path(export_base).expanduser().resolve())
            except (OSError, RuntimeError):
                pass
        for root in roots:
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def start(self) -> None:
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def _deny(self, status: int, message: str) -> None:
                body = json.dumps({"ok": False, "error": message}, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_token_cookie(self, token: str) -> None:
                self.send_header(
                    "Set-Cookie",
                    f"{TOKEN_COOKIE}={token}; Path=/; Max-Age={TOKEN_COOKIE_MAX_AGE}; HttpOnly; SameSite=Strict",
                )

            def _send_bytes(self, data: bytes, content_type: str, cache: str = "no-store") -> None:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", cache)
                self.end_headers()
                self.wfile.write(data)

            def _cookie_token(self) -> str:
                raw_cookie = self.headers.get("Cookie", "")
                if raw_cookie:
                    try:
                        jar = SimpleCookie()
                        jar.load(raw_cookie)
                        if TOKEN_COOKIE in jar:
                            return jar[TOKEN_COOKIE].value
                    except Exception:
                        return ""
                return ""

            @staticmethod
            def _token_ok(tok: str) -> bool:
                expected = server_ref.access_token or ""
                return bool(tok) and bool(expected) and hmac.compare_digest(tok.encode(), expected.encode())

            def _send_unpaired_page(self) -> None:
                body = (
                    "<!DOCTYPE html><html lang='zh'><head><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width, initial-scale=1'><title>FieldLab</title></head>"
                    "<body style='background:#0A090C;color:#EDE7E3;font-family:-apple-system,sans-serif;"
                    "padding:32px;line-height:1.7;text-align:center'>"
                    "<h2>📱 这台手机还没连上 FieldLab</h2>"
                    "<p>请在电脑上打开扫码页（双击「户外手机版」启动器会自动弹出），用手机相机重新扫一下二维码。</p>"
                    "<p style='color:#A79E99;font-size:14px'>如果之前能用、现在不行，可能是口令被重置了，重新扫码即可。</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(HTTPStatus.UNAUTHORIZED)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _is_this_computer(self) -> bool:
                """True only for the browser on the computer itself (never for a paired phone)."""
                host_name = _host_without_port(self.headers.get("Host", ""))
                return host_name in LOOPBACK_HOSTNAMES and _is_loopback_addr(self.client_address[0])

            def _check_access(self, method: str, query: dict) -> bool:
                """
                Returns True when the request may proceed; otherwise sends an error and returns False.
                - Host header must be a loopback name unless LAN access is enabled (blocks DNS rebinding).
                - LAN mode: anything that is not (loopback client + loopback Host) needs the startup token.
                - POST: JSON only, and a browser Origin (if sent) must match the Host.
                """
                self._set_token_cookie = False
                self._authed_by_token = False
                host_header = self.headers.get("Host", "")
                host_name = _host_without_port(host_header)
                local_host = host_name in LOOPBACK_HOSTNAMES
                local_client = _is_loopback_addr(self.client_address[0])

                if not server_ref.allow_lan:
                    if not local_host:
                        self._deny(HTTPStatus.FORBIDDEN, "仅允许本机访问。如需手机访问，请在 config.yaml 设置 web.allow_lan: true 或使用 --lan 启动。")
                        return False
                elif not (local_client and local_host):
                    # Any valid credential is enough: an outdated ?token= in an old home-screen
                    # shortcut must not lock out a phone whose cookie is current.
                    url_tok = query.get("token", [""])[0]
                    url_ok = self._token_ok(url_tok)
                    if not (url_ok or self._token_ok(self.headers.get("X-FieldLab-Token", ""))
                            or self._token_ok(self._cookie_token())):
                        if method == "GET" and urllib.parse.urlparse(self.path).path in ("/", "/index.html"):
                            self._send_unpaired_page()
                        else:
                            self._deny(HTTPStatus.UNAUTHORIZED, "缺少或错误的访问口令，请在电脑上重新扫码连接。")
                        return False
                    self._set_token_cookie = url_ok
                    self._authed_by_token = True

                if method == "POST":
                    ctype = (self.headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
                    if ctype != "application/json":
                        self._deny(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "仅接受 application/json 请求")
                        return False
                    origin = self.headers.get("Origin")
                    if origin is not None:
                        origin_netloc = urllib.parse.urlparse(origin).netloc.lower()
                        if not origin_netloc or origin_netloc != host_header.strip().lower():
                            self._deny(HTTPStatus.FORBIDDEN, "跨站请求已拒绝")
                            return False
                return True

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
                if not self._check_access("GET", query):
                    return

                if route == "/" or route == "/index.html":
                    html = STATIC_INDEX.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.send_header("Cache-Control", "no-store")
                    if self._set_token_cookie and server_ref.access_token:
                        # Lets the page's fetch()/<img> requests authenticate without touching the JS.
                        self._send_token_cookie(server_ref.access_token)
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
                    self._send_json({**server_ref.network_info(), "can_toggle": self._is_this_computer()})
                    return

                if route == "/pair":
                    html = render_pair_page(server_ref.network_info()).encode("utf-8")
                    self._send_bytes(html, "text/html; charset=utf-8")
                    return

                if route == "/pair/qr.svg":
                    info = server_ref.network_info()
                    which = query.get("which", ["ip"])[0]
                    url = info.get("mdns_url") if which == "mdns" else info.get("url")
                    if not info.get("lan_enabled") or not url:
                        self.send_error(HTTPStatus.NOT_FOUND, "LAN access is off")
                        return
                    self._send_bytes(qr_svg(url).encode("utf-8"), "image/svg+xml")
                    return

                if route == "/manifest.webmanifest":
                    # Only hand out a tokened start_url to someone who already proved they hold the token.
                    body = json.dumps(server_ref.manifest(with_token=self._authed_by_token), ensure_ascii=False)
                    self._send_bytes(body.encode("utf-8"), "application/manifest+json; charset=utf-8")
                    return

                if route in ("/icons/icon-192.png", "/icons/icon-512.png", "/icons/apple-touch-icon.png"):
                    size = {"icon-192.png": 192, "icon-512.png": 512}.get(route.rsplit("/", 1)[-1], 180)
                    self._send_bytes(server_ref.icon_png(size), "image/png", cache="public, max-age=86400")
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
                    if raw_path and not server_ref.is_import_path_allowed(target):
                        self.send_error(HTTPStatus.FORBIDDEN, "Path is outside scanned import folders")
                        return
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
                    if raw_path and not server_ref.is_import_path_allowed(target):
                        self._send_json({"ok": False, "error": "只能读取已扫描的导入文件夹中的照片"}, HTTPStatus.FORBIDDEN)
                        return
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
                if not self._check_access("POST", urllib.parse.parse_qs(parsed.query)):
                    return
                body = self._read_json_body()

                if route == "/api/lan/set":
                    if not self._is_this_computer():
                        self._send_json({"ok": False, "error": "只能在电脑本机上开关手机访问"}, HTTPStatus.FORBIDDEN)
                        return
                    want = bool(body.get("enabled"))
                    # Respond first, then re-bind: this request is served by the listener being replaced.
                    self._send_json({"ok": True, "lan_enabled": want})
                    threading.Thread(target=server_ref.set_lan_enabled, args=(want,), name="LanSwitch", daemon=True).start()
                    return

                if route == "/api/lan/reset_token":
                    if not server_ref.allow_lan:
                        self._send_json({"ok": False, "error": "手机访问未开启"}, HTTPStatus.BAD_REQUEST)
                        return
                    new_tok = server_ref.reset_token()
                    payload = json.dumps({"ok": True, **server_ref.network_info()}, ensure_ascii=False).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-store")
                    self._send_token_cookie(new_tok)  # keep the device that pressed reset paired
                    self.end_headers()
                    self.wfile.write(payload)
                    return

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
                    if res.get("ok"):
                        server_ref.add_import_root(folder)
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
                    server_ref.add_import_root(folder)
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

        if not self.allow_lan and self.cfg.web.host not in ("127.0.0.1", "localhost", "::1"):
            logger.warning("web.host=%s ignored: LAN access is off (set web.allow_lan: true to enable)", self.cfg.web.host)
        self._handler_cls = Handler
        self._start_listener()
        if self.allow_lan:
            self.keep_awake.enable()
        logger.info("Web UI listening at http://localhost:%d", self.cfg.web.port)

    def _start_listener(self) -> None:
        self._httpd = ThreadingHTTPServer((self.bind_host, int(self.cfg.web.port)), self._handler_cls)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="WebServer", daemon=True)
        self._thread.start()

    def _stop_listener(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def stop(self) -> None:
        self._stop_listener()
        self.keep_awake.disable()
