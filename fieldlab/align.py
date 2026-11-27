from __future__ import annotations

import math
from typing import Optional, Tuple

import cv2
import numpy as np


class FrameAligner:
    """
    Fast, Pi-friendly frame aligner for landscape photography.

    - `exposure_invariant=True` (HDR brackets):
      Uses zero-mean log-luminance proxy (mathematically invariant to ±4EV exposure jumps).
    - Uses 2-stage coarse-to-fine alignment:
      1. Phase-correlation + `MOTION_EUCLIDEAN` (XY translation + roll rotation)
      2. Optional `MOTION_HOMOGRAPHY` refinement (corrects handheld pitch/yaw perspective
         distortion whenever it improves alignment correlation).
    """

    def __init__(
        self,
        exposure_invariant: bool = False,
        proxy_max_edge: int = 1400,
        use_homography: bool = True,
    ):
        self.exposure_invariant = exposure_invariant
        self.proxy_max_edge = proxy_max_edge
        self.use_homography = use_homography
        self._ref_gray_proxy: Optional[np.ndarray] = None
        self._ref_u8_proxy: Optional[np.ndarray] = None
        self._scale: float = 1.0
        self._hann: Optional[np.ndarray] = None

    def _to_proxy_gray(self, rgb_float: np.ndarray) -> Tuple[np.ndarray, float]:
        h, w = rgb_float.shape[:2]
        scale = min(1.0, float(self.proxy_max_edge) / float(max(h, w)))
        if scale < 1.0:
            small = cv2.resize(
                rgb_float,
                (max(1, int(w * scale)), max(1, int(h * scale))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            small = rgb_float
        gray = (
            0.2126 * small[..., 0]
            + 0.7152 * small[..., 1]
            + 0.0722 * small[..., 2]
        ).astype(np.float32)

        if self.exposure_invariant:
            # In log-luminance space, exposure shifts (+3EV / -3EV) become a pure additive constant,
            # which zero-mean normalized ECC is mathematically invariant to — even in very dark rooms
            # where uint8 AlignMTB fails catastrophically.
            log_g = np.log(np.clip(gray, 0.0, 1.0) + 1e-3).astype(np.float32)
            std = float(log_g.std())
            if std > 1e-5:
                log_g = (log_g - float(log_g.mean())) / std
            gray = log_g

        return gray, scale

    def set_reference(self, rgb_float: np.ndarray) -> None:
        gray, scale = self._to_proxy_gray(rgb_float)
        self._ref_gray_proxy = gray
        self._ref_u8_proxy = np.clip(gray * 255.0, 0, 255).astype(np.uint8)
        self._scale = scale
        self._hann = cv2.createHanningWindow((gray.shape[1], gray.shape[0]), cv2.CV_32F)

    def align(self, rgb_float: np.ndarray) -> Tuple[np.ndarray, float, float, float]:
        """
        Align `rgb_float` to the reference frame.
        Returns `(aligned_rgb, dx_px, dy_px, angle_deg)`.
        """
        if self._ref_gray_proxy is None:
            self.set_reference(rgb_float)
            return rgb_float, 0.0, 0.0, 0.0

        gray, scale = self._to_proxy_gray(rgb_float)
        h, w = rgb_float.shape[:2]

        # Unified 2-stage alignment: Euclidean (shift + roll) -> Homography (pitch/yaw perspective)
        warp_proxy, is_homography = self._estimate_warp(gray)
        if warp_proxy is None:
            return rgb_float, 0.0, 0.0, 0.0

        angle_deg = math.degrees(math.atan2(float(warp_proxy[1, 0]), float(warp_proxy[0, 0])))
        dx = float(-warp_proxy[0, 2] / scale)
        dy = float(-warp_proxy[1, 2] / scale)

        # Sanity clamp: reject wild diverges (> 10% of image size or > 5 deg rotation)
        if abs(dx) > w * 0.10 or abs(dy) > h * 0.10 or abs(angle_deg) > 5.0:
            return rgb_float, 0.0, 0.0, 0.0

        if not is_homography and abs(dx) < 0.15 and abs(dy) < 0.15 and abs(angle_deg) < 0.02:
            return rgb_float, 0.0, 0.0, 0.0

        if is_homography:
            # Exact similarity scaling from proxy space to full-res space: H_full = S^-1 * H_proxy * S
            H_full = warp_proxy.copy()
            H_full[0, 2] /= scale
            H_full[1, 2] /= scale
            H_full[2, 0] *= scale
            H_full[2, 1] *= scale
            warped = cv2.warpPerspective(
                rgb_float,
                H_full,
                (w, h),
                flags=cv2.INTER_CUBIC + cv2.WARP_INVERSE_MAP,
                borderMode=cv2.BORDER_REFLECT_101,
            )
        else:
            M = warp_proxy.copy()
            M[0, 2] /= scale
            M[1, 2] /= scale
            warped = cv2.warpAffine(
                rgb_float,
                M,
                (w, h),
                flags=cv2.INTER_CUBIC + cv2.WARP_INVERSE_MAP,
                borderMode=cv2.BORDER_REFLECT_101,
            )
        return np.clip(warped, 0.0, 1.0), dx, dy, angle_deg

    def _estimate_warp(self, cur_gray: np.ndarray) -> Tuple[Optional[np.ndarray], bool]:
        assert self._ref_gray_proxy is not None
        assert self._hann is not None

        # Step 1: fast initial shift via phase correlation
        (pc_dx, pc_dy), response = cv2.phaseCorrelate(cur_gray, self._ref_gray_proxy, self._hann)
        warp_euc = np.array(
            [[1.0, 0.0, -float(pc_dx)], [0.0, 1.0, -float(pc_dy)]],
            dtype=np.float32,
        )

        # Guard if phase correlation is noisy or diverges wildly
        max_init_shift = min(cur_gray.shape[0], cur_gray.shape[1]) * 0.10
        if response < 0.08 or abs(pc_dx) > max_init_shift or abs(pc_dy) > max_init_shift:
            warp_euc[0, 2] = 0.0
            warp_euc[1, 2] = 0.0

        # Step 2: refine translation + roll rotation with Euclidean ECC
        criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 50, 1e-4)
        try:
            cc_euc, warp_euc = cv2.findTransformECC(
                self._ref_gray_proxy,
                cur_gray,
                warp_euc,
                cv2.MOTION_EUCLIDEAN,
                criteria,
                None,
                5,
            )
            if cc_euc < 0.25:
                return None, False
        except cv2.error:
            if response >= 0.20 and abs(pc_dx) <= max_init_shift and abs(pc_dy) <= max_init_shift:
                return (
                    np.array(
                        [[1.0, 0.0, -float(pc_dx)], [0.0, 1.0, -float(pc_dy)]],
                        dtype=np.float32,
                    ),
                    False,
                )
            return None, False

        # Step 3: refine pitch/yaw perspective distortion with Homography ECC
        if self.use_homography:
            warp_hom = np.eye(3, 3, dtype=np.float32)
            warp_hom[:2, :] = warp_euc
            try:
                cc_hom, warp_hom = cv2.findTransformECC(
                    self._ref_gray_proxy,
                    cur_gray,
                    warp_hom,
                    cv2.MOTION_HOMOGRAPHY,
                    criteria,
                    None,
                    5,
                )
                if (
                    cc_hom > cc_euc + 0.001
                    and abs(float(warp_hom[2, 0])) < 5e-4
                    and abs(float(warp_hom[2, 1])) < 5e-4
                ):
                    return warp_hom, True
            except cv2.error:
                pass

        return warp_euc, False
