from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import tifffile
from PIL import Image

from fieldlab.camera.autopilot import analyze_exposure
from fieldlab.camera.camera_control import (
    parse_gphoto_config_output,
    parse_shutter_seconds,
    pick_closest_ev_comp,
    pick_closest_fnumber,
    pick_closest_iso,
    pick_closest_shutter,
)
from fieldlab.core.config import AppConfig
from fieldlab.core.io_image import fit_aspect_cover, save_jpeg_robust
from fieldlab.core.models import StackMode
from fieldlab.core.pipeline import StreamingPipeline
from fieldlab.camera.simulator import CameraSimulator, generate_synthetic_frames
from fieldlab.sources import FolderWatcherSource
from fieldlab.web import FieldLabWebServer


def _make_temp_config(root: Path, port: int = 0) -> AppConfig:
    cfg = AppConfig(base_dir=root)
    cfg.paths.incoming_dir = str(root / "incoming")
    cfg.paths.output_dir = str(root / "output")
    cfg.paths.work_dir = str(root / "work")
    cfg.pipeline.idle_timeout_sec = 0.0  # manual finalize in unit tests for determinism
    cfg.web.port = port
    cfg.ensure_dirs()
    return cfg


def _save_frames_as_tiff(frames: list[np.ndarray], folder: Path, prefix: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i, rgb in enumerate(frames, start=1):
        p = folder / f"{prefix}_{i:02d}.tiff"
        u16 = np.clip(np.rint(rgb * 65535.0), 0, 65535).astype(np.uint16)
        tifffile.imwrite(str(p), u16, photometric="rgb")
        paths.append(p)
    return paths


class TestFieldLabEndToEnd(unittest.TestCase):
    def test_mean_stack_noise_reduction_and_dual_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(StackMode.MEAN, num_frames=8, width=600, height=400, with_jitter=True)
            paths = _save_frames_as_tiff(frames, root / "src", "mean")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.MEAN, align_enabled=True)

            self.assertEqual(res.frame_count, 8)
            self.assertIsNotNone(res.tiff_path)
            self.assertIsNotNone(res.jpeg_path)

            # Verify 16-bit lossless RGB TIFF
            tiff_arr = tifffile.imread(res.tiff_path)
            self.assertEqual(tiff_arr.dtype, np.uint16)
            self.assertEqual(tiff_arr.shape, (400, 600, 3))

            # Verify ready-to-share JPEG
            with Image.open(res.jpeg_path) as jpg_img:
                self.assertEqual(jpg_img.size, (600, 400))
                self.assertEqual(jpg_img.mode, "RGB")

            # Verify noise reduction on calm mountain patch compared to single noisy frame
            out_f = tiff_arr.astype(np.float32) / 65535.0
            single_std = float(np.std(frames[0][230:260, 150:220] - frames[0][230:260, 150:220].mean(axis=(0, 1))))
            stacked_std = float(np.std(out_f[230:260, 150:220] - out_f[230:260, 150:220].mean(axis=(0, 1))))
            self.assertLess(stacked_std, single_std * 0.65, "Mean stack should strongly reduce noise")

    def test_max_stack_star_trails_grow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(StackMode.MAX, num_frames=8, width=600, height=400, with_jitter=False)
            paths = _save_frames_as_tiff(frames, root / "src", "max")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.MAX, align_enabled=False)

            out_f = tifffile.imread(res.tiff_path).astype(np.float32) / 65535.0
            single_bright = int(np.sum(frames[0][:190] > 0.45))
            stacked_bright = int(np.sum(out_f[:190] > 0.45))
            self.assertGreater(stacked_bright, single_bright * 4, "Max stack should accumulate growing star trails")

    def test_median_stack_removes_tourists_and_cleans_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(StackMode.MEDIAN, num_frames=7, width=600, height=400, with_jitter=True)
            paths = _save_frames_as_tiff(frames, root / "src", "median")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.MEDIAN, align_enabled=True)

            out_f = tifffile.imread(res.tiff_path).astype(np.float32) / 65535.0
            # On the boardwalk (y=310..360), bright red/green/yellow tourist pixels have high saturation (>0.45)
            single_vivid = int(np.sum((frames[0][300:365].max(axis=2) - frames[0][300:365].min(axis=2)) > 0.45))
            median_vivid = int(np.sum((out_f[300:365].max(axis=2) - out_f[300:365].min(axis=2)) > 0.45))
            self.assertGreater(single_vivid, 500)
            self.assertLess(median_vivid, single_vivid * 0.05, "Median stack should erase moving tourists")

            # Verify temporary work files were cleaned up
            remaining_work = list(cfg.work_path.rglob("*"))
            self.assertEqual(remaining_work, [], "Median temp cache files should be cleaned up after finalize")

    def test_hdr_fusion_recovers_highlights_and_shadows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(StackMode.HDR, num_frames=3, width=600, height=400, with_jitter=True)
            paths = _save_frames_as_tiff(frames, root / "src", "hdr")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.HDR, align_enabled=True)

            out_f = tifffile.imread(res.tiff_path).astype(np.float32) / 65535.0
            # Frame 0 is -2EV (very dark foreground); Frame 2 is +2EV (blown-out sky)
            dark_fg_mean = float(frames[0][300:380, 100:500].mean())
            hdr_fg_mean = float(out_f[300:380, 100:500].mean())
            self.assertGreater(hdr_fg_mean, dark_fg_mean * 1.3, "HDR should lift crushed shadow foreground")

            over_sky_clipped = float(np.mean(frames[2][80:180, 220:380] > 0.98))
            hdr_sky_clipped = float(np.mean(out_f[80:180, 220:380] > 0.98))
            self.assertLess(hdr_sky_clipped, over_sky_clipped * 0.5, "HDR should recover blown-out sunset highlights")

    def test_double_exposure_and_gallery_rename_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)

            # Frame A: dark silhouette left half, bright right half; Frame B: warm orange texture
            a = np.zeros((240, 360, 3), dtype=np.float32)
            a[:, 180:] = 0.6
            b = np.full((240, 360, 3), [0.8, 0.4, 0.2], dtype=np.float32)
            paths = _save_frames_as_tiff([a, b], root / "src", "dbl")

            pipeline = StreamingPipeline(cfg)
            pipeline.set_mode(StackMode.DOUBLE)
            # Switching to DOUBLE should auto-disable align by default
            self.assertFalse(pipeline.get_status()["align_enabled"])
            pipeline.set_double_blend_mode("screen")
            res = pipeline.process_batch_sync(paths, mode=StackMode.DOUBLE)

            out_f = tifffile.imread(res.tiff_path).astype(np.float32) / 65535.0
            # Screen on dark left half (0) + [0.8,0.4,0.2] => [0.8,0.4,0.2]
            np.testing.assert_allclose(out_f[100, 50], [0.8, 0.4, 0.2], atol=0.01)
            # Screen on right half (0.6) + [0.8,0.4,0.2] => 1 - 0.4*(1-B) = [0.92, 0.76, 0.68]
            np.testing.assert_allclose(out_f[100, 250], [0.92, 0.76, 0.68], atol=0.01)

            # Test gallery rename (with Chinese name) syncs local files!
            ok, msg, updated = pipeline.rename_gallery_item(res.session_id, "海边二次曝光_01")
            self.assertTrue(ok, msg)
            self.assertEqual(updated["session_id"], "海边二次曝光_01")
            self.assertFalse(Path(res.tiff_path).exists())
            self.assertFalse(Path(res.jpeg_path).exists())
            self.assertTrue(Path(updated["tiff_path"]).exists())
            self.assertTrue(Path(updated["jpeg_path"]).exists())

            # Test gallery delete removes both local files and gallery entry!
            ok_del, msg_del = pipeline.delete_gallery_item("海边二次曝光_01")
            self.assertTrue(ok_del, msg_del)
            self.assertFalse(Path(updated["tiff_path"]).exists())
            self.assertFalse(Path(updated["jpeg_path"]).exists())
            self.assertEqual(pipeline.get_status()["gallery"], [])

    def test_autopilot_exposure_analysis_and_camera_math(self) -> None:
        # 1. Underexposed dark frame -> positive EV delta
        dark = np.full((200, 300, 3), 0.12, dtype=np.float32)
        m_dark = analyze_exposure(dark)
        self.assertEqual(m_dark["verdict"], "underexposed")
        self.assertGreater(m_dark["suggested_ev_delta"], 0.5)

        # 2. Overexposed bright frame -> negative EV delta
        bright = np.full((200, 300, 3), 0.99, dtype=np.float32)
        m_bright = analyze_exposure(bright)
        self.assertEqual(m_bright["verdict"], "overexposed")
        self.assertLess(m_bright["suggested_ev_delta"], -0.5)

        # 3. High-contrast frame -> recommends HDR brackets
        hc = np.zeros((200, 300, 3), dtype=np.float32)
        hc[:100, :] = 0.99
        hc[100:, :] = 0.01
        m_hc = analyze_exposure(hc)
        self.assertEqual(m_hc["verdict"], "high_contrast")
        self.assertEqual(m_hc["hdr_recommendation"]["frames"], 5)

        # 4. Shutter speed & EV compensation helpers
        self.assertAlmostEqual(parse_shutter_seconds("1/250"), 1.0 / 250.0)
        shutter_choices = ["1/1000", "1/500", "1/250", "1/125", "1/60", "1/30", "1/15"]
        self.assertEqual(pick_closest_shutter("1/125", shutter_choices, +2.0), "1/30")
        self.assertEqual(pick_closest_shutter("1/125", shutter_choices, -2.0), "1/500")
        ev_choices = ["-2.0", "-1.0", "0.0", "+1.0", "+2.0"]
        self.assertEqual(pick_closest_ev_comp("0.0", ev_choices, -2.0), "-2.0")

        sample_cfg = """Label: Shutter Speed
Readonly: 0
Type: RADIO
Current: 1/125
Choice: 0 1/250
Choice: 1 1/125
Choice: 2 1/60
"""
        parsed = parse_gphoto_config_output(sample_cfg)
        self.assertEqual(parsed["current"], "1/125")
        self.assertEqual(parsed["choices"], ["1/250", "1/125", "1/60"])

        # 5. ISO & Aperture EV shifting math
        iso_choices = ["Auto", "100", "200", "400", "800", "1600", "3200"]
        self.assertEqual(pick_closest_iso("200", iso_choices, +2.0), "800")
        self.assertEqual(pick_closest_iso("800", iso_choices, -1.0), "400")
        f_choices = ["1.8", "2.0", "2.8", "4.0", "5.6", "8.0", "11"]
        self.assertEqual(pick_closest_fnumber("4.0", f_choices, +1.0), "2.8")
        self.assertEqual(pick_closest_fnumber("4.0", f_choices, -1.0), "5.6")

    def test_mixed_orientation_double_exposure_no_squashing_and_folder_import(self) -> None:
        import cv2

        # Portrait frame (600h x 400w) with a centered white circle of radius 60
        portrait = np.zeros((600, 400, 3), dtype=np.float32)
        cv2.circle(portrait, (200, 300), 60, (1.0, 1.0, 1.0), -1)

        # Fit onto landscape target (400h x 600w): circle MUST stay circular (width == height)!
        fitted = fit_aspect_cover(portrait, target_h=400, target_w=600)
        self.assertEqual(fitted.shape, (400, 600, 3))
        ys, xs = np.where(fitted[..., 0] > 0.5)
        box_h = int(ys.max() - ys.min())
        box_w = int(xs.max() - xs.min())
        self.assertAlmostEqual(box_w / max(box_h, 1), 1.0, delta=0.05, msg="Portrait->Landscape must not squash circle")

        # Verify zero-copy local folder scan & batch import pipeline
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(StackMode.MEAN, num_frames=4, width=300, height=200, with_jitter=False)
            src_dir = root / "big_trip"
            _save_frames_as_tiff(frames, src_dir, "trip")

            pipeline = StreamingPipeline(cfg)
            scan = pipeline.scan_local_folder(str(src_dir))
            self.assertTrue(scan["ok"])
            self.assertEqual(scan["count"], 4)

            pipeline.start()
            try:
                ok, msg, _ = pipeline.start_local_folder_import(
                    str(src_dir), mode=StackMode.MEAN, align_enabled=False
                )
                self.assertTrue(ok, msg)
                deadline = time.time() + 15.0
                while time.time() < deadline:
                    if len(pipeline.get_status()["gallery"]) == 1:
                        break
                    time.sleep(0.15)
                self.assertEqual(len(pipeline.get_status()["gallery"]), 1)
                self.assertEqual(pipeline.get_status()["gallery"][0]["frame_count"], 4)
            finally:
                pipeline.stop(finalize_active=False)

    def test_streaming_folder_watcher_and_simulator_auto_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            cfg.pipeline.idle_timeout_sec = 1.2
            cfg.pipeline.default_mode = "hdr"

            pipeline = StreamingPipeline(cfg)
            watcher = FolderWatcherSource(cfg.incoming_path, on_frame=pipeline.enqueue_file, poll_interval=0.1)
            simulator = CameraSimulator(cfg.incoming_path)

            pipeline.start()
            watcher.start()
            try:
                started = simulator.run_async(mode=StackMode.HDR, num_frames=3, interval_sec=0.2)
                self.assertTrue(started)

                # Wait for auto-finalize via idle_timeout_sec (without manual finalize call!)
                deadline = time.time() + 15.0
                gallery = []
                while time.time() < deadline:
                    gallery = pipeline.get_status()["gallery"]
                    if len(gallery) == 1:
                        break
                    time.sleep(0.2)

                self.assertEqual(len(gallery), 1, "Pipeline should auto-finalize after idle timeout")
                entry = gallery[0]
                self.assertEqual(entry["frame_count"], 3)
                self.assertTrue(Path(entry["tiff_path"]).exists())
                self.assertTrue(Path(entry["jpeg_path"]).exists())
            finally:
                watcher.stop()
                pipeline.stop(finalize_active=False)

    def test_streaming_watcher_and_web_server_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root, port=18765)
            pipeline = StreamingPipeline(cfg)
            watcher = FolderWatcherSource(cfg.incoming_path, on_frame=pipeline.enqueue_file, poll_interval=0.1)
            simulator = CameraSimulator(cfg.incoming_path)
            web = FieldLabWebServer(cfg, pipeline, [watcher], simulator)

            pipeline.start()
            watcher.start()
            web.start()
            try:
                base = "http://127.0.0.1:18765"

                # 1. Check homepage loads with dual-tab <ul> nav, horizontal sliders, help/settings drawers, no simulator, no 不碰机身
                html = urllib.request.urlopen(f"{base}/", timeout=5).read().decode("utf-8")
                self.assertIn("FieldLab", html)
                self.assertIn('class="module-nav"', html)
                self.assertIn("AutoPilot", html)
                self.assertIn("sliderIso", html)
                self.assertIn("meterPrioritySelect", html)
                self.assertIn("helpToggleBtn", html)
                self.assertIn("settingsToggleBtn", html)
                self.assertIn("cameraModelSelect", html)
                self.assertIn("lensModelSelect", html)
                self.assertIn("doubleGrid", html)
                self.assertIn("panoProjGrid", html)
                self.assertIn("selectPanoProj", html)
                self.assertIn("sceneGrid", html)
                self.assertIn('data-mode="panorama"', html)
                self.assertIn("activateWithInkFill", html)
                self.assertNotIn("无相机演示模式", html)
                self.assertNotIn("不碰机身", html)
                self.assertNotIn("横竖混拍无忧", html)
                self.assertNotIn("本地几十 GB 照片批量导入", html)
                self.assertNotIn("4 套预设", html)
                self.assertNotIn("4 Presets", html)

                # 1b. Check LAN IP network API for mobile companion URL
                net_resp = json.loads(urllib.request.urlopen(f"{base}/api/network", timeout=5).read().decode("utf-8"))
                self.assertTrue(net_resp["ok"])
                self.assertEqual(net_resp["port"], 18765)
                self.assertFalse(net_resp["lan_enabled"])  # LAN access is opt-in
                self.assertEqual(net_resp["url"], "http://127.0.0.1:18765")

                # 2. Trigger HDR simulation via HTTP API
                req = urllib.request.Request(
                    f"{base}/api/simulate",
                    data=json.dumps({"mode": "hdr", "interval_sec": 0.15}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                sim_resp = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
                self.assertTrue(sim_resp["ok"])

                # 3. Wait for all 3 frames to be ingested & live preview generated
                deadline = time.time() + 20.0
                status = {}
                while time.time() < deadline:
                    status = json.loads(urllib.request.urlopen(f"{base}/api/status", timeout=5).read().decode("utf-8"))
                    if status["frame_count"] == 3 and status["queue_size"] == 0 and not status["simulator"]["running"]:
                        break
                    time.sleep(0.2)
                self.assertEqual(status["frame_count"], 3)
                self.assertTrue(status["has_live_preview"])

                # 4. Fetch live preview image
                preview_bytes = urllib.request.urlopen(f"{base}/preview/live.jpg", timeout=5).read()
                self.assertGreater(len(preview_bytes), 5000)

                # 5. Finalize via API and verify both downloads
                fin_req = urllib.request.Request(
                    f"{base}/api/finalize", data=b"{}", headers={"Content-Type": "application/json"}, method="POST"
                )
                urllib.request.urlopen(fin_req, timeout=5).read()
                self.assertTrue(pipeline.wait_until_idle(timeout_sec=15.0))

                final_status = json.loads(urllib.request.urlopen(f"{base}/api/status", timeout=5).read().decode("utf-8"))
                self.assertEqual(len(final_status["gallery"]), 1)
                entry = final_status["gallery"][0]
                jpg_name = Path(entry["jpeg_path"]).name
                tif_name = Path(entry["tiff_path"]).name

                jpg_data = urllib.request.urlopen(f"{base}/files/{jpg_name}", timeout=5).read()
                tif_data = urllib.request.urlopen(f"{base}/files/{tif_name}?download=1", timeout=5).read()
                self.assertGreater(len(jpg_data), 10000)
                self.assertGreater(len(tif_data), 50000)

                # 6. Verify autopilot presets are exposed (8 presets = 2 full rows of 4)
                self.assertGreaterEqual(len(final_status["autopilot"]["scenes"]), 8)

                # 7. Rename and delete via HTTP API
                ren_req = urllib.request.Request(
                    f"{base}/api/gallery/rename",
                    data=json.dumps({"session_id": entry["session_id"], "new_name": "日落测试HDR"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ren_resp = json.loads(urllib.request.urlopen(ren_req, timeout=5).read().decode("utf-8"))
                self.assertTrue(ren_resp["ok"])
                self.assertEqual(ren_resp["item"]["session_id"], "日落测试HDR")

                del_req = urllib.request.Request(
                    f"{base}/api/gallery/delete",
                    data=json.dumps({"session_id": "日落测试HDR"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                del_resp = json.loads(urllib.request.urlopen(del_req, timeout=5).read().decode("utf-8"))
                self.assertTrue(del_resp["ok"])

                after_del = json.loads(urllib.request.urlopen(f"{base}/api/status", timeout=5).read().decode("utf-8"))
                self.assertEqual(len(after_del["gallery"]), 0)
            finally:
                web.stop()
                watcher.stop()
                pipeline.stop(finalize_active=False)

    def test_panorama_stitch_wide_output_and_autocrop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(
                StackMode.PANORAMA, num_frames=3, width=720, height=480, with_jitter=True
            )
            paths = _save_frames_as_tiff(frames, root / "in_pano", "pano")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.PANORAMA, align_enabled=True)

            self.assertEqual(res.frame_count, 3)
            self.assertFalse(res.align_enabled, "Panorama mode must skip FrameAligner")
            self.assertTrue(res.tiff_path and Path(res.tiff_path).exists())
            self.assertTrue(res.jpeg_path and Path(res.jpeg_path).exists())

            # Output must be true wide panorama (significantly wider than one 720px frame)
            out16 = tifffile.imread(res.tiff_path)
            self.assertEqual(out16.dtype, np.uint16)
            h, w = out16.shape[:2]
            self.assertGreater(w, int(720 * 1.65), f"Panorama width {w} should be much wider than single 720px frame")
            self.assertGreater(h, int(480 * 0.70), f"Panorama height {h} unexpectedly over-cropped")

            # Verify outer corners are cleanly auto-cropped (no pure-black warp padding)
            corners = [out16[2, 2], out16[2, w - 3], out16[h - 3, 2], out16[h - 3, w - 3]]
            for c in corners:
                self.assertGreater(int(c.max()), 1500, "Detected uncropped black border in panorama corner")

            # Temporary work directory must be cleaned up
            self.assertEqual(list(cfg.work_path.iterdir()), [])

    def test_panorama_six_handheld_frames_all_connect(self) -> None:
        """Regression: a 6-shot handheld sweep (zoom/roll/vertical drift/exposure drift) must use ALL frames."""
        import cv2

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(
                StackMode.PANORAMA, num_frames=6, width=720, height=480, with_jitter=True
            )
            rng = np.random.default_rng(7)
            shaky = []
            for i, fr in enumerate(frames):
                h, w = fr.shape[:2]
                M = cv2.getRotationMatrix2D(
                    (w / 2, h / 2), float(rng.uniform(-1.5, 1.5)), float(rng.uniform(0.95, 1.06))
                )
                M[1, 2] += float(rng.uniform(-18, 18))
                shaky.append(cv2.warpAffine(fr, M, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101))
            paths = _save_frames_as_tiff(shaky, root / "in_pano6", "pano6")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.PANORAMA)
            self.assertEqual(res.frame_count, 6)
            self.assertIsNone(pipeline.get_status()["last_error"], "all 6 frames must connect (no warnings)")

            out16 = tifffile.imread(res.tiff_path)
            # 6 frames @ ~48% overlap => ~3.6x one frame width; old OpenCV path produced only ~4 frames
            self.assertGreater(out16.shape[1], int(720 * 3.0), f"width {out16.shape[1]} means frames were dropped")

    def test_panorama_unmatchable_frame_is_reported_not_silently_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            frames = generate_synthetic_frames(
                StackMode.PANORAMA, num_frames=3, width=720, height=480, with_jitter=False
            )
            noise = np.random.default_rng(3).uniform(0.0, 1.0, size=frames[0].shape).astype(np.float32)
            frames.insert(2, noise)  # a frame with no relation to its neighbours
            paths = _save_frames_as_tiff(frames, root / "in_pano_bad", "panobad")

            pipeline = StreamingPipeline(cfg)
            res = pipeline.process_batch_sync(paths, mode=StackMode.PANORAMA)
            err = pipeline.get_status()["last_error"] or ""
            self.assertIn("全景", err)
            self.assertIn("3", err)  # names the offending frame (#3)
            out16 = tifffile.imread(res.tiff_path)
            self.assertGreater(out16.shape[1], int(720 * 1.65), "remaining frames must still be stitched")

    def test_panorama_all_projections_and_live_switch(self) -> None:
        from fieldlab.processors.panorama import PANORAMA_PROJECTIONS, PanoramaProcessor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = generate_synthetic_frames(
                StackMode.PANORAMA, num_frames=3, width=600, height=400, with_jitter=False
            )
            proc = PanoramaProcessor(root / "work", projection="auto")
            for f in frames:
                proc.add_frame(f)

            for proj in PANORAMA_PROJECTIONS:
                proc.set_projection(proj)
                prev = proc.get_live_preview()
                self.assertIsNotNone(prev, f"preview missing for projection={proj}")
                self.assertGreater(prev.shape[1], prev.shape[0], f"preview should be wide for {proj}")
                self.assertEqual(proc.projection, proj)

            final = proc.finalize()
            self.assertEqual(final.ndim, 3)
            self.assertGreater(final.shape[1], 600)
            proc.cleanup()


class TestWebSecurityAndExport(unittest.TestCase):
    @staticmethod
    def _call(url, data=None, headers=None, method="GET"):
        import urllib.error
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def _start(self, root: Path, port: int, allow_lan: bool):
        cfg = _make_temp_config(root, port=port)
        cfg.web.allow_lan = allow_lan
        pipeline = StreamingPipeline(cfg)
        web = FieldLabWebServer(cfg, pipeline, [], CameraSimulator(cfg.incoming_path))
        pipeline.start()
        web.start()
        self.addCleanup(lambda: (web.stop(), pipeline.stop(finalize_active=False)))
        return cfg, pipeline, web

    def test_local_only_by_default_and_post_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, web = self._start(Path(tmp), 18771, allow_lan=False)
            self.assertEqual(web.bind_host, "127.0.0.1")
            self.assertIsNone(web.access_token)
            base = "http://127.0.0.1:18771"
            self.assertEqual(self._call(f"{base}/api/status")[0], 200)
            # Foreign Host header (DNS rebinding) is refused
            self.assertEqual(self._call(f"{base}/api/status", headers={"Host": "evil.example:18771"})[0], 403)
            # Non-JSON POST is refused
            self.assertEqual(self._call(f"{base}/api/finalize", data=b"{}", method="POST",
                                        headers={"Content-Type": "text/plain"})[0], 415)
            # Cross-site Origin is refused, same-origin is accepted
            js = {"Content-Type": "application/json"}
            self.assertEqual(self._call(f"{base}/api/mode", data=b'{"mode":"max"}', method="POST",
                                        headers={**js, "Origin": "http://evil.example"})[0], 403)
            self.assertEqual(self._call(f"{base}/api/mode", data=b'{"mode":"max"}', method="POST",
                                        headers={**js, "Origin": base})[0], 200)
            net = json.loads(self._call(f"{base}/api/network")[1])
            self.assertFalse(net["lan_enabled"])

    def test_lan_mode_requires_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, web = self._start(Path(tmp), 18772, allow_lan=True)
            self.assertEqual(web.bind_host, "0.0.0.0")
            tok = web.access_token
            self.assertTrue(tok and len(tok) >= 20)
            base = "http://127.0.0.1:18772"
            # Local browser on the same Mac still works without a token
            self.assertEqual(self._call(f"{base}/api/status")[0], 200)
            # A request addressed by LAN name (as a phone would) needs the token
            lan_host = {"Host": "192.168.1.50:18772"}
            self.assertEqual(self._call(f"{base}/api/status", headers=lan_host)[0], 401)
            self.assertEqual(self._call(f"{base}/api/status?token=wrong", headers=lan_host)[0], 401)
            status, _, hdrs = self._call(f"{base}/?token={tok}", headers=lan_host)
            self.assertEqual(status, 200)
            self.assertIn("fl_token=", hdrs.get("Set-Cookie", ""))
            self.assertEqual(self._call(f"{base}/api/status",
                                        headers={**lan_host, "Cookie": f"fl_token={tok}"})[0], 200)
            net = json.loads(self._call(f"{base}/api/network")[1])
            self.assertTrue(net["lan_enabled"])
            self.assertIn(f"token={tok}", net["url"])

    def test_switch_phone_access_at_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, web = self._start(Path(tmp), 18776, allow_lan=False)
            base = "http://127.0.0.1:18776"
            js = {"Content-Type": "application/json"}
            net = json.loads(self._call(f"{base}/api/network")[1])
            self.assertFalse(net["lan_enabled"])
            self.assertTrue(net["can_toggle"])

            def wait_for(state: bool) -> dict:
                for _ in range(50):
                    try:
                        n = json.loads(self._call(f"{base}/api/network")[1])
                        if n["lan_enabled"] is state:
                            return n
                    except Exception:
                        pass
                    time.sleep(0.1)
                self.fail(f"phone access did not switch to {state}")

            st, body, _ = self._call(f"{base}/api/lan/set", data=b'{"enabled": true}', method="POST", headers=js)
            self.assertEqual(st, 200)
            net = wait_for(True)
            self.assertEqual(web.bind_host, "0.0.0.0")
            tok = web.access_token
            self.assertTrue(tok and f"token={tok}" in net["url"])
            lan_host = {"Host": "192.168.1.50:18776"}
            self.assertEqual(self._call(f"{base}/api/status", headers=lan_host)[0], 401)
            phone = {**lan_host, "Cookie": f"fl_token={tok}"}
            self.assertEqual(self._call(f"{base}/api/status", headers=phone)[0], 200)
            # A paired phone can neither see nor use the switch
            self.assertFalse(json.loads(self._call(f"{base}/api/network", headers=phone)[1])["can_toggle"])
            self.assertEqual(self._call(f"{base}/api/lan/set", data=b'{"enabled": false}', method="POST",
                                        headers={**phone, **js})[0], 403)

            st, _, _ = self._call(f"{base}/api/lan/set", data=b'{"enabled": false}', method="POST", headers=js)
            self.assertEqual(st, 200)
            wait_for(False)
            self.assertEqual(web.bind_host, "127.0.0.1")
            self.assertEqual(self._call(f"{base}/api/status", headers=phone)[0], 403)
            # Turning it back on keeps the same token, so paired phones keep working
            self._call(f"{base}/api/lan/set", data=b'{"enabled": true}', method="POST", headers=js)
            wait_for(True)
            self.assertEqual(web.access_token, tok)

    def test_token_persists_resets_and_pairing_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, pipeline, web = self._start(root, 18774, allow_lan=True)
            tok1 = web.access_token
            token_file = root / ".fieldlab_lan_token"
            self.assertEqual(token_file.read_text().strip(), tok1)
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
            base = "http://127.0.0.1:18774"
            lan = {"Host": "192.168.1.50:18774"}

            # Pairing page + QR + icons + manifest
            pair = self._call(f"{base}/pair")
            self.assertEqual(pair[0], 200)
            self.assertIn("扫", pair[1].decode("utf-8"))
            qr = self._call(f"{base}/pair/qr.svg")
            self.assertEqual(qr[0], 200)
            self.assertTrue(qr[1].startswith(b"<svg"))
            for name in ("icon-192.png", "icon-512.png", "apple-touch-icon.png"):
                st, data, _ = self._call(f"{base}/icons/{name}")
                self.assertEqual(st, 200)
                self.assertTrue(data.startswith(b"\x89PNG"))
            m_local = json.loads(self._call(f"{base}/manifest.webmanifest")[1])
            self.assertEqual(m_local["start_url"], "/")
            self.assertEqual(m_local["display"], "standalone")
            m_phone = json.loads(self._call(f"{base}/manifest.webmanifest",
                                            headers={**lan, "Cookie": f"fl_token={tok1}"})[1])
            self.assertIn(tok1, m_phone["start_url"])
            # Unpaired phone gets a friendly page, not the app
            st, body, _ = self._call(f"{base}/", headers=lan)
            self.assertEqual(st, 401)
            self.assertIn("重新扫", body.decode("utf-8"))
            # Pairing cookie is long-lived
            _, _, hdrs = self._call(f"{base}/?token={tok1}", headers=lan)
            self.assertIn("Max-Age=", hdrs.get("Set-Cookie", ""))

            # Restart: same token (phone stays paired)
            web.stop()
            pipeline.stop(finalize_active=False)
            cfg2, _, web2 = self._start(root, 18775, allow_lan=True)
            self.assertEqual(web2.access_token, tok1)

            # Reset from the phone: new token, old one rejected, caller gets new cookie
            base2 = "http://127.0.0.1:18775"
            lan2 = {"Host": "192.168.1.50:18775"}
            st, body, hdrs = self._call(f"{base2}/api/lan/reset_token", data=b"{}", method="POST",
                                        headers={**lan2, "Content-Type": "application/json",
                                                 "Cookie": f"fl_token={tok1}"})
            self.assertEqual(st, 200)
            tok2 = web2.access_token
            self.assertNotEqual(tok1, tok2)
            self.assertIn(f"fl_token={tok2}", hdrs.get("Set-Cookie", ""))
            self.assertEqual(token_file.read_text().strip(), tok2)
            self.assertEqual(self._call(f"{base2}/api/status",
                                        headers={**lan2, "Cookie": f"fl_token={tok1}"})[0], 401)
            # An old shortcut URL token plus a current cookie still works
            self.assertEqual(self._call(f"{base2}/?token={tok1}",
                                        headers={**lan2, "Cookie": f"fl_token={tok2}"})[0], 200)

    def test_qr_encoder_decodes(self) -> None:
        import cv2
        from fieldlab.web.qr import QrCode
        det = cv2.QRCodeDetector()
        for text in ["http://192.168.1.50:8765/?token=abcdefghijklmnopqrstuvwx",
                     "http://My-MacBook-Pro.local:8765/?token=abcdefghijklmnopqrstuvwx" + "x" * 60]:
            q = QrCode(text.encode())
            img = np.where(np.array(q.modules), 0, 255).astype(np.uint8)
            img = np.pad(img, 4, constant_values=255)
            img = cv2.resize(img, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
            self.assertEqual(det.detectAndDecode(img)[0], text)

    def test_import_thumb_limited_to_scanned_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _, _ = self._start(root, 18773, allow_lan=False)
            base = "http://127.0.0.1:18773"
            photos = root / "trip"
            photos.mkdir()
            img = photos / "a.jpg"
            Image.fromarray(np.full((40, 60, 3), 128, dtype=np.uint8)).save(img)
            q = urllib.parse.quote(str(img))
            self.assertEqual(self._call(f"{base}/api/import/thumb?path={q}")[0], 403)
            self.assertEqual(self._call(f"{base}/api/import/info?path={q}")[0], 403)
            scan = self._call(f"{base}/api/import/scan", method="POST",
                              data=json.dumps({"folder": str(photos)}).encode("utf-8"),
                              headers={"Content-Type": "application/json"})
            self.assertEqual(scan[0], 200)
            self.assertEqual(self._call(f"{base}/api/import/thumb?path={q}")[0], 200)
            self.assertEqual(self._call(f"{base}/api/import/info?path={q}")[0], 200)
            # Traversal out of the scanned folder is still refused
            outside = urllib.parse.quote(str(photos / ".." / "incoming" / ".." / ".." / "x.jpg"))
            self.assertEqual(self._call(f"{base}/api/import/thumb?path={outside}")[0], 403)

    def test_export_dir_change_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_temp_config(root)
            pipeline = StreamingPipeline(cfg)
            ok, msg, extra = pipeline.set_export_config(str(root / "exports"), subfolder="day1")
            self.assertTrue(ok, msg)
            self.assertEqual(cfg.output_path, (root / "exports" / "day1").resolve())


class TestJpegFallback(unittest.TestCase):
    def test_noisy_image_still_saves_jpeg(self) -> None:
        from fieldlab.core.config import OutputConfig
        from fieldlab.core.io_image import save_dual_outputs
        rng = np.random.default_rng(0)
        noisy = rng.random((800, 1200, 3), dtype=np.float32)
        cfg = OutputConfig(save_tiff_16bit=False, jpeg_auto_levels=False, jpeg_sharpen=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            _, jpg = save_dual_outputs(noisy, Path(tmp), "noise", cfg)
            self.assertTrue(jpg and jpg.exists())
            self.assertGreater(jpg.stat().st_size, 800 * 1200)  # bigger than the progressive buffer
            with Image.open(jpg) as im:
                self.assertEqual(im.size, (1200, 800))
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["noise.jpg"])


class TestJpegExport(unittest.TestCase):
    def test_progressive_failure_falls_back_to_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "x.jpg"
            img = Image.fromarray(np.zeros((20, 30, 3), np.uint8))
            real_save = Image.Image.save
            calls = []

            def flaky_save(self_img, fp, format=None, **params):
                calls.append(params)
                if params.get("progressive"):
                    raise OSError("broken data stream when writing image file")
                return real_save(self_img, fp, format=format, **params)

            from unittest import mock
            with mock.patch.object(Image.Image, "save", flaky_save):
                save_jpeg_robust(img, out, quality=90)
            self.assertEqual(len(calls), 2)
            self.assertTrue(out.exists())
            with Image.open(out) as reopened:
                self.assertEqual(reopened.size, (30, 20))


if __name__ == "__main__":
    unittest.main()
