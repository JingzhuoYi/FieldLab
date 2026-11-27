from __future__ import annotations

import shutil
from pathlib import Path
from typing import List, Optional

import cv2
import numpy as np

from .base import StreamingProcessor


class HDRFusionProcessor(StreamingProcessor):
    """
    Physical Linear-Radiance HDR Merge + Smooth Natural Tone Mapping (大光比 HDR 合成).

    Why Physical Linear Radiance instead of naive Laplacian-pyramid Mertens?
    1. **Strictly Zero Halos**: Multi-scale pyramid blending bleeds dark-frame weights
       across bright lamp / sun boundaries, producing ugly dark rings around point light
       sources. Physical irradiance merging followed by a monotonic filmic/Reinhard curve
       is 100% halo-free by construction.
    2. **Ultra-Low Shadow Noise**: Automatically prefers brighter (+2/+3EV) brackets in
       shadows (higher SNR!) and darker (-2/-3EV) brackets in clipped highlights.
    3. **O(1) Peak RAM**: Stores aligned frames as lossless uint16 on disk during capture,
       merges one frame at a time into a single float32 radiance canvas on `finalize()`.
    """

    def __init__(
        self,
        work_dir: Path,
        gamma: float = 2.2,
        key_value: float = 0.20,
        preview_max_edge: int = 960,
    ):
        super().__init__(work_dir)
        self.gamma = float(gamma)
        self.key_value = float(key_value)
        self.preview_max_edge = preview_max_edge

        self._frame_files: List[Path] = []
        self._proxy_frames: List[np.ndarray] = []

    def _estimate_relative_gains(self, proxy_frames: List[np.ndarray]) -> List[float]:
        """
        Estimate relative linear exposure ratios directly from well-exposed pixels
        (no EXIF dependency — works seamlessly on .ARW, .TIFF, .JPG, and synthetic inputs).
        """
        lin_proxies = [np.power(np.clip(f, 0.0, 1.0), self.gamma) for f in proxy_frames]
        means = [float(np.mean(lp)) for lp in lin_proxies]
        # Pick the median-brightness bracket as EV=0 reference
        ref_idx = int(np.argsort(means)[len(means) // 2])
        ref_l = lin_proxies[ref_idx]

        gains: List[float] = []
        for idx, lp in enumerate(lin_proxies):
            if idx == ref_idx:
                gains.append(1.0)
                continue
            mask = (ref_l > 0.015) & (ref_l < 0.72) & (lp > 0.015) & (lp < 0.72)
            if int(np.sum(mask)) > 400:
                ratio = float(np.median(lp[mask] / (ref_l[mask] + 1e-6)))
            else:
                ratio = float(np.mean(lp) / (np.mean(ref_l) + 1e-6))
            gains.append(max(ratio, 1e-3))
        return gains

    @staticmethod
    def _pixel_weight(rgb_srgb: np.ndarray, gain: float) -> np.ndarray:
        """
        Smooth physical reliability weight:
        - Drops smoothly to 0 near sensor highlight clipping (max_channel > 0.94)
        - Down-weights noisy deep shadows (< 0.06)
        - Scales by `gain ** 0.75` so brighter non-clipped frames dominate shadow SNR
        """
        max_c = np.max(rgb_srgb, axis=2)
        lum = 0.2126 * rgb_srgb[..., 0] + 0.7152 * rgb_srgb[..., 1] + 0.0722 * rgb_srgb[..., 2]
        w_hi = np.clip((0.94 - max_c) / 0.14, 0.0, 1.0)
        w_lo = np.clip((lum - 0.005) / 0.06, 0.02, 1.0)
        return ((w_hi * w_hi) * w_lo * (gain ** 0.75) + 1e-6).astype(np.float32)

    def _tone_map_radiance(self, rad: np.ndarray) -> np.ndarray:
        """Natural photographic luminance-preserving tone mapping (zero halo, zero color shift)."""
        lum_r = (0.2126 * rad[..., 0] + 0.7152 * rad[..., 1] + 0.0722 * rad[..., 2] + 1e-6).astype(
            np.float32
        )

        # Anchor exposure using scene log-average luminance (classic photographic key)
        sample = lum_r[::4, ::4]
        log_avg = float(np.exp(np.mean(np.log(sample + 1e-4))))
        scale = self.key_value / max(log_avg, 1e-3)
        rad_s = rad * scale
        lum_s = lum_r * scale

        # Smooth monotonic Reinhard shoulder: retains lamp/sun highlights without dark rings
        l_max = max(float(np.percentile(lum_s[::4, ::4], 99.98)), 4.0)
        norm_factor = l_max / (1.0 + l_max)
        lum_tm = (lum_s / (1.0 + lum_s)) / norm_factor

        ratio = lum_tm / (lum_s + 1e-6)
        rgb_lin = np.clip(rad_s * ratio[..., None], 0.0, 1.0)
        return np.power(rgb_lin, 1.0 / self.gamma).astype(np.float32)

    def _merge_in_memory(self, frames: List[np.ndarray]) -> np.ndarray:
        if len(frames) == 1:
            return np.clip(frames[0], 0.0, 1.0)

        gains = self._estimate_relative_gains(frames)
        num = np.zeros_like(frames[0], dtype=np.float32)
        den = np.zeros(frames[0].shape[:2], dtype=np.float32)

        for rgb_srgb, g in zip(frames, gains):
            lin = np.power(np.clip(rgb_srgb, 0.0, 1.0), self.gamma)
            w = self._pixel_weight(rgb_srgb, g)
            num += (lin / np.float32(g)) * w[..., None]
            den += w

        rad = num / den[..., None]
        return self._tone_map_radiance(rad)

    def add_frame(self, rgb_float: np.ndarray) -> None:
        self._count += 1
        if self._shape is None:
            self._shape = rgb_float.shape

        # 1. Persist lossless 16-bit aligned frame to disk (keeps RAM O(1) on Raspberry Pi)
        frame_path = self.work_dir / f"hdr_frame_{self._count:04d}.u16"
        u16 = np.clip(np.rint(rgb_float * 65535.0), 0, 65535).astype(np.uint16)
        u16.tofile(str(frame_path))
        self._frame_files.append(frame_path)

        # 2. Keep compact proxy in RAM for instant live preview & EV ratio estimation
        h, w = rgb_float.shape[:2]
        scale = min(1.0, float(self.preview_max_edge) / float(max(h, w)))
        if scale < 1.0:
            proxy = cv2.resize(
                rgb_float,
                (max(1, int(w * scale)), max(1, int(h * scale))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            proxy = rgb_float.copy()
        self._proxy_frames.append(proxy.astype(np.float32))

    def get_live_preview(self) -> Optional[np.ndarray]:
        if not self._proxy_frames:
            return None
        return self._merge_in_memory(self._proxy_frames)

    def finalize(self) -> np.ndarray:
        if not self._frame_files or self._shape is None:
            raise RuntimeError("No frames added to HDRFusionProcessor.")

        h, w, c = self._shape
        if len(self._frame_files) == 1:
            mm = np.memmap(str(self._frame_files[0]), dtype=np.uint16, mode="r", shape=(h, w, c))
            out = mm.astype(np.float32) * (1.0 / 65535.0)
            del mm
            return np.clip(out, 0.0, 1.0)

        gains = self._estimate_relative_gains(self._proxy_frames)
        num = np.zeros((h, w, c), dtype=np.float32)
        den = np.zeros((h, w), dtype=np.float32)

        for f_path, g in zip(self._frame_files, gains):
            mm = np.memmap(str(f_path), dtype=np.uint16, mode="r", shape=(h, w, c))
            try:
                rgb_srgb = mm.astype(np.float32) * (1.0 / 65535.0)
            finally:
                del mm
            lin = np.power(np.clip(rgb_srgb, 0.0, 1.0), self.gamma)
            w_map = self._pixel_weight(rgb_srgb, g)
            num += (lin / np.float32(g)) * w_map[..., None]
            den += w_map

        rad = num / den[..., None]
        return self._tone_map_radiance(rad)

    def cleanup(self) -> None:
        self._proxy_frames.clear()
        for p in self._frame_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self._frame_files.clear()
        if self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)
