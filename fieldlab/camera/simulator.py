from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

import cv2
import numpy as np
import tifffile

from ..core.models import StackMode

logger = logging.getLogger(__name__)


def _apply_tripod_jitter(img: np.ndarray, dx: float, dy: float, angle_deg: float = 0.0) -> np.ndarray:
    h, w = img.shape[:2]
    center = (w / 2.0, h / 2.0)
    M = cv2.getRotationMatrix2D(center, angle_deg, 1.0)
    M[0, 2] += dx
    M[1, 2] += dy
    return cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)


def _base_mountain_scene(h: int, w: int, night: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """Generate a synthetic scenic mountain + lake backdrop and mountain mask."""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    yn = yy / float(h)
    xn = xx / float(w)

    img = np.zeros((h, w, 3), dtype=np.float32)

    if night:
        # Deep twilight/night sky gradient
        img[..., 0] = 0.02 + 0.04 * (1.0 - yn)
        img[..., 1] = 0.04 + 0.07 * (1.0 - yn)
        img[..., 2] = 0.11 + 0.16 * (1.0 - yn)
    else:
        # Warm golden-hour sky gradient
        horizon = np.exp(-((yn - 0.56) / 0.24) ** 2)
        img[..., 0] = 0.18 + 0.70 * horizon
        img[..., 1] = 0.26 + 0.36 * horizon
        img[..., 2] = 0.52 - 0.20 * horizon + 0.15 * (1.0 - yn)

    # Distant jagged mountain ridge profile
    ridge_y = (
        0.52
        - 0.14 * np.exp(-((xn - 0.28) / 0.13) ** 2)
        - 0.19 * np.exp(-((xn - 0.65) / 0.16) ** 2)
        - 0.06 * np.sin(xn * 23.0) * 0.35
        - 0.03 * np.cos(xn * 47.0) * 0.25
    )
    mountain_mask = (yn >= ridge_y) & (yn < 0.68)

    if night:
        img[mountain_mask] = np.array([0.02, 0.03, 0.05], dtype=np.float32)
    else:
        # Mountain slope shading
        slope = np.clip((yn - ridge_y) / 0.20, 0.0, 1.0)
        img[..., 0] = np.where(mountain_mask, 0.09 + 0.08 * slope, img[..., 0])
        img[..., 1] = np.where(mountain_mask, 0.11 + 0.09 * slope, img[..., 1])
        img[..., 2] = np.where(mountain_mask, 0.16 + 0.08 * slope, img[..., 2])

    # Foreground water / lake below y = 0.68
    water_mask = yn >= 0.68
    if night:
        img[..., 0] = np.where(water_mask, 0.02, img[..., 0])
        img[..., 1] = np.where(water_mask, 0.04, img[..., 1])
        img[..., 2] = np.where(water_mask, 0.09, img[..., 2])
    else:
        water_grad = np.clip((yn - 0.68) / 0.32, 0.0, 1.0)
        img[..., 0] = np.where(water_mask, 0.24 * (1.0 - 0.5 * water_grad), img[..., 0])
        img[..., 1] = np.where(water_mask, 0.28 * (1.0 - 0.4 * water_grad), img[..., 1])
        img[..., 2] = np.where(water_mask, 0.38 * (1.0 - 0.3 * water_grad), img[..., 2])

    return img, water_mask


def generate_synthetic_frames(
    mode: StackMode,
    num_frames: Optional[int] = None,
    width: int = 1200,
    height: int = 800,
    with_jitter: bool = True,
) -> List[np.ndarray]:
    """
    Generate realistic float32 RGB synthetic landscape test frames for each synthesis mode.
    Includes subtle tripod vibration (`with_jitter=True`) so alignment is genuinely tested!
    """
    rng = np.random.default_rng(42)
    frames: List[np.ndarray] = []

    if mode == StackMode.MEAN:
        count = num_frames or 8
        base, water_mask = _base_mountain_scene(height, width, night=False)
        yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)

        for i in range(count):
            frame = base.copy()
            # Drifting clouds across sky
            shift_x = i * 26.0
            cloud = (
                np.exp(-(((xx - (width * 0.25 + shift_x)) / 130.0) ** 2 + ((yy - height * 0.20) / 28.0) ** 2))
                + 0.8 * np.exp(-(((xx - (width * 0.58 + shift_x * 0.8)) / 160.0) ** 2 + ((yy - height * 0.28) / 24.0) ** 2))
            )
            frame += cloud[..., None] * np.array([0.32, 0.26, 0.22], dtype=np.float32)

            # Rippling water specular glints moving each frame
            ripple = 0.14 * np.sin(xx * 0.09 + i * 1.4) * np.cos(yy * 0.18 - i * 0.9)
            frame[..., 0] = np.where(water_mask, frame[..., 0] + ripple, frame[..., 0])
            frame[..., 1] = np.where(water_mask, frame[..., 1] + ripple, frame[..., 1])
            frame[..., 2] = np.where(water_mask, frame[..., 2] + ripple * 1.1, frame[..., 2])

            # High-ISO sensor noise (dramatically reduced by mean stacking)
            frame += rng.normal(0.0, 0.045, size=frame.shape).astype(np.float32)
            frame = np.clip(frame, 0.0, 1.0)

            if with_jitter and i > 0:
                frame = _apply_tripod_jitter(
                    frame,
                    dx=float(rng.uniform(-4.0, 4.0)),
                    dy=float(rng.uniform(-3.0, 3.0)),
                    angle_deg=float(rng.uniform(-0.25, 0.25)),
                )
            frames.append(frame)

    elif mode == StackMode.MAX:
        count = num_frames or 10
        base, _ = _base_mountain_scene(height, width, night=True)
        # Celestial pole in upper-left sky
        pole_x, pole_y = width * 0.35, height * 0.22
        num_stars = 140
        star_r = rng.uniform(35.0, width * 0.72, size=num_stars)
        star_theta0 = rng.uniform(0.0, 2.0 * math.pi, size=num_stars)
        star_colors = rng.uniform(0.65, 1.0, size=(num_stars, 3)).astype(np.float32)
        star_radii = rng.integers(1, 3, size=num_stars)

        for i in range(count):
            frame = base.copy()
            d_theta = i * 0.035  # Earth rotation per exposure
            for s in range(num_stars):
                ang = star_theta0[s] + d_theta
                sx = int(round(pole_x + star_r[s] * math.cos(ang)))
                sy = int(round(pole_y + star_r[s] * math.sin(ang)))
                if 2 <= sx < width - 2 and 2 <= sy < int(height * 0.50):
                    cv2.circle(
                        frame,
                        (sx, sy),
                        int(star_radii[s]),
                        tuple(float(v) for v in star_colors[s]),
                        thickness=-1,
                        lineType=cv2.LINE_AA,
                    )
            # Subtle night sky noise
            frame += rng.normal(0.0, 0.008, size=frame.shape).astype(np.float32)
            frames.append(np.clip(frame, 0.0, 1.0))

    elif mode == StackMode.MEDIAN:
        count = num_frames or 7
        base, _ = _base_mountain_scene(height, width, night=False)
        # Draw a scenic boardwalk along foreground y = 0.76..0.92
        cv2.rectangle(base, (0, int(height * 0.78)), (width, int(height * 0.90)), (0.38, 0.30, 0.24), -1)
        # Draw wooden fence posts (static landmark for alignment & sharpness)
        for px in range(40, width, 90):
            cv2.rectangle(
                base,
                (px, int(height * 0.72)),
                (px + 10, int(height * 0.84)),
                (0.24, 0.18, 0.14),
                -1,
            )

        tourist_colors = [
            (0.95, 0.15, 0.15),  # bright red jacket
            (0.15, 0.85, 0.25),  # bright green jacket
            (0.95, 0.85, 0.10),  # yellow jacket
            (0.15, 0.55, 0.98),  # bright blue jacket
        ]
        for i in range(count):
            frame = base.copy()
            # Place walking tourists at different horizontal positions in each frame
            for t_idx, color in enumerate(tourist_colors):
                tx = int((width * 0.10) + ((i * 155 + t_idx * 240) % int(width * 0.85)))
                ty = int(height * 0.75)
                # Body + head silhouette
                cv2.rectangle(frame, (tx - 16, ty), (tx + 16, ty + 78), color, -1)
                cv2.circle(frame, (tx, ty - 14), 13, (0.90, 0.76, 0.66), -1)
            frame += rng.normal(0.0, 0.012, size=frame.shape).astype(np.float32)
            frame = np.clip(frame, 0.0, 1.0)
            if with_jitter and i > 0:
                frame = _apply_tripod_jitter(
                    frame,
                    dx=float(rng.uniform(-3.0, 3.0)),
                    dy=float(rng.uniform(-2.0, 2.0)),
                )
            frames.append(frame)

    elif mode == StackMode.HDR:
        # True high dynamic range scene (linear radiance spanning > 12x ratio)
        count = num_frames or 3
        ev_stops = np.linspace(-2.0, 2.0, count)
        yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
        yn = yy / float(height)
        xn = xx / float(width)

        # Build high-dynamic-range linear radiance map (values from 0.02 up to 4.5!)
        radiance = np.zeros((height, width, 3), dtype=np.float32)
        # Bright sunset sky & glowing sun disc (radiance > 1.0 -> blows out at 0/+2EV)
        sun_dist = np.sqrt(((xn - 0.52) * 1.5) ** 2 + (yn - 0.34) ** 2)
        sun_glow = 3.6 * np.exp(-((sun_dist / 0.11) ** 2)) + 1.4 * np.exp(-((sun_dist / 0.36) ** 2))
        radiance[..., 0] = 0.45 + sun_glow * 1.15
        radiance[..., 1] = 0.25 + sun_glow * 0.78
        radiance[..., 2] = 0.32 + sun_glow * 0.40

        # Textured sky clouds visible in underexposed (-2EV) bracket
        cloud_tex = 0.45 * np.sin(xn * 22.0 + yn * 8.0) * np.exp(-((yn - 0.32) / 0.18) ** 2)
        radiance[..., 0] = np.maximum(0.05, radiance[..., 0] + cloud_tex * 0.6)
        radiance[..., 1] = np.maximum(0.05, radiance[..., 1] + cloud_tex * 0.35)

        # Dark shadowed foreground mountains & rocks (radiance ~ 0.03-0.09 -> needs +2EV bracket!)
        ridge_y = (
            0.54
            - 0.14 * np.exp(-((xn - 0.25) / 0.14) ** 2)
            - 0.16 * np.exp(-((xn - 0.78) / 0.16) ** 2)
        )
        fg_mask = yn >= ridge_y
        rock_tex = 0.5 + 0.5 * np.sin(xx * 0.07) * np.cos(yy * 0.09)
        radiance[..., 0] = np.where(fg_mask, 0.035 + 0.045 * rock_tex, radiance[..., 0])
        radiance[..., 1] = np.where(fg_mask, 0.045 + 0.050 * rock_tex, radiance[..., 1])
        radiance[..., 2] = np.where(fg_mask, 0.030 + 0.035 * rock_tex, radiance[..., 2])

        for idx, ev in enumerate(ev_stops):
            gain = float(2.0 ** ev)
            # Simulate camera sensor clipping at 1.0 and sRGB gamma encoding (1/2.2)
            exposed_lin = np.clip(radiance * gain, 0.0, 1.0)
            frame = np.power(exposed_lin, 1.0 / 2.2).astype(np.float32)
            if with_jitter and idx > 0:
                frame = _apply_tripod_jitter(
                    frame,
                    dx=float(rng.uniform(-4.0, 4.0)),
                    dy=float(rng.uniform(-3.0, 3.0)),
                )
            frames.append(frame)

    elif mode == StackMode.PANORAMA:
        # Wide richly textured panoramic landscape sliced into overlapping camera pans (~45% overlap)
        count = max(2, num_frames or 3)
        step_x = int(width * 0.52)
        total_w = width + step_x * (count - 1)
        pad_y = 40
        total_h = height + pad_y * 2

        canvas, water_mask = _base_mountain_scene(total_h, total_w, night=False)
        # Add crisp architectural/natural landmarks (trees, cabins, rock peaks, clouds) for rich SIFT keypoints
        for k in range(45):
            cx = int(rng.integers(30, total_w - 30))
            cy = int(rng.integers(int(total_h * 0.14), int(total_h * 0.88)))
            r = int(rng.integers(10, 32))
            col = tuple(float(x) for x in rng.uniform(0.15, 0.92, size=3))
            if k % 3 == 0:
                # Mountain pine / spire triangle
                pts = np.array([[cx, cy - r * 2], [cx - r, cy + r], [cx + r, cy + r]], dtype=np.int32)
                cv2.fillPoly(canvas, [pts], col)
            elif k % 3 == 1:
                # Textured boulder / cabin block
                cv2.rectangle(canvas, (cx - r, cy - r // 2), (cx + r, cy + r // 2), col, -1)
                cv2.rectangle(canvas, (cx - r // 2, cy - r // 4), (cx + r // 2, cy + r // 4), (0.95, 0.85, 0.60), 2)
            else:
                cv2.circle(canvas, (cx, cy), r, col, -1)
                cv2.circle(canvas, (cx, cy), max(3, r // 2), (0.95, 0.95, 0.95), 2)

        canvas = np.clip(canvas, 0.0, 1.0).astype(np.float32)
        for i in range(count):
            x0 = i * step_x
            dy = int(rng.integers(-12, 13)) if (with_jitter and i > 0) else 0
            y0 = pad_y + dy
            crop = canvas[y0 : y0 + height, x0 : x0 + width].copy()
            # Subtle realistic exposure variation across the sweep
            crop = np.clip(crop * float(1.0 + (i - count / 2.0) * 0.03), 0.0, 1.0)
            frames.append(crop)
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    return frames


class CameraSimulator:
    """
    Feeds synthetic frames into `incoming_dir` one-by-one at realistic A7M3 USB-C intervals,
    letting you test the entire real-time streaming pipeline & Web UI without a camera attached.
    """

    def __init__(self, incoming_dir: Path):
        self.incoming_dir = incoming_dir
        self._lock = threading.Lock()
        self._running = False
        self._progress = ""

    def status_dict(self) -> dict:
        with self._lock:
            return {"running": self._running, "progress": self._progress}

    def run_async(
        self,
        mode: StackMode,
        num_frames: Optional[int] = None,
        interval_sec: float = 0.8,
        on_complete: Optional[Callable[[], None]] = None,
    ) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._progress = f"正在准备 {mode.value} 模拟样片..."

        t = threading.Thread(
            target=self._run_worker,
            args=(mode, num_frames, interval_sec, on_complete),
            name="CameraSimulator",
            daemon=True,
        )
        t.start()
        return True

    def _run_worker(
        self,
        mode: StackMode,
        num_frames: Optional[int],
        interval_sec: float,
        on_complete: Optional[Callable[[], None]],
    ) -> None:
        try:
            self.incoming_dir.mkdir(parents=True, exist_ok=True)
            frames = generate_synthetic_frames(mode=mode, num_frames=num_frames)
            stamp = datetime.now().strftime("%H%M%S")
            total = len(frames)

            for i, rgb in enumerate(frames, start=1):
                with self._lock:
                    self._progress = f"模拟 A7M3 拍摄传输中 ({mode.value}): {i}/{total}"

                # Write atomically as 16-bit TIFF (mirrors decoded A7M3 16-bit precision)
                final_path = self.incoming_dir / f"sim_{mode.value}_{stamp}_{i:02d}.tiff"
                tmp_path = self.incoming_dir / f".sim_{mode.value}_{stamp}_{i:02d}.tiff.tmp"
                u16 = np.clip(np.rint(rgb * 65535.0), 0, 65535).astype(np.uint16)
                tifffile.imwrite(str(tmp_path), u16, photometric="rgb")
                os.replace(tmp_path, final_path)
                logger.info("Simulator emitted frame %d/%d -> %s", i, total, final_path.name)

                if i < total:
                    time.sleep(interval_sec)

            if on_complete is not None:
                on_complete()
        except Exception as exc:
            logger.exception("Simulator error: %s", exc)
        finally:
            with self._lock:
                self._running = False
                self._progress = ""
