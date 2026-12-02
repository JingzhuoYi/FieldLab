from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .align import FrameAligner
from .config import AppConfig
from .io_image import fit_aspect_cover, is_supported_image, load_image_float32, save_dual_outputs, save_preview_jpeg
from .models import MODE_LABELS, FrameRecord, SessionResult, SessionStatus, StackMode
from ..processors import PANORAMA_PROJECTIONS, PanoramaProcessor, StreamingProcessor, create_processor
from ..processors.double_exposure import VALID_BLEND_MODES

logger = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff\-]+")


class StreamingPipeline:
    """
    Producer-Consumer Streaming Synthesis Pipeline.

    - Camera / Folder source calls `enqueue_file(path)` without blocking USB transfer.
    - Background worker decodes each frame immediately as it arrives, aligns it,
      updates the active streaming processor, and refreshes the live web preview JPEG.
    - When you stop shooting (idle timeout expires) OR press "Finish Group Now",
      finalizes both 16-bit lossless TIFF and ready-to-share JPEG outputs!
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.cfg.ensure_dirs()

        self._mode: StackMode = cfg.default_stack_mode
        self._align_enabled: bool = cfg.pipeline.align_frames
        self._idle_timeout_sec: float = float(cfg.pipeline.idle_timeout_sec)
        self._double_blend_mode: str = "screen"
        self._panorama_projection: str = "auto"

        self._lock = threading.RLock()
        self._queue: "queue.Queue[Path]" = queue.Queue()
        self._stop_event = threading.Event()
        self._finalize_event = threading.Event()
        self._discard_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        # Active session state
        self._status: SessionStatus = SessionStatus.IDLE
        self._session_id: Optional[str] = None
        self._session_mode: Optional[StackMode] = None
        self._session_started_at: float = 0.0
        self._last_frame_at: float = 0.0
        self._processor: Optional[StreamingProcessor] = None
        self._aligner: Optional[FrameAligner] = None
        self._frames: List[FrameRecord] = []
        self._last_error: Optional[str] = None
        self._preview_version: int = 0
        self._preview_source: str = "manual"  # "manual" | "import"
        self._batch_import_total: int = 0
        self._batch_import_active: bool = False
        self._export_base_dir: str = str(self.cfg.output_path)
        self._export_subfolder: str = ""
        self._export_layout: str = "together"  # "together" | "split"

        self._live_preview_path = self.cfg.output_path / "_live_preview.jpg"
        self._has_live_preview: bool = False
        # Clear any stale live preview left over from a previous run
        try:
            self._live_preview_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._gallery_path = self.cfg.output_path / "gallery.json"
        self._history: List[dict] = self._load_gallery()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="FieldLabWorker", daemon=True
        )
        self._worker_thread.start()
        logger.info("StreamingPipeline started (mode=%s, align=%s)", self._mode.value, self._align_enabled)

    def stop(self, finalize_active: bool = True) -> None:
        if finalize_active:
            with self._lock:
                if self._processor is not None and self._processor.frame_count > 0:
                    self._finalize_event.set()
            # Give worker brief moment to flush active session
            deadline = time.time() + 10.0
            while time.time() < deadline:
                with self._lock:
                    if self._processor is None and self._queue.empty():
                        break
                time.sleep(0.1)

        self._stop_event.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=5.0)

    # ------------------------------------------------------------------
    # Public Controls (Web UI / CLI / Future Raspberry Pi GPIO)
    # ------------------------------------------------------------------
    def enqueue_file(self, path: Path) -> None:
        self._queue.put(path)

    def set_mode(self, mode: StackMode) -> None:
        with self._lock:
            prev_mode = self._mode
            self._mode = mode
            # Double exposure & Panorama have intentionally distinct framings -> disable pre-align
            if mode in (StackMode.DOUBLE, StackMode.PANORAMA):
                self._align_enabled = False
            elif prev_mode in (StackMode.DOUBLE, StackMode.PANORAMA) and mode in (
                StackMode.MEAN,
                StackMode.MEDIAN,
                StackMode.HDR,
            ):
                self._align_enabled = True
            logger.info("Default synthesis mode set to %s (align=%s)", mode.value, self._align_enabled)

    def set_double_blend_mode(self, blend_mode: str) -> None:
        with self._lock:
            if blend_mode in VALID_BLEND_MODES:
                self._double_blend_mode = blend_mode
                logger.info("Double exposure blend mode set to %s", blend_mode)

    def set_panorama_projection(self, projection: str) -> None:
        if projection not in PANORAMA_PROJECTIONS:
            return
        proc_to_refresh: Optional[PanoramaProcessor] = None
        with self._lock:
            self._panorama_projection = projection
            if isinstance(self._processor, PanoramaProcessor) and self._processor.frame_count >= 2:
                proc_to_refresh = self._processor
            logger.info("Panorama projection set to %s", projection)

        if proc_to_refresh is not None:
            proc_to_refresh.set_projection(projection)
            preview = proc_to_refresh.get_live_preview()
            if preview is not None:
                save_preview_jpeg(
                    preview,
                    self._live_preview_path,
                    max_edge=self.cfg.pipeline.preview_max_edge,
                    cfg=self.cfg.output,
                )
                with self._lock:
                    notes = list(getattr(proc_to_refresh, "warnings", []) or [])
                    if notes:
                        self._last_error = " ".join(notes)
                    elif self._last_error and self._last_error.startswith("⚠️ 全景"):
                        self._last_error = None
                    self._has_live_preview = True
                    self._preview_version += 1

    def set_align_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._align_enabled = bool(enabled)

    def set_idle_timeout(self, seconds: float) -> None:
        with self._lock:
            self._idle_timeout_sec = max(0.0, float(seconds))

    def _safe_output_file(self, path_str: Optional[str]) -> Optional[Path]:
        if not path_str:
            return None
        try:
            p = Path(path_str).resolve()
            out_dir = self.cfg.output_path.resolve()
            rel = p.relative_to(out_dir)
            if len(rel.parts) == 1 or (len(rel.parts) == 2 and rel.parts[0] in ("JPEG", "TIFF")):
                return p
        except Exception:
            pass
        return None

    def delete_gallery_item(self, session_id: str) -> Tuple[bool, str]:
        with self._lock:
            idx = next((i for i, item in enumerate(self._history) if item.get("session_id") == session_id), None)
            if idx is None:
                return False, f"未找到成片记录: {session_id}"
            item = self._history.pop(idx)
            self._save_gallery()

        deleted_files: List[str] = []
        for key in ("tiff_path", "jpeg_path"):
            fp = self._safe_output_file(item.get(key))
            if fp is not None and fp.exists():
                try:
                    fp.unlink()
                    deleted_files.append(fp.name)
                except OSError as exc:
                    logger.warning("Failed to delete %s: %s", fp, exc)

        logger.info("Deleted gallery session %s (files: %s)", session_id, ", ".join(deleted_files))
        return True, f"已删除 {session_id}"

    def rename_gallery_item(self, session_id: str, new_name: str) -> Tuple[bool, str, Optional[dict]]:
        cleaned = _SAFE_NAME_RE.sub("_", new_name.strip()).strip("_")
        if not cleaned:
            return False, "名称不能为空（仅支持中英文、数字、下划线和短横线）", None
        if len(cleaned) > 80:
            cleaned = cleaned[:80]

        with self._lock:
            item = next((x for x in self._history if x.get("session_id") == session_id), None)
            if item is None:
                return False, f"未找到成片记录: {session_id}", None

            if cleaned == session_id:
                return True, "名称未变化", item

            # Check for filename collisions on disk or in gallery
            old_tiff = self._safe_output_file(item.get("tiff_path"))
            old_jpg = self._safe_output_file(item.get("jpeg_path"))

            new_tiff = (old_tiff.parent / f"{cleaned}{old_tiff.suffix or '.tiff'}") if old_tiff else None
            new_jpg = (old_jpg.parent / f"{cleaned}{old_jpg.suffix or '.jpg'}") if old_jpg else None

            if (new_tiff and new_tiff.exists() and new_tiff != old_tiff) or (
                new_jpg and new_jpg.exists() and new_jpg != old_jpg
            ):
                return False, f"本地目录已存在同名文件: {cleaned}", None

            if any(x.get("session_id") == cleaned for x in self._history):
                return False, f"画廊中已存在同名记录: {cleaned}", None

            try:
                if old_tiff and new_tiff and old_tiff.exists():
                    os.replace(old_tiff, new_tiff)
                    item["tiff_path"] = str(new_tiff)
                if old_jpg and new_jpg and old_jpg.exists():
                    os.replace(old_jpg, new_jpg)
                    item["jpeg_path"] = str(new_jpg)
            except OSError as exc:
                return False, f"重命名本地文件失败: {exc}", None

            item["session_id"] = cleaned
            item["display_name"] = cleaned
            self._save_gallery()
            logger.info("Renamed gallery session %s -> %s", session_id, cleaned)
            return True, f"已重命名为 {cleaned}", dict(item)

    def set_export_config(
        self,
        base_dir: str,
        subfolder: str = "",
        layout: str = "together",
    ) -> Tuple[bool, str, dict]:
        """Update output export directory (with optional new subfolder) and JPEG/TIFF layout."""
        clean_base = str(base_dir or "").strip()
        if not clean_base:
            return False, "导出目录不能为空", {}
        clean_sub = re.sub(r'[\\/:*?"<>|]+', "_", str(subfolder or "").strip()).strip(". ")
        clean_layout = "split" if str(layout).lower() == "split" else "together"
        base_path = Path(clean_base).expanduser().resolve()
        target_dir = (base_path / clean_sub) if clean_sub else base_path
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"无法创建或访问导出目录: {exc}", {}

        with self._lock:
            self._export_base_dir = str(base_path)
            self._export_subfolder = clean_sub
            self._export_layout = clean_layout
            self.cfg.storage.output_dir = str(target_dir)
            self._live_preview_path = target_dir / "_live_preview.jpg"
            self._gallery_path = target_dir / "gallery.json"
            self._history = self._load_gallery()

        return True, f"导出目录已更新为 {target_dir}", {
            "output_dir": str(target_dir),
            "export_base_dir": str(base_path),
            "export_subfolder": clean_sub,
            "export_layout": clean_layout,
        }

    def request_finalize(self) -> bool:
        with self._lock:
            if self._processor is None and self._queue.empty():
                return False
            self._finalize_event.set()
            return True

    def clear_live_preview(self, only_when_idle: bool = True) -> None:
        """Reset live preview back to empty (e.g. on camera reconnect or discard)."""
        with self._lock:
            if only_when_idle and self._processor is not None:
                return
            self._has_live_preview = False
            self._preview_version += 1
        try:
            self._live_preview_path.unlink(missing_ok=True)
        except OSError:
            pass

    def request_discard(self) -> bool:
        with self._lock:
            if self._processor is None:
                return False
            self._discard_event.set()
            return True

    def wait_until_idle(self, timeout_sec: float = 120.0) -> bool:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            with self._lock:
                if self._queue.empty() and self._processor is None and self._status in (
                    SessionStatus.IDLE,
                    SessionStatus.COMPLETED,
                    SessionStatus.ERROR,
                ):
                    return True
            time.sleep(0.1)
        return False

    # ------------------------------------------------------------------
    # Status & Gallery
    # ------------------------------------------------------------------
    def _load_gallery(self) -> List[dict]:
        if not self._gallery_path.exists():
            return []
        try:
            data = json.loads(self._gallery_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
        return []

    def _save_gallery(self) -> None:
        try:
            self._gallery_path.write_text(
                json.dumps(self._history[:100], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed to save gallery index: %s", exc)

    def get_status(self) -> Dict:
        with self._lock:
            now = time.time()
            countdown: Optional[float] = None
            if (
                self._processor is not None
                and self._idle_timeout_sec > 0
                and self._last_frame_at > 0
                and self._status == SessionStatus.RECEIVING
            ):
                remaining = self._idle_timeout_sec - (now - self._last_frame_at)
                countdown = round(max(0.0, remaining), 1)

            return {
                "status": self._status.value,
                "active_mode": self._mode.value,
                "active_mode_label": MODE_LABELS[self._mode],
                "session_id": self._session_id,
                "session_mode": self._session_mode.value if self._session_mode else None,
                "double_blend_mode": self._double_blend_mode,
                "panorama_projection": self._panorama_projection,
                "panorama_projection_used": (
                    self._processor.projection_used
                    if isinstance(self._processor, PanoramaProcessor)
                    else None
                ),
                "panorama_hfov_deg": (
                    round(self._processor.hfov_deg, 1)
                    if isinstance(self._processor, PanoramaProcessor) and self._processor.hfov_deg is not None
                    else None
                ),
                "align_enabled": self._align_enabled,
                "idle_timeout_sec": self._idle_timeout_sec,
                "idle_countdown_sec": countdown,
                "queue_size": self._queue.qsize(),
                "frame_count": self._processor.frame_count if self._processor else 0,
                "batch_import_active": self._batch_import_active,
                "batch_import_total": self._batch_import_total,
                "preview_version": self._preview_version,
                "preview_source": self._preview_source,
                "has_live_preview": self._has_live_preview and self._live_preview_path.exists(),
                "export_base_dir": self._export_base_dir,
                "export_subfolder": self._export_subfolder,
                "export_layout": self._export_layout,
                "last_error": self._last_error,
                "recent_frames": [
                    {
                        "index": f.index,
                        "filename": f.filename,
                        "process_time_sec": round(f.process_time_sec, 2),
                        "align_dx": round(f.align_dx, 1),
                        "align_dy": round(f.align_dy, 1),
                        "align_angle_deg": round(f.align_angle_deg, 2),
                    }
                    for f in self._frames[-12:]
                ],
                "gallery": self._history[:30],
            }

    # ------------------------------------------------------------------
    # Worker Implementation
    # ------------------------------------------------------------------
    def _start_new_session(self) -> None:
        with self._lock:
            mode = self._mode
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._session_id = f"{ts}_{mode.value}"
            self._session_mode = mode
            self._session_started_at = time.time()
            self._last_frame_at = self._session_started_at
            self._frames = []
            self._last_error = None
            self._status = SessionStatus.RECEIVING

            session_work = self.cfg.work_path / self._session_id
            self._processor = create_processor(
                mode,
                session_work,
                double_blend_mode=self._double_blend_mode,
                panorama_projection=self._panorama_projection,
            )
            self._aligner = (
                FrameAligner(exposure_invariant=(mode == StackMode.HDR))
                if (self._align_enabled and mode != StackMode.PANORAMA)
                else None
            )
            logger.info("Started new session %s (mode=%s, align=%s)", self._session_id, mode.value, self._align_enabled)

    def _process_single_frame(self, path: Path) -> None:
        if self._processor is None:
            self._start_new_session()

        assert self._processor is not None
        t0 = time.perf_counter()

        try:
            rgb = load_image_float32(path, half_size=self.cfg.pipeline.raw_half_size)

            # Ensure all frames in a session have matching resolution WITHOUT stretching/squashing
            if self._processor.shape is not None and rgb.shape != self._processor.shape:
                target_h, target_w = self._processor.shape[:2]
                rgb = fit_aspect_cover(rgb, target_h, target_w)

            dx = dy = angle = 0.0
            if self._aligner is not None:
                rgb, dx, dy, angle = self._aligner.align(rgb)

            self._processor.add_frame(rgb)
            elapsed = time.perf_counter() - t0

            # Update progressive live preview after every frame
            preview = self._processor.get_live_preview()
            if preview is not None:
                save_preview_jpeg(
                    preview,
                    self._live_preview_path,
                    max_edge=self.cfg.pipeline.preview_max_edge,
                    cfg=self.cfg.output,
                )

            with self._lock:
                notes = list(getattr(self._processor, "warnings", []) or [])
                if notes:
                    self._last_error = " ".join(notes)
                elif self._last_error and self._last_error.startswith("⚠️ 全景"):
                    self._last_error = None
                self._last_frame_at = time.time()
                self._preview_source = "import" if self._batch_import_active else "manual"
                self._has_live_preview = True
                self._preview_version += 1
                self._frames.append(
                    FrameRecord(
                        index=self._processor.frame_count,
                        filename=path.name,
                        path=str(path),
                        received_at=self._last_frame_at,
                        process_time_sec=elapsed,
                        align_dx=dx,
                        align_dy=dy,
                        align_angle_deg=angle,
                    )
                )
            logger.info(
                "[%s] Frame #%d (%s) processed in %.2fs (align dx=%.1f, dy=%.1f, rot=%.2f°)",
                self._session_id,
                self._processor.frame_count,
                path.name,
                elapsed,
                dx,
                dy,
                angle,
            )
        except Exception as exc:
            logger.exception("Error processing frame %s: %s", path, exc)
            with self._lock:
                self._last_error = f"处理 {path.name} 失败: {exc}"

    def _finalize_session(self) -> Optional[SessionResult]:
        with self._lock:
            if self._processor is None or self._session_id is None or self._session_mode is None:
                self._finalize_event.clear()
                return None
            self._status = SessionStatus.FINALIZING
            session_id = self._session_id
            mode = self._session_mode
            started_at = self._session_started_at
            processor = self._processor
            frames = list(self._frames)
            align_used = self._aligner is not None

        t0 = time.perf_counter()
        result: Optional[SessionResult] = None
        try:
            final_rgb = processor.finalize()
            h, w = final_rgb.shape[:2]

            tiff_path, jpeg_path = save_dual_outputs(
                final_rgb,
                self.cfg.output_path,
                session_id,
                self.cfg.output,
                split_by_format=(self._export_layout == "split"),
            )

            # Refresh live preview only for manual/live shutter sessions so BatchLab imports never bleed into Manual preview
            if not self._batch_import_active:
                save_preview_jpeg(
                    final_rgb,
                    self._live_preview_path,
                    max_edge=self.cfg.pipeline.preview_max_edge,
                    cfg=self.cfg.output,
                )

            finished_at = time.time()
            total_sec = sum(f.process_time_sec for f in frames) + (time.perf_counter() - t0)
            result = SessionResult(
                session_id=session_id,
                mode=mode,
                frame_count=processor.frame_count,
                started_at=started_at,
                finished_at=finished_at,
                tiff_path=str(tiff_path) if tiff_path else None,
                jpeg_path=str(jpeg_path) if jpeg_path else None,
                preview_path=str(self._live_preview_path),
                width=w,
                height=h,
                total_process_sec=total_sec,
                align_enabled=align_used,
                frames=frames,
            )
            logger.info(
                "Finalized session %s (%d frames, %dx%d) in %.2fs -> TIFF=%s, JPEG=%s",
                session_id,
                processor.frame_count,
                w,
                h,
                time.perf_counter() - t0,
                tiff_path.name if tiff_path else "-",
                jpeg_path.name if jpeg_path else "-",
            )

            with self._lock:
                self._history.insert(0, result.to_dict())
                self._save_gallery()
                self._preview_version += 1
                self._status = SessionStatus.COMPLETED
                notes = list(getattr(processor, "warnings", []) or [])
                if notes:
                    self._last_error = " ".join(notes)
        except Exception as exc:
            logger.exception("Failed to finalize session %s: %s", session_id, exc)
            with self._lock:
                self._last_error = f"合成收尾失败: {exc}"
                self._status = SessionStatus.ERROR
        finally:
            if self.cfg.pipeline.cleanup_work_files:
                processor.cleanup()
                work_dir = self.cfg.work_path / session_id
                if work_dir.exists():
                    shutil.rmtree(work_dir, ignore_errors=True)
            with self._lock:
                self._processor = None
                self._aligner = None
                self._session_id = None
                self._session_mode = None
                self._frames = []
                self._last_frame_at = 0.0
                self._finalize_event.clear()

        return result

    def _discard_session(self) -> None:
        with self._lock:
            proc = self._processor
            sid = self._session_id
            self._processor = None
            self._aligner = None
            self._session_id = None
            self._session_mode = None
            self._frames = []
            self._last_frame_at = 0.0
            self._status = SessionStatus.IDLE
            self._has_live_preview = False
            self._preview_version += 1
            self._discard_event.clear()
            # Drain any pending queued frames for the discarded session
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break

        if proc is not None:
            proc.cleanup()
        if sid:
            shutil.rmtree(self.cfg.work_path / sid, ignore_errors=True)
            logger.info("Discarded session %s", sid)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._discard_event.is_set():
                self._discard_session()
                continue

            try:
                frame_path = self._queue.get(timeout=0.25)
                self._process_single_frame(frame_path)
                self._queue.task_done()
                continue
            except queue.Empty:
                pass

            # Queue is empty: check manual finalize or idle timeout
            should_finalize = False
            with self._lock:
                if self._processor is not None:
                    if self._finalize_event.is_set():
                        should_finalize = True
                    elif (
                        self._idle_timeout_sec > 0
                        and self._last_frame_at > 0
                        and (time.time() - self._last_frame_at) >= self._idle_timeout_sec
                    ):
                        logger.info(
                            "Idle timeout (%.1fs) reached for %s — auto-finalizing!",
                            self._idle_timeout_sec,
                            self._session_id,
                        )
                        should_finalize = True

            if should_finalize:
                self._finalize_session()

    def scan_local_folder(self, folder_path: str, recursive: bool = False) -> dict:
        """
        Scan a local directory for supported photos (zero-copy — handles tens of GB!).
        Returns count, total size in GB, and memory/disk safety hints.
        """
        p = Path(folder_path.strip()).expanduser()
        if not folder_path.strip() or not p.exists() or not p.is_dir():
            return {"ok": False, "error": f"目录不存在或无法访问: {folder_path}"}

        iterator = p.rglob("*") if recursive else p.iterdir()
        files = sorted(
            (f for f in iterator if f.is_file() and is_supported_image(f)),
            key=lambda x: x.name,
        )
        total_bytes = 0
        file_items: List[dict] = []
        for f in files:
            sz = 0
            try:
                sz = f.stat().st_size
                total_bytes += sz
            except OSError:
                pass
            file_items.append({
                "path": str(f.resolve()),
                "name": f.name,
                "ext": f.suffix.lstrip(".").upper(),
                "size_mb": round(sz / (1024 ** 2), 1),
            })
        total_gb = round(total_bytes / (1024 ** 3), 2)
        total_mb = round(total_bytes / (1024 ** 2), 1)
        est_minutes = round(len(files) * 0.75 / 60.0, 1)

        warnings: List[str] = []
        if len(files) > 40:
            est_disk_gb = round(len(files) * 0.145, 1)
            warnings.append(
                f"共 {len(files)} 张（{total_gb} GB）：均值(Mean)/星轨(Max)/二次曝光为 O(1) 恒定内存，可放心直接处理；"
                f"若选 中位数(Median) 或 HDR 会产生约 {est_disk_gb} GB 临时磁盘缓存（一般只需 3–15 张）。"
            )

        return {
            "ok": True,
            "folder": str(p.resolve()),
            "count": len(files),
            "total_bytes": total_bytes,
            "total_mb": total_mb,
            "total_gb": total_gb,
            "est_minutes": est_minutes,
            "sample_names": [f.name for f in files[:6]],
            "files": file_items,
            "warnings": warnings,
        }

    def start_local_folder_import(
        self,
        folder_path: str,
        mode: StackMode,
        align_enabled: bool,
        double_blend_mode: str = "screen",
        panorama_projection: str = "auto",
        recursive: bool = False,
        selected_files: Optional[List[str]] = None,
        sort_order: str = "name",
    ) -> Tuple[bool, str, dict]:
        """
        Zero-copy streaming batch import of a local folder or cherry-picked file list.
        Enqueues all selected files directly into the background worker and auto-finalizes when done.
        """
        with self._lock:
            if self._processor is not None or not self._queue.empty() or self._batch_import_active:
                return False, "当前已有未完成的拍摄或导入任务，请先完成或丢弃后再导入", {}

        if selected_files:
            files: List[Path] = []
            seen = set()
            for raw_p in selected_files:
                fp = Path(str(raw_p).strip()).expanduser()
                if fp.exists() and fp.is_file() and is_supported_image(fp):
                    rp = fp.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        files.append(rp)
            if sort_order != "picked":
                files.sort(key=lambda x: x.name)
            p = files[0].parent if files else Path(folder_path.strip() or ".")
            if not files:
                return False, "所选照片列表中没有找到有效的图像文件", {}
        else:
            p = Path(folder_path.strip()).expanduser()
            if not folder_path.strip() or not p.exists() or not p.is_dir():
                return False, f"目录不存在: {folder_path}", {}
            iterator = p.rglob("*") if recursive else p.iterdir()
            files = sorted(
                (f.resolve() for f in iterator if f.is_file() and is_supported_image(f)),
                key=lambda x: x.name,
            )
            if not files:
                return False, "该目录下没有找到支持的图像文件（.ARW / .DNG / .JPG / .TIFF / .PNG）", {}

        orig_timeout = self._idle_timeout_sec
        with self._lock:
            self._mode = mode
            self._align_enabled = bool(align_enabled)
            if double_blend_mode in VALID_BLEND_MODES:
                self._double_blend_mode = double_blend_mode
            if panorama_projection in PANORAMA_PROJECTIONS:
                self._panorama_projection = panorama_projection
            self._idle_timeout_sec = 0.0
            self._batch_import_active = True
            self._batch_import_total = len(files)

        for f in files:
            self._queue.put(f)

        def _watch_finish() -> None:
            try:
                self._queue.join()
                if not self._stop_event.is_set() and not self._discard_event.is_set():
                    self.request_finalize()
                    self.wait_until_idle(timeout_sec=3600.0)
            finally:
                with self._lock:
                    self._batch_import_active = False
                    self._batch_import_total = 0
                    self._idle_timeout_sec = orig_timeout

        threading.Thread(target=_watch_finish, name="BatchImportWatcher", daemon=True).start()
        logger.info("Started zero-copy batch import: %d files from %s (mode=%s)", len(files), p, mode.value)
        return True, f"已零拷贝导入 {len(files)} 张照片，正在后台流式合成...", {"count": len(files)}

    # ------------------------------------------------------------------
    # Synchronous batch helper (CLI `process` subcommand)
    # ------------------------------------------------------------------
    def process_batch_sync(
        self,
        image_paths: List[Path],
        mode: Optional[StackMode] = None,
        align_enabled: Optional[bool] = None,
    ) -> SessionResult:
        """Process a list of files synchronously without starting background threads."""
        if mode is not None:
            self.set_mode(mode)
        if align_enabled is not None:
            self.set_align_enabled(align_enabled)

        for p in image_paths:
            self._process_single_frame(p)
        res = self._finalize_session()
        if res is None:
            raise RuntimeError(self._last_error or "No frames were processed.")
        return res
