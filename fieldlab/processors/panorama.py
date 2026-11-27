from __future__ import annotations

import logging
import math
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .base import StreamingProcessor

logger = logging.getLogger(__name__)

PROXY_EDGE = 1400          # long edge of the registration proxy
MATCH_WINDOW = 3           # each new frame is matched against the previous N frames
MAX_OUT_MP = 32.0          # output canvas cap (RAM safety on Raspberry Pi 5)
MIN_EDGE_PX = 3.0          # pixels shaved off every frame border to avoid dark fringes

# Output projections. Registration is always solved on a cylinder (exact for a rotating camera);
# the chosen projection only decides how that shared panorama sphere is *unrolled* onto the canvas.
PANORAMA_PROJECTIONS = ("auto", "cylindrical", "panini", "rectilinear", "equirect", "stereographic")
_CONCRETE_PROJECTIONS = PANORAMA_PROJECTIONS[1:]
_RECTILINEAR_MAX_SPAN = 2.6   # rad (~150°): tan() blows up beyond this
_AUTO_RECT_MAX_SPAN = 1.05    # rad (~60°)
_AUTO_PANINI_MAX_SPAN = 2.8   # rad (~160°)


def _cyl_to_proj(name: str, gx: np.ndarray, gy: np.ndarray, f: float, gx0: float):
    """
    Global cylinder coords -> projection plane coords.
    lon = (gx-gx0)/f, tan(lat) = gy/f. Units: proxy pixels (same scale as the focal length).
    """
    lam = (gx - gx0) / f
    if name == "cylindrical":
        return gx - gx0, gy
    if name == "equirect":
        return gx - gx0, f * np.arctan(gy / f)
    if name == "rectilinear":
        lam = np.clip(lam, -1.45, 1.45)
        return f * np.tan(lam), gy / np.cos(lam)
    if name == "panini":  # Panini d=1 (vertical lines stay straight, minimal edge stretching)
        lam = np.clip(lam, -3.0, 3.0)
        return 2.0 * f * np.tan(lam / 2.0), 2.0 * gy / (1.0 + np.cos(lam))
    if name == "stereographic":  # conformal: local shapes preserved at any field of view
        phi = np.arctan(gy / f)
        cc = np.cos(lam) * np.cos(phi)
        k = 2.0 * f / np.maximum(1.0 + cc, 1e-3)
        return k * np.sin(lam) * np.cos(phi), k * np.sin(phi)
    raise ValueError(f"unknown projection {name}")


def _proj_to_cyl(name: str, x: np.ndarray, y: np.ndarray, f: float, gx0: float):
    """Exact inverse of `_cyl_to_proj`. Returns (gx, gy, ok_mask or None)."""
    if name == "cylindrical":
        return x + gx0, y, None
    if name == "equirect":
        phi = y / f
        ok = np.abs(phi) < 1.45
        return x + gx0, f * np.tan(np.clip(phi, -1.45, 1.45)), ok
    if name == "rectilinear":
        lam = np.arctan(x / f)
        return f * lam + gx0, y * np.cos(lam), None
    if name == "panini":
        lam = 2.0 * np.arctan(x / (2.0 * f))
        return f * lam + gx0, y * (1.0 + np.cos(lam)) / 2.0, None
    if name == "stereographic":
        rho = np.hypot(x, y)
        c = 2.0 * np.arctan(rho / (2.0 * f))
        s = np.sin(c)
        rho_s = np.maximum(rho, 1e-6)
        phi = np.arcsin(np.clip(y * s / rho_s, -1.0, 1.0))
        lam = np.arctan2(x * s, rho_s * np.cos(c))
        ok = (np.abs(phi) < 1.45) & (np.abs(lam) < 3.0)
        return f * lam + gx0, f * np.tan(np.clip(phi, -1.45, 1.45)), ok
    raise ValueError(f"unknown projection {name}")


# ----------------------------------------------------------------------------
# Geometry helpers (cylindrical projection + similarity transforms)
# ----------------------------------------------------------------------------
def _cyl_pts(pts: np.ndarray, f: float, cx: float, cy: float) -> np.ndarray:
    """Image pixel -> cylindrical coordinates (same pixel units at the image centre)."""
    x = pts[:, 0].astype(np.float64) - cx
    y = pts[:, 1].astype(np.float64) - cy
    return np.stack([f * np.arctan2(x, f), f * y / np.hypot(x, f)], axis=1)


def _cyl_inv(X: np.ndarray, Y: np.ndarray, f: float) -> Tuple[np.ndarray, np.ndarray]:
    th = np.clip(X / f, -1.4, 1.4)
    return f * np.tan(th), Y / np.cos(th)


def _sim_ls(u: np.ndarray, v: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Least-squares similarity v ~ S(u) with S = [[a,-b],[b,a]]·u + t. Returns (a,b,tx,ty), per-point error."""
    n = len(u)
    A = np.zeros((2 * n, 4))
    A[0::2, 0] = u[:, 0]
    A[0::2, 1] = -u[:, 1]
    A[0::2, 2] = 1.0
    A[1::2, 0] = u[:, 1]
    A[1::2, 1] = u[:, 0]
    A[1::2, 3] = 1.0
    rhs = v.reshape(-1)
    sol, *_ = np.linalg.lstsq(A, rhs, rcond=None)
    with np.errstate(all="ignore"):
        res = (A @ sol - rhs).reshape(-1, 2)
    return sol, np.hypot(res[:, 0], res[:, 1])


def _estimate_focal(pairs: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray]], comp: List[int], pw: int, ph: int) -> float:
    """
    Self-calibrate the focal length (in proxy pixels) directly from the matches.

    For a pure camera rotation every pair of frames becomes a (near) similarity once
    projected on a cylinder with the *true* focal length. We therefore search the focal
    length that minimises the image-space reprojection error of all matches.
    """
    cx, cy = (pw - 1) / 2.0, (ph - 1) / 2.0
    comp_set = set(comp)
    keys = [k for k in pairs if k[0] in comp_set and k[1] in comp_set]
    long_edge = float(max(pw, ph))
    if not keys:
        return 0.9 * long_edge

    def score(f: float) -> float:
        tot = 0.0
        wsum = 0.0
        for (i, j) in keys:
            pa, pb = pairs[(i, j)]
            u = _cyl_pts(pa, f, cx, cy)
            v = _cyl_pts(pb, f, cx, cy)
            sol, _ = _sim_ls(u, v)
            a, b, tx, ty = sol
            s2 = max(a * a + b * b, 1e-9)
            dx, dy = v[:, 0] - tx, v[:, 1] - ty
            # predicted frame-i cylinder coords -> back to image pixels (so error is in true pixels)
            ux = (a * dx + b * dy) / s2
            uy = (-b * dx + a * dy) / s2
            px, py = _cyl_inv(ux, uy, f)
            err = np.hypot(px - (pa[:, 0] - cx), py - (pa[:, 1] - cy))
            k = max(4, int(0.8 * len(err)))
            e = np.sort(err)[:k]
            w = math.sqrt(len(err))
            tot += w * float(np.sqrt(np.mean(e * e)))
            wsum += w
        return tot / max(wsum, 1e-9)

    with np.errstate(all="ignore"):
        grid = long_edge * np.geomspace(0.30, 10.0, 48)
        scores = np.nan_to_num([score(float(f)) for f in grid], nan=1e9, posinf=1e9)
        bi = int(np.argmin(scores))
        lo = grid[max(bi - 1, 0)]
        hi = grid[min(bi + 1, len(grid) - 1)]
        fine = np.geomspace(lo, hi, 17)
        fine_scores = np.nan_to_num([score(float(f)) for f in fine], nan=1e9, posinf=1e9)
    return float(fine[int(np.argmin(fine_scores))])


def _solve_global(
    comp: List[int],
    ref: int,
    pairs: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray]],
    f: float,
    pw: int,
    ph: int,
    max_pts: int = 250,
) -> Tuple[np.ndarray, float]:
    """
    Solve ALL frames at once: a similarity (a,b,tx,ty) per frame on the cylinder, minimising the
    disagreement of every matched point pair (robust Huber IRLS). A weak prior keeps scale≈1.
    This removes the drift of naive left-to-right chaining and uses every overlap.
    """
    cx, cy = (pw - 1) / 2.0, (ph - 1) / 2.0
    idx = {k: i for i, k in enumerate(comp)}
    n = len(comp)
    blocks_A: List[np.ndarray] = []
    for (i, j), (pa, pb) in pairs.items():
        if i not in idx or j not in idx:
            continue
        m = len(pa)
        sel = np.linspace(0, m - 1, min(m, max_pts)).astype(int)
        u = _cyl_pts(pa[sel], f, cx, cy)
        v = _cyl_pts(pb[sel], f, cx, cy)
        mm = len(sel)
        A = np.zeros((2 * mm, 4 * n))
        ci, cj = 4 * idx[i], 4 * idx[j]
        A[0::2, ci + 0] = u[:, 0]
        A[0::2, ci + 1] = -u[:, 1]
        A[0::2, ci + 2] = 1.0
        A[1::2, ci + 0] = u[:, 1]
        A[1::2, ci + 1] = u[:, 0]
        A[1::2, ci + 3] = 1.0
        A[0::2, cj + 0] -= v[:, 0]
        A[0::2, cj + 1] -= -v[:, 1]
        A[0::2, cj + 2] -= 1.0
        A[1::2, cj + 0] -= v[:, 1]
        A[1::2, cj + 1] -= v[:, 0]
        A[1::2, cj + 3] -= 1.0
        blocks_A.append(A)

    A_data = np.concatenate(blocks_A, axis=0)
    rhs_data = np.zeros(A_data.shape[0])

    prior_rows: List[np.ndarray] = []
    prior_rhs: List[float] = []
    wp, wg = 300.0, 1e3
    for k in range(n):
        for c, val in ((0, 1.0), (1, 0.0)):
            row = np.zeros(4 * n)
            row[4 * k + c] = wp
            prior_rows.append(row)
            prior_rhs.append(wp * val)
    r = idx[ref]
    for c, val in ((0, 1.0), (1, 0.0), (2, 0.0), (3, 0.0)):
        row = np.zeros(4 * n)
        row[4 * r + c] = wg
        prior_rows.append(row)
        prior_rhs.append(wg * val)
    A_prior = np.array(prior_rows)
    rhs_prior = np.array(prior_rhs)

    w = np.ones(A_data.shape[0] // 2)
    sol = np.zeros(4 * n)
    rms = 0.0
    for _ in range(5):
        ww = np.repeat(w, 2)
        A = np.vstack([A_data * ww[:, None], A_prior])
        b = np.concatenate([rhs_data * ww, rhs_prior])
        sol, *_ = np.linalg.lstsq(A, b, rcond=None)
        with np.errstate(all="ignore"):  # spurious Accelerate/BLAS FP flags on macOS
            res = (A_data @ sol - rhs_data).reshape(-1, 2)
        err = np.hypot(res[:, 0], res[:, 1])
        w = np.minimum(1.0, 3.0 / np.maximum(err, 1e-6))
        rms = float(np.sqrt(np.mean(np.minimum(err, 12.0) ** 2)))
    return sol.reshape(n, 4), rms


def _level_params(params: np.ndarray) -> np.ndarray:
    """Rotate the whole panorama so the path of the frame centres is horizontal."""
    if len(params) < 3:
        return params
    cxs, cys = params[:, 2], params[:, 3]
    if float(np.std(cxs)) < 1.0:
        return params
    slope = float(np.polyfit(cxs, cys, 1)[0])
    theta = math.atan(slope)
    if abs(theta) < math.radians(0.15) or abs(theta) > math.radians(12.0):
        return params
    rot = complex(math.cos(-theta), math.sin(-theta))
    z = (params[:, 0] + 1j * params[:, 1]) * rot
    t = (params[:, 2] + 1j * params[:, 3]) * rot
    return np.stack([z.real, z.imag, t.real, t.imag], axis=1)


class _Geom:
    """Frame placements on the shared cylindrical canvas (global units = proxy pixels)."""

    def __init__(self, params: np.ndarray, f: float, pw: int, ph: int, projection: str = "cylindrical"):
        self.params = params.astype(np.float64)
        self.f = float(f)
        self.pw, self.ph = pw, ph
        self.projection = projection
        cx, cy = (pw - 1) / 2.0, (ph - 1) / 2.0
        t = np.linspace(0.0, 1.0, 48)
        z = np.zeros_like(t)
        o = np.ones_like(t)
        edge = np.concatenate(
            [
                np.stack([t * (pw - 1), z], 1),
                np.stack([t * (pw - 1), o * (ph - 1)], 1),
                np.stack([z, t * (ph - 1)], 1),
                np.stack([o * (pw - 1), t * (ph - 1)], 1),
            ]
        )
        cyl = _cyl_pts(edge, f, cx, cy)
        glob: List[Tuple[np.ndarray, np.ndarray]] = []
        for a, b, tx, ty in self.params:
            glob.append((a * cyl[:, 0] - b * cyl[:, 1] + tx, b * cyl[:, 0] + a * cyl[:, 1] + ty))
        cyl_min = min(float(g[0].min()) for g in glob)
        cyl_max = max(float(g[0].max()) for g in glob)
        self.gx0 = (cyl_min + cyl_max) / 2.0          # centre the projection on the middle of the sweep
        self.span = (cyl_max - cyl_min) / self.f      # horizontal field of view (radians)
        self.hfov_deg = math.degrees(self.span)
        self.boxes: List[Tuple[float, float, float, float]] = []
        for gx, gy in glob:
            px, py = _cyl_to_proj(projection, gx, gy, self.f, self.gx0)
            self.boxes.append((float(px.min()), float(py.min()), float(px.max()), float(py.max())))
        self.minx = min(b[0] for b in self.boxes)
        self.miny = min(b[1] for b in self.boxes)
        self.gw = max(b[2] for b in self.boxes) - self.minx
        self.gh = max(b[3] for b in self.boxes) - self.miny

    def canvas_size(self, m: float, align: int) -> Tuple[int, int]:
        W = int(math.ceil(self.gw * m))
        H = int(math.ceil(self.gh * m))
        return -(-W // align) * align, -(-H // align) * align

    def canvas_box(self, k: int, m: float, W: int, H: int, align: int) -> Tuple[int, int, int, int]:
        bx0, by0, bx1, by1 = self.boxes[k]
        x0 = max(0, int(math.floor((bx0 - self.minx) * m)) - 2)
        y0 = max(0, int(math.floor((by0 - self.miny) * m)) - 2)
        x1 = min(W, int(math.ceil((bx1 - self.minx) * m)) + 2)
        y1 = min(H, int(math.ceil((by1 - self.miny) * m)) + 2)
        if align > 1:
            x0 = (x0 // align) * align
            y0 = (y0 // align) * align
            x1 = min(W, -(-x1 // align) * align)
            y1 = min(H, -(-y1 // align) * align)
        return x0, y0, x1, y1

    def maps(
        self, k: int, m: float, x0: int, y0: int, x1: int, y1: int, iw: int, ih: int
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Source-image sampling maps for canvas ROI + per-pixel distance-to-border (image px; 0 = invalid)."""
        a, b, tx, ty = (np.float32(v) for v in self.params[k])
        f = np.float32(self.f)
        gx = ((np.arange(x0, x1, dtype=np.float32) + 0.5) / np.float32(m) + np.float32(self.minx))[None, :]
        gy = ((np.arange(y0, y1, dtype=np.float32) + 0.5) / np.float32(m) + np.float32(self.miny))[:, None]
        proj_ok = None
        if self.projection == "cylindrical":
            gx = gx + np.float32(self.gx0)          # cheap broadcast path, canvas == cylinder
        else:
            bx, by = np.broadcast_arrays(gx, gy)    # canvas px -> projection plane -> global cylinder
            gx, gy, proj_ok = _proj_to_cyl(self.projection, bx, by, float(self.f), float(self.gx0))
            gx = gx.astype(np.float32, copy=False)
            gy = gy.astype(np.float32, copy=False)
        dx = gx - tx
        dy = gy - ty
        s2 = a * a + b * b
        lx = (a * dx + b * dy) / s2
        ly = (-b * dx + a * dy) / s2
        th = lx / f
        ok = np.abs(th) < 1.35
        if proj_ok is not None:
            ok &= proj_ok
        th = np.clip(th, -1.35, 1.35)
        x = f * np.tan(th)
        y = ly / np.cos(th)
        r = np.float32(iw / float(self.pw))
        mapx = (x * r + np.float32((iw - 1) / 2.0)).astype(np.float32)
        mapy = (y * r + np.float32((ih - 1) / 2.0)).astype(np.float32)
        wt = np.minimum(np.minimum(mapx, iw - 1 - mapx), np.minimum(mapy, ih - 1 - mapy))
        wt[~ok] = 0.0
        np.maximum(wt, 0.0, out=wt)
        return mapx, mapy, wt


# ----------------------------------------------------------------------------
# Exposure compensation + multi-band blending
# ----------------------------------------------------------------------------
def _compute_gains(geom: _Geom, proxies_u8: List[np.ndarray]) -> np.ndarray:
    """Per-frame, per-channel gains so overlapping regions agree (OpenCV-style gain compensation)."""
    n = len(proxies_u8)
    gains = np.ones((n, 3), dtype=np.float32)
    if n < 2:
        return gains
    mg = min(1.0, 900.0 / max(geom.gw, geom.gh))
    W, H = geom.canvas_size(mg, 1)
    warped: List[np.ndarray] = []
    valid: List[np.ndarray] = []
    for k in range(n):
        ih, iw = proxies_u8[k].shape[:2]
        mx, my, wt = geom.maps(k, mg, 0, 0, W, H, iw, ih)
        img = cv2.remap(proxies_u8[k], mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        warped.append(img.astype(np.float32))
        valid.append(wt > 4.0)

    stats: Dict[Tuple[int, int], Tuple[float, np.ndarray, np.ndarray]] = {}
    for i in range(n):
        for j in range(i + 1, n):
            ov = valid[i] & valid[j]
            cnt = int(ov.sum())
            if cnt < 400:
                continue
            stats[(i, j)] = (float(cnt), warped[i][ov].mean(axis=0), warped[j][ov].mean(axis=0))
    if not stats:
        return gains

    sigma_n, sigma_g = 10.0, 0.1
    for ch in range(3):
        rows: List[np.ndarray] = []
        rhs: List[float] = []
        ntot = np.zeros(n)
        for (i, j), (cnt, mi, mj) in stats.items():
            wgt = math.sqrt(cnt) / sigma_n
            row = np.zeros(n)
            row[i] = wgt * mi[ch]
            row[j] = -wgt * mj[ch]
            rows.append(row)
            rhs.append(0.0)
            ntot[i] += cnt
            ntot[j] += cnt
        for k in range(n):
            row = np.zeros(n)
            row[k] = math.sqrt(max(ntot[k], 1.0)) / sigma_g
            rows.append(row)
            rhs.append(row[k])
        sol, *_ = np.linalg.lstsq(np.array(rows), np.array(rhs), rcond=None)
        gains[:, ch] = np.clip(sol, 0.7, 1.4)
    return gains


def _render(
    geom: _Geom,
    getters: List[Callable[[], np.ndarray]],
    sizes: List[Tuple[int, int]],
    gains: np.ndarray,
    m: float,
    levels: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Seam-aware multi-band blend.
      pass 1 (1/4 res): every canvas pixel is owned by the frame that is farthest from its own
                        border -> seams run through the middle of each overlap (no ghosting).
      pass 2 (full res): warp each frame, Laplacian-pyramid blend with Gaussian-feathered ownership masks.
    Returns (rgb float32, cover-mask at 1/4 res).
    """
    n = len(getters)
    align = 1 << levels
    W, H = geom.canvas_size(m, align)
    Wl, Hl = W // 4, H // 4
    ml = m / 4.0

    best = np.zeros((Hl, Wl), np.float32)
    owner = np.full((Hl, Wl), 255, np.uint8)
    for k in range(n):
        x0, y0, x1, y1 = geom.canvas_box(k, ml, Wl, Hl, 1)
        if x1 <= x0 or y1 <= y0:
            continue
        iw, ih = sizes[k]
        _, _, wt = geom.maps(k, ml, x0, y0, x1, y1, iw, ih)
        sub_best = best[y0:y1, x0:x1]
        upd = (wt > sub_best) & (wt >= MIN_EDGE_PX)
        sub_best[upd] = wt[upd]
        owner[y0:y1, x0:x1][upd] = k
    owner_full = cv2.resize(owner, (W, H), interpolation=cv2.INTER_NEAREST)

    num = [np.zeros((H >> l, W >> l, 3), np.float32) for l in range(levels + 1)]
    den = [np.zeros((H >> l, W >> l), np.float32) for l in range(levels + 1)]

    for k in range(n):
        x0, y0, x1, y1 = geom.canvas_box(k, m, W, H, align)
        if x1 <= x0 or y1 <= y0:
            continue
        iw, ih = sizes[k]
        mapx, mapy, wt = geom.maps(k, m, x0, y0, x1, y1, iw, ih)
        img = getters[k]()
        warped = cv2.remap(img, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        del img, mapx, mapy
        warped *= gains[k][None, None, :].astype(np.float32)
        hard = ((owner_full[y0:y1, x0:x1] == k) & (wt >= MIN_EDGE_PX)).astype(np.float32)
        del wt
        if not hard.any():
            continue

        gauss = [warped]
        gmask = [hard]
        for _ in range(levels):
            gauss.append(cv2.pyrDown(gauss[-1]))
            gmask.append(cv2.pyrDown(gmask[-1]))
        for l in range(levels + 1):
            ys, xs = y0 >> l, x0 >> l
            h_l, w_l = gauss[l].shape[:2]
            if l < levels:
                lap = gauss[l] - cv2.pyrUp(gauss[l + 1], dstsize=(w_l, h_l))
            else:
                lap = gauss[l]
            lap *= gmask[l][..., None]
            num[l][ys : ys + h_l, xs : xs + w_l] += lap
            den[l][ys : ys + h_l, xs : xs + w_l] += gmask[l]
            del lap
            gauss[l] = None  # release as soon as this band is consumed
        del gauss, gmask, warped, hard

    result: Optional[np.ndarray] = None
    for l in range(levels, -1, -1):
        d = den[l]
        empty = d <= 1e-6
        np.divide(num[l], np.maximum(d, 1e-6)[..., None], out=num[l])
        num[l][empty] = 0.0
        if result is None:
            result = num[l]
        else:
            result = cv2.pyrUp(result, dstsize=(W >> l, H >> l)) + num[l]
        num[l] = None  # free
    assert result is not None
    np.clip(result, 0.0, 1.0, out=result)
    return result, owner < 255


# ----------------------------------------------------------------------------
# Crop to the largest clean rectangle
# ----------------------------------------------------------------------------
def _largest_inscribed_rectangle(valid_mask: np.ndarray) -> Tuple[int, int, int, int]:
    """Largest axis-aligned all-True rectangle. Returns (y0, y1, x0, x1), exclusive ends. O(H*W)."""
    h, w = valid_mask.shape
    heights = np.zeros(w, dtype=np.int32)
    best_area = 0
    best_rect = (0, h, 0, w)
    for y in range(h):
        heights = np.where(valid_mask[y], heights + 1, 0)
        stack: List[Tuple[int, int]] = []
        for x in range(w + 1):
            cur = int(heights[x]) if x < w else 0
            start = x
            while stack and stack[-1][1] > cur:
                sx, sh = stack.pop()
                area = sh * (x - sx)
                if area > best_area:
                    best_area = area
                    best_rect = (y - sh + 1, y + 1, sx, x)
                start = sx
            if not stack or stack[-1][1] < cur:
                stack.append((start, cur))
    return best_rect


def _crop_to_cover(rgb: np.ndarray, cover_low: np.ndarray, factor: int = 4) -> np.ndarray:
    """Crop the canvas to the biggest rectangle fully covered by photographed pixels."""
    h, w = rgb.shape[:2]
    ch, cw = cover_low.shape
    scale = min(1.0, 900.0 / max(ch, cw))
    if scale < 1.0:
        small = cv2.resize(
            cover_low.astype(np.uint8), (max(8, int(cw * scale)), max(8, int(ch * scale))), interpolation=cv2.INTER_NEAREST
        )
    else:
        small = cover_low.astype(np.uint8)
    small = cv2.erode(small, np.ones((3, 3), np.uint8), iterations=1)
    y0, y1, x0, x1 = _largest_inscribed_rectangle(small > 0)
    covered = int((small > 0).sum())
    if (y1 - y0) < 4 or (x1 - x0) < 4 or (y1 - y0) * (x1 - x0) < 0.6 * max(covered, 1):
        # Curved outline (e.g. stereographic / equirect on huge sweeps): a rectangle would throw away
        # too much picture, so keep everything and just trim the empty margins.
        rows = np.where(cover_low.any(axis=1))[0]
        cols = np.where(cover_low.any(axis=0))[0]
        if len(rows) < 2 or len(cols) < 2:
            return rgb
        ty0, ty1 = int(rows[0]) * factor, min(h, (int(rows[-1]) + 1) * factor)
        tx0, tx1 = int(cols[0]) * factor, min(w, (int(cols[-1]) + 1) * factor)
        return rgb[ty0:ty1, tx0:tx1].copy()
    sy = ch / small.shape[0]
    sx = cw / small.shape[1]
    fy0 = int(math.ceil(y0 * sy * factor)) + 2
    fy1 = int(math.floor(y1 * sy * factor)) - 2
    fx0 = int(math.ceil(x0 * sx * factor)) + 2
    fx1 = int(math.floor(x1 * sx * factor)) - 2
    fy0, fx0 = max(0, fy0), max(0, fx0)
    fy1, fx1 = min(h, fy1), min(w, fx1)
    if fy1 - fy0 < 32 or fx1 - fx0 < 32:
        return rgb
    return rgb[fy0:fy1, fx0:fx1].copy()


# ----------------------------------------------------------------------------
# Registration engine (incremental: each new frame is matched once, features are cached)
# ----------------------------------------------------------------------------
@dataclass
class _Frame:
    proxy: np.ndarray          # uint8 RGB registration proxy
    pts: np.ndarray            # (N,2) float32 keypoints in proxy pixels
    des: Optional[np.ndarray]  # SIFT descriptors
    full_w: int
    full_h: int


class _PanoEngine:
    def __init__(self) -> None:
        self._sift = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.02)
        self._clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        self._bf = cv2.BFMatcher(cv2.NORM_L2)
        self.frames: List[_Frame] = []
        self.pairs: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray]] = {}
        self._relaxed_tried: set = set()
        self._base_cache = None

    # -- features -----------------------------------------------------------
    def add(self, rgb_float: np.ndarray) -> None:
        h, w = rgb_float.shape[:2]
        s = min(1.0, PROXY_EDGE / float(max(h, w)))
        if s < 1.0:
            small = cv2.resize(rgb_float, (max(16, int(round(w * s))), max(16, int(round(h * s)))), interpolation=cv2.INTER_AREA)
        else:
            small = rgb_float
        proxy = np.clip(small * 255.0 + 0.5, 0, 255).astype(np.uint8)
        gray = self._clahe.apply(cv2.cvtColor(proxy, cv2.COLOR_RGB2GRAY))
        kps, des = self._sift.detectAndCompute(gray, None)
        pts = np.float32([k.pt for k in kps]) if kps else np.zeros((0, 2), np.float32)
        self.frames.append(_Frame(proxy, pts, des, w, h))
        j = len(self.frames) - 1
        for i in range(max(0, j - MATCH_WINDOW), j):
            m = self._match(i, j, relaxed=False)
            if m is not None:
                self.pairs[(i, j)] = m

    def _match(self, i: int, j: int, relaxed: bool) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        fa, fb = self.frames[i], self.frames[j]
        if fa.des is None or fb.des is None or len(fa.des) < 8 or len(fb.des) < 8:
            return None
        ratio = 0.85 if relaxed else 0.78
        raw = self._bf.knnMatch(fa.des, fb.des, k=2)
        good = [p[0] for p in raw if len(p) == 2 and p[0].distance < ratio * p[1].distance]
        min_inl = 8 if relaxed else 14
        if len(good) < min_inl:
            return None
        pa = np.float32([fa.pts[g.queryIdx] for g in good])
        pb = np.float32([fb.pts[g.trainIdx] for g in good])
        thr = 8.0 if relaxed else 5.0
        H, mask = cv2.findHomography(pa, pb, cv2.RANSAC, thr, maxIters=4000, confidence=0.995)
        if H is None or mask is None:
            return None
        keep = mask.ravel() > 0
        n_in = int(keep.sum())
        if n_in < min_inl:
            return None
        if n_in < 30 and n_in < (0.2 if relaxed else 0.3) * len(good):
            return None
        det = float(np.linalg.det(H[:2, :2]))
        if not (0.25 < det < 4.0):
            return None
        return pa[keep], pb[keep]

    # -- graph ---------------------------------------------------------------
    def _components(self) -> List[List[int]]:
        n = len(self.frames)
        adj: Dict[int, List[int]] = {k: [] for k in range(n)}
        for (i, j) in self.pairs:
            adj[i].append(j)
            adj[j].append(i)
        seen = set()
        comps: List[List[int]] = []
        for s in range(n):
            if s in seen:
                continue
            stack, comp = [s], []
            seen.add(s)
            while stack:
                u = stack.pop()
                comp.append(u)
                for v in adj[u]:
                    if v not in seen:
                        seen.add(v)
                        stack.append(v)
            comps.append(sorted(comp))
        return comps

    def _bridge_with_relaxed(self) -> None:
        """If the frame graph is disconnected, retry nearby pairs with looser thresholds."""
        comps = self._components()
        if len(comps) <= 1:
            return
        comp_of = {k: ci for ci, c in enumerate(comps) for k in c}
        n = len(self.frames)
        for i in range(n):
            for j in range(i + 1, min(n, i + MATCH_WINDOW + 2)):
                if comp_of[i] == comp_of[j] or (i, j) in self._relaxed_tried:
                    continue
                self._relaxed_tried.add((i, j))
                m = self._match(i, j, relaxed=True)
                if m is not None:
                    self.pairs[(i, j)] = m
                    comps = self._components()
                    comp_of = {k: ci for ci, c in enumerate(comps) for k in c}

    # -- solve ---------------------------------------------------------------
    def _solve_base(self):
        """Match graph + focal + global similarities. Independent of the output projection (cached)."""
        n = len(self.frames)
        key = (n, len(self.pairs), len(self._relaxed_tried))
        if self._base_cache is not None and self._base_cache[0] == key:
            return self._base_cache[1]
        self._bridge_with_relaxed()
        key = (n, len(self.pairs), len(self._relaxed_tried))
        comps = self._components()
        comp = max(comps, key=len)
        warnings: List[str] = []
        dropped = [k for k in range(n) if k not in comp]
        if dropped:
            warnings.append(
                "⚠️ 全景：第 " + "、".join(str(k + 1) for k in dropped)
                + " 张无法与相邻照片匹配（重叠不足或画面纹理太少），已排除；建议相邻两张保留 30%–40% 重叠并锁定 M 档曝光。"
            )
        base = None
        if len(comp) >= 2:
            ph, pw = self.frames[comp[0]].proxy.shape[:2]
            ref = comp[len(comp) // 2]
            f = _estimate_focal(self.pairs, comp, pw, ph)
            params, rms = _solve_global(comp, ref, self.pairs, f, pw, ph)
            params = _level_params(params)
            base = (comp, params, f, pw, ph, warnings, rms)
        else:
            base = (comp, None, 0.0, 0, 0, warnings, 0.0)
        self._base_cache = (key, base)
        return base

    @staticmethod
    def _make_geom(params: np.ndarray, f: float, pw: int, ph: int, projection: str) -> Tuple[_Geom, Optional[str]]:
        """Build the canvas geometry for a projection; `auto` picks by field of view."""
        pre = _Geom(params, f, pw, ph, "cylindrical")
        span, note = pre.span, None
        name = projection if projection in PANORAMA_PROJECTIONS else "auto"
        if name == "auto":
            if span <= _AUTO_RECT_MAX_SPAN:
                name = "rectilinear"
            elif span <= _AUTO_PANINI_MAX_SPAN:
                name = "panini"
            else:
                name = "stereographic"
        if name == "rectilinear" and span > _RECTILINEAR_MAX_SPAN:
            note = (
                f"⚠️ 全景：水平视角约 {math.degrees(span):.0f}°，超出透视投影极限（约 150°），已自动改用 Panini 投影。"
            )
            name = "panini"
        geom = pre if name == "cylindrical" else _Geom(params, f, pw, ph, name)
        return geom, note

    def solve(self, projection: str = "auto") -> Tuple[Optional[_Geom], List[int], List[str], float]:
        n = len(self.frames)
        if n < 2:
            return None, list(range(n)), [], 0.0
        comp, params, f, pw, ph, warnings, rms = self._solve_base()
        warnings = list(warnings)
        if params is None:
            return None, comp, warnings, 0.0
        geom, note = self._make_geom(params, f, pw, ph, projection)
        if note:
            warnings.append(note)
        logger.info(
            "Panorama solve: %d/%d frames, focal=%.0fpx (proxy %dx%d), rms=%.2fpx, hfov=%.0f°, projection=%s, canvas=%.0fx%.0f",
            len(comp), n, f, pw, ph, rms, geom.hfov_deg, geom.projection, geom.gw, geom.gh,
        )
        return geom, comp, warnings, rms


class PanoramaProcessor(StreamingProcessor):
    """
    Streaming Panorama Stitcher (全景接片合成).

    Replaces OpenCV's black-box Stitcher (which silently dropped frames and diverged on handheld
    sequences) with a deterministic pipeline:
      1. SIFT features per frame, matched against the previous 3 frames only (O(1) per new shot)
      2. Focal length self-calibrated from the matches; frames projected on a cylinder
      3. ONE global robust least-squares solve over every overlap (no left-to-right drift)
      4. Gain (exposure) compensation + seam-aware multi-band blending
      5. Output projection (cylindrical / Panini / rectilinear / equirectangular / stereographic)
      6. Auto-level + crop to the largest clean rectangle
    Frames that genuinely cannot be connected are reported in `warnings` rather than silently lost.
    """

    def __init__(self, work_dir: Path, preview_max_edge: int = 960, projection: str = "auto"):
        super().__init__(work_dir)
        self.preview_max_edge = preview_max_edge
        self.projection = projection if projection in PANORAMA_PROJECTIONS else "auto"
        self.projection_used: Optional[str] = None
        self.hfov_deg: Optional[float] = None
        self._frame_files: List[Path] = []
        self._engine = _PanoEngine()
        self._latest_preview_rgb: Optional[np.ndarray] = None
        self._lock = threading.RLock()  # preview re-renders (HTTP thread) vs. add_frame (worker thread)
        self.warnings: List[str] = []

    # -- preview ---------------------------------------------------------------
    def _contact_strip(self) -> np.ndarray:
        target_h = 360
        strips: List[np.ndarray] = []
        divider = np.full((target_h, 4, 3), 24, dtype=np.uint8)
        for idx, fr in enumerate(self._engine.frames):
            h, w = fr.proxy.shape[:2]
            nw = max(16, int(round(w * (target_h / float(h)))))
            if idx > 0:
                strips.append(divider)
            strips.append(cv2.resize(fr.proxy, (nw, target_h), interpolation=cv2.INTER_AREA))
        return np.concatenate(strips, axis=1).astype(np.float32) / 255.0

    def _render_small(
        self, projection: str, max_edge: float, levels: int
    ) -> Tuple[Optional[np.ndarray], Optional[_Geom], List[str]]:
        eng = self._engine
        geom, comp, warnings, _ = eng.solve(projection)
        if geom is None:
            return None, None, warnings
        proxies = [eng.frames[k].proxy for k in comp]
        sizes = [(p.shape[1], p.shape[0]) for p in proxies]
        gains = _compute_gains(geom, proxies)
        m = min(1.0, max_edge / max(geom.gw, geom.gh))
        getters = [(lambda p=p: p.astype(np.float32) / 255.0) for p in proxies]
        pano, cover = _render(geom, getters, sizes, gains, m, levels=levels)
        return _crop_to_cover(pano, cover), geom, warnings

    def _render_preview(self) -> np.ndarray:
        img, geom, warnings = self._render_small(self.projection, 1600.0, 4)
        self.warnings = warnings
        if img is None or geom is None:
            return self._contact_strip()
        self.projection_used = geom.projection
        self.hfov_deg = geom.hfov_deg
        return img

    def set_projection(self, projection: str) -> None:
        """Switch the output projection; the live preview is re-rendered immediately."""
        if projection not in PANORAMA_PROJECTIONS:
            return
        with self._lock:
            self.projection = projection
            if self._count >= 2:
                try:
                    self._latest_preview_rgb = self._render_preview()
                except Exception as exc:
                    logger.warning("Panorama preview re-render failed: %s", exc, exc_info=True)

    def render_projection_thumbs(self, max_edge: int = 720) -> dict:
        """Render the CURRENT shots in every projection so the user can compare them side by side."""
        with self._lock:
            if self._count < 2:
                return {"ok": False, "images": {}}
            images: Dict[str, np.ndarray] = {}
            actual: Dict[str, str] = {}
            hfov = None
            for name in _CONCRETE_PROJECTIONS:
                img, geom, _ = self._render_small(name, float(max_edge), 3)
                if img is None or geom is None:
                    continue
                images[name] = img
                actual[name] = geom.projection
                hfov = geom.hfov_deg
            auto_geom, _ = (None, None)
            eng = self._engine
            g, _, _, _ = eng.solve("auto")
            auto_name = g.projection if g is not None else None
            return {"ok": bool(images), "images": images, "actual": actual, "auto": auto_name, "hfov": hfov}

    def add_frame(self, rgb_float: np.ndarray) -> None:
        with self._lock:
            if self._shape is None:
                self._shape = rgb_float.shape

            # Lossless uint16 frame on disk keeps RAM tiny on Raspberry Pi
            frame_path = self.work_dir / f"pano_{self._count:04d}.npy"
            np.save(frame_path, np.clip(rgb_float * 65535.0 + 0.5, 0, 65535).astype(np.uint16))
            self._frame_files.append(frame_path)
            self._count += 1

            self._engine.add(rgb_float)
            if self._count == 1:
                self._latest_preview_rgb = self._engine.frames[0].proxy.astype(np.float32) / 255.0
                return
            try:
                self._latest_preview_rgb = self._render_preview()
            except Exception as exc:  # preview must never break capture
                logger.warning("Panorama live preview failed: %s", exc, exc_info=True)
                self._latest_preview_rgb = self._contact_strip()

    def get_live_preview(self) -> Optional[np.ndarray]:
        return self._latest_preview_rgb

    # -- final -----------------------------------------------------------------
    def finalize(self) -> np.ndarray:
        with self._lock:
            if not self._frame_files:
                raise RuntimeError("No frames captured for panorama stitching.")
            if len(self._frame_files) == 1:
                return np.load(self._frame_files[0]).astype(np.float32) / 65535.0

            eng = self._engine
            geom, comp, warnings, rms = eng.solve(self.projection)
            self.warnings = warnings
            if geom is None:
                raise RuntimeError(
                    "全景接片失败：照片之间找不到足够的重叠特征（建议相邻两张保留 30%–40% 重叠，"
                    "避开纯天空/纯水面，并锁定 M 档曝光与白平衡）。"
                )
            self.projection_used = geom.projection
            self.hfov_deg = geom.hfov_deg

            sizes = [(eng.frames[k].full_w, eng.frames[k].full_h) for k in comp]
            proxies = [eng.frames[k].proxy for k in comp]
            gains = _compute_gains(geom, proxies)
            r = sizes[0][0] / float(geom.pw)
            m = min(r, math.sqrt(MAX_OUT_MP * 1e6 / max(geom.gw * geom.gh, 1.0)))
            if m < r:
                logger.info("Panorama canvas capped at %.0f MP (scale %.2f of native)", MAX_OUT_MP, m / r)
            getters = [(lambda p=self._frame_files[k]: np.load(p).astype(np.float32) / 65535.0) for k in comp]
            pano, cover = _render(geom, getters, sizes, gains, m, levels=5)
            return _crop_to_cover(pano, cover)

    def cleanup(self) -> None:
        with self._lock:
            if self.work_dir.exists():
                shutil.rmtree(self.work_dir, ignore_errors=True)
            self._frame_files.clear()
            self._engine = _PanoEngine()
            self._latest_preview_rgb = None
