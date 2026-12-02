from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional, Tuple

import cv2
import numpy as np
import rawpy
import tifffile
from PIL import Image, ImageOps

from .config import OutputConfig

logger = logging.getLogger(__name__)

RAW_EXTENSIONS = {".arw", ".dng", ".cr2", ".cr3", ".nef", ".raf", ".orf", ".rw2", ".pef"}
TIFF_EXTENSIONS = {".tif", ".tiff"}
STANDARD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
SUPPORTED_EXTENSIONS = RAW_EXTENSIONS | TIFF_EXTENSIONS | STANDARD_EXTENSIONS


def is_supported_image(path: Path) -> bool:
    if path.name.startswith(".") or path.name.endswith(".tmp") or path.name.endswith(".part"):
        return False
    return path.suffix.lower() in SUPPORTED_EXTENSIONS


def wait_until_file_stable(path: Path, timeout_sec: float = 15.0, check_interval: float = 0.2) -> bool:
    """Wait until a file finishes writing (size stops changing and > 0)."""
    import time

    deadline = time.time() + timeout_sec
    last_size = -1
    stable_ticks = 0
    while time.time() < deadline:
        if not path.exists():
            time.sleep(check_interval)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            time.sleep(check_interval)
            continue

        if size > 0 and size == last_size:
            stable_ticks += 1
            if stable_ticks >= 2:
                return True
        else:
            stable_ticks = 0
            last_size = size
        time.sleep(check_interval)
    return path.exists() and path.stat().st_size > 0


def load_image_float32(path: Path, half_size: bool = False) -> np.ndarray:
    """
    Decode RAW (.ARW, etc.), 16-bit TIFF, PNG, or JPEG into contiguous RGB float32 in [0.0, 1.0].

    For Sony A7M3 .ARW files:
    - Uses camera white balance (`use_camera_wb=True`)
    - Disables auto-brightness (`no_auto_bright=True`) so HDR brackets and stacks keep true relative exposure
    - Outputs full 16-bit depth before normalizing to float32 [0, 1]
    """
    ext = path.suffix.lower()

    if ext in RAW_EXTENSIONS:
        with rawpy.imread(str(path)) as raw:
            rgb16 = raw.postprocess(
                use_camera_wb=True,
                output_bps=16,
                no_auto_bright=True,
                gamma=(2.222, 4.5),
                half_size=half_size,
                demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD,
            )
        img = np.ascontiguousarray(rgb16, dtype=np.float32) * (1.0 / 65535.0)
        return np.clip(img, 0.0, 1.0)

    if ext in TIFF_EXTENSIONS:
        arr = tifffile.imread(str(path))
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.shape[-1] == 4:
            arr = arr[..., :3]

        if arr.dtype == np.uint16:
            img = arr.astype(np.float32) * (1.0 / 65535.0)
        elif arr.dtype == np.uint8:
            img = arr.astype(np.float32) * (1.0 / 255.0)
        else:
            img = arr.astype(np.float32)
        if half_size:
            img = cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA)
        return np.clip(np.ascontiguousarray(img), 0.0, 1.0)

    # For JPEG/PNG/WebP: respect EXIF orientation (so portrait photos don't come in sideways)
    if ext in {".jpg", ".jpeg", ".webp"}:
        with Image.open(str(path)) as pil_img:
            pil_img = ImageOps.exif_transpose(pil_img).convert("RGB")
            rgb = np.asarray(pil_img, dtype=np.float32) * (1.0 / 255.0)
        if half_size:
            rgb = cv2.resize(rgb, (rgb.shape[1] // 2, rgb.shape[0] // 2), interpolation=cv2.INTER_AREA)
        return np.clip(np.ascontiguousarray(rgb), 0.0, 1.0)

    bgr = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if bgr is None:
        raise ValueError(f"Failed to decode image: {path}")

    if bgr.ndim == 2:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_GRAY2RGB)
    elif bgr.shape[2] == 4:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGRA2RGB)
    else:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)

    if rgb.dtype == np.uint16:
        img = rgb.astype(np.float32) * (1.0 / 65535.0)
    elif rgb.dtype == np.uint8:
        img = rgb.astype(np.float32) * (1.0 / 255.0)
    else:
        img = rgb.astype(np.float32)

    if half_size:
        img = cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA)
    return np.clip(np.ascontiguousarray(img), 0.0, 1.0)


def fit_aspect_cover(rgb_float: np.ndarray, target_h: int, target_w: int) -> np.ndarray:
    """
    Fit `rgb_float` to `(target_h, target_w)` with ZERO stretching/squashing distortion!

    Preserves exact 1:1 aspect ratio by center-cropping the excess dimension first
    (e.g. mixing a landscape shot with a portrait shot in Double Exposure), then
    resizing cleanly to `(target_w, target_h)`.
    """
    src_h, src_w = rgb_float.shape[:2]
    if src_h == target_h and src_w == target_w:
        return rgb_float

    src_aspect = float(src_w) / float(src_h)
    dst_aspect = float(target_w) / float(target_h)

    if abs(src_aspect - dst_aspect) > 1e-3:
        if src_aspect > dst_aspect:
            # Source is wider (e.g. landscape onto portrait): center-crop width
            new_w = max(1, int(round(src_h * dst_aspect)))
            x0 = (src_w - new_w) // 2
            rgb_float = rgb_float[:, x0 : x0 + new_w]
        else:
            # Source is taller (e.g. portrait onto landscape): center-crop height
            new_h = max(1, int(round(src_w / dst_aspect)))
            y0 = (src_h - new_h) // 2
            rgb_float = rgb_float[y0 : y0 + new_h, :]

    interp = cv2.INTER_AREA if (rgb_float.shape[0] > target_h or rgb_float.shape[1] > target_w) else cv2.INTER_CUBIC
    resized = cv2.resize(rgb_float, (target_w, target_h), interpolation=interp)
    return np.clip(np.ascontiguousarray(resized, dtype=np.float32), 0.0, 1.0)


def finish_for_jpeg(rgb_float: np.ndarray, cfg: OutputConfig) -> np.ndarray:
    """
    Apply tasteful, natural landscape finishing for the ready-to-share sRGB JPEG.
    Leaves the 16-bit TIFF untouched for full Lightroom/Capture One flexibility.
    """
    img = np.clip(rgb_float, 0.0, 1.0).astype(np.float32, copy=True)

    # 1. Gentle auto-levels (blended 45% so moody night skies / sunsets aren't washed out)
    if cfg.jpeg_auto_levels:
        lum = 0.2126 * img[..., 0] + 0.7152 * img[..., 1] + 0.0722 * img[..., 2]
        # Subsample for speed on 24MP images
        sample = lum[::4, ::4].ravel()
        lo = float(np.percentile(sample, 0.15))
        hi = float(np.percentile(sample, 99.85))
        if hi - lo > 0.15 and (lo > 0.01 or hi < 0.96):
            stretched = np.clip((img - lo) / (hi - lo), 0.0, 1.0)
            img = 0.55 * img + 0.45 * stretched

    # 2. Filmic S-curve contrast around mid-gray (0.5)
    if abs(cfg.jpeg_contrast - 1.0) > 1e-3:
        c = float(cfg.jpeg_contrast)
        # Smooth midpoint S-curve: x + (c-1) * x*(1-x)*(2x-1) * 2
        delta = img * (1.0 - img) * (2.0 * img - 1.0)
        img = np.clip(img + (c - 1.0) * 1.6 * delta, 0.0, 1.0)

    # 3. Gentle vibrance/saturation boost (boosts muted tones more than already-vivid colors)
    if abs(cfg.jpeg_saturation - 1.0) > 1e-3:
        hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV)
        s = hsv[..., 1]
        boost = float(cfg.jpeg_saturation) - 1.0
        # Vibrance-weighted saturation: protects already-saturated reds/oranges in sunsets
        s = np.clip(s * (1.0 + boost * (1.0 - 0.5 * s)), 0.0, 1.0)
        hsv[..., 1] = s
        img = np.clip(cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB), 0.0, 1.0)

    # 4. Crisp landscape unsharp mask
    if cfg.jpeg_sharpen > 1e-3:
        blur = cv2.GaussianBlur(img, (0, 0), sigmaX=1.2)
        img = np.clip(img + float(cfg.jpeg_sharpen) * (img - blur), 0.0, 1.0)

    return np.clip(np.rint(img * 255.0), 0, 255).astype(np.uint8)


def save_dual_outputs(
    rgb_float: np.ndarray,
    output_dir: Path,
    stem: str,
    cfg: OutputConfig,
    split_by_format: bool = False,
) -> Tuple[Optional[Path], Optional[Path]]:
    """
    Save both:
    - 16-bit lossless RGB TIFF (for Lightroom / Photoshop / Capture One)
    - Ready-to-share sRGB JPEG (with natural landscape finishing)
    When `split_by_format=True`, saves TIFFs into `output_dir/TIFF` and JPEGs into `output_dir/JPEG`.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    tiff_dir = (output_dir / "TIFF") if split_by_format else output_dir
    jpeg_dir = (output_dir / "JPEG") if split_by_format else output_dir
    tiff_path: Optional[Path] = None
    jpeg_path: Optional[Path] = None

    clamped = np.clip(rgb_float, 0.0, 1.0)

    if cfg.save_tiff_16bit:
        tiff_dir.mkdir(parents=True, exist_ok=True)
        tiff_path = tiff_dir / f"{stem}.tiff"
        tmp_tiff = tiff_dir / f".{stem}.tiff.tmp"
        rgb16 = np.clip(np.rint(clamped * 65535.0), 0, 65535).astype(np.uint16)
        tifffile.imwrite(
            str(tmp_tiff),
            rgb16,
            photometric="rgb",
            compression="zlib",
        )
        os.replace(tmp_tiff, tiff_path)

    if cfg.save_jpeg:
        jpeg_dir.mkdir(parents=True, exist_ok=True)
        jpeg_path = jpeg_dir / f"{stem}.jpg"
        tmp_jpg = jpeg_dir / f".{stem}.jpg.tmp"
        rgb8 = finish_for_jpeg(clamped, cfg)
        save_jpeg_robust(Image.fromarray(rgb8), tmp_jpg, quality=int(cfg.jpeg_quality))
        os.replace(tmp_jpg, jpeg_path)

    return tiff_path, jpeg_path


def save_jpeg_robust(img: "Image.Image", path: Path, quality: int) -> None:
    """Save a high-quality JPEG, preferring progressive + optimized encoding.

    Pillow's progressive/optimized encoder can fail on very large, very noisy images
    ("Suspension not allowed here" / "broken data stream"). In that case fall back to
    a baseline JPEG at the same quality so the export never silently goes missing.
    """
    try:
        img.save(str(path), format="JPEG", quality=quality, subsampling=0, optimize=True, progressive=True)
    except (OSError, ValueError) as exc:
        logger.warning("Progressive JPEG save failed (%s); retrying as baseline JPEG", exc)
        try:
            Path(path).unlink()
        except OSError:
            pass
        img.save(str(path), format="JPEG", quality=quality, subsampling=0)


def save_preview_jpeg(
    rgb_float: np.ndarray,
    preview_path: Path,
    max_edge: int = 1280,
    cfg: Optional[OutputConfig] = None,
) -> Path:
    """Atomically write a resized live preview JPEG for Web UI display."""
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    h, w = rgb_float.shape[:2]
    scale = min(1.0, float(max_edge) / float(max(h, w)))
    if scale < 1.0:
        resized = cv2.resize(
            rgb_float,
            (max(1, int(w * scale)), max(1, int(h * scale))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        resized = rgb_float

    if cfg is not None:
        rgb8 = finish_for_jpeg(resized, cfg)
    else:
        rgb8 = np.clip(np.rint(np.clip(resized, 0.0, 1.0) * 255.0), 0, 255).astype(np.uint8)

    tmp_path = preview_path.parent / f".{preview_path.name}.tmp"
    Image.fromarray(rgb8).save(str(tmp_path), format="JPEG", quality=85)
    os.replace(tmp_path, preview_path)
    return preview_path


def render_thumbnail_jpeg(path: Path, max_edge: int = 300, quality: int = 76) -> Optional[bytes]:
    """
    Fast, lightweight JPEG thumbnail generator for the BatchLab thumbnail picker.
    - For RAW (.ARW/.DNG/etc.): extracts the embedded camera JPEG thumbnail via rawpy (~10ms, zero full demosaic).
    - For JPEG/PNG/TIFF: reads and downscales cleanly to <= `max_edge` px.
    """
    if not path.exists() or not path.is_file() or not is_supported_image(path):
        return None
    ext = path.suffix.lower()
    bgr: Optional[np.ndarray] = None

    if ext in RAW_EXTENSIONS:
        try:
            with rawpy.imread(str(path)) as raw:
                try:
                    thumb = raw.extract_thumb()
                    if thumb.format == rawpy.ThumbFormat.JPEG:
                        arr = np.frombuffer(thumb.data, dtype=np.uint8)
                        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    elif thumb.format == rawpy.ThumbFormat.BITMAP:
                        bgr = cv2.cvtColor(thumb.data, cv2.COLOR_RGB2BGR)
                except Exception:
                    rgb8 = raw.postprocess(use_camera_wb=True, half_size=True, output_bps=8)
                    bgr = cv2.cvtColor(rgb8, cv2.COLOR_RGB2BGR)
        except Exception:
            return None
    else:
        try:
            if ext in (".jpg", ".jpeg"):
                bgr = cv2.imread(str(path), cv2.IMREAD_REDUCED_COLOR_4)
            if bgr is None:
                bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if bgr is None and ext in (".tif", ".tiff"):
                arr = tifffile.imread(str(path))
                if arr.ndim == 2:
                    arr = np.stack([arr, arr, arr], axis=-1)
                if arr.dtype == np.uint16:
                    arr = (arr >> 8).astype(np.uint8)
                elif arr.dtype != np.uint8:
                    arr = np.clip(arr * 255.0, 0, 255).astype(np.uint8)
                bgr = cv2.cvtColor(arr[..., :3], cv2.COLOR_RGB2BGR)
        except Exception:
            return None

    if bgr is None or bgr.size == 0:
        return None

    h, w = bgr.shape[:2]
    scale = min(1.0, float(max_edge) / float(max(h, w)))
    if scale < 1.0:
        bgr = cv2.resize(
            bgr,
            (max(1, int(w * scale)), max(1, int(h * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    return bytes(buf) if ok else None


def read_photo_info(path: Path) -> dict:
    """Read lightweight metadata & EXIF info for the BatchLab photo inspector."""
    import datetime

    st = path.stat()
    info = {
        "ok": True,
        "name": path.name,
        "folder": str(path.parent),
        "ext": path.suffix.lstrip(".").upper(),
        "size_mb": round(st.st_size / (1024 ** 2), 2),
        "modified": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "dimensions": "--",
        "camera": "--",
        "lens": "--",
        "shutter": "--",
        "aperture": "--",
        "iso": "--",
        "focal_length": "--",
        "date_taken": "--",
    }

    def _fmt_ratio(val):
        try:
            f = float(val)
            if f <= 0:
                return "--"
            if f < 1:
                return f"1/{int(round(1.0 / f))}s"
            return f"{f:g}s"
        except Exception:
            return str(val)

    # Try PIL EXIF (works for JPEG/TIFF and even TIFF-based RAW headers like Sony ARW!)
    try:
        with Image.open(str(path)) as im:
            info["dimensions"] = f"{im.width} × {im.height}"
            exif = im.getexif()
            if exif:
                make = str(exif.get(271, "")).strip()
                model = str(exif.get(272, "")).strip()
                if model:
                    info["camera"] = model if make.lower() in model.lower() else f"{make} {model}".strip()
                dt = exif.get(306)
                if dt:
                    info["date_taken"] = str(dt)
                try:
                    ifd = exif.get_ifd(0x8769)
                except Exception:
                    ifd = {}
                if ifd:
                    if 36867 in ifd:
                        info["date_taken"] = str(ifd[36867])
                    if 33434 in ifd:
                        info["shutter"] = _fmt_ratio(ifd[33434])
                    if 33437 in ifd:
                        try:
                            info["aperture"] = f"f/{float(ifd[33437]):g}"
                        except Exception:
                            info["aperture"] = str(ifd[33437])
                    if 34855 in ifd:
                        iso_v = ifd[34855]
                        if isinstance(iso_v, (tuple, list)):
                            iso_v = iso_v[0]
                        info["iso"] = f"ISO {iso_v}"
                    if 37386 in ifd:
                        try:
                            info["focal_length"] = f"{float(ifd[37386]):g}mm"
                        except Exception:
                            info["focal_length"] = str(ifd[37386])
                    if 42036 in ifd:
                        info["lens"] = str(ifd[42036]).strip()
    except Exception:
        pass

    # For RAW files, grab true sensor dimensions from rawpy header if PIL missed them
    if path.suffix.lower() in RAW_EXTENSIONS:
        try:
            with rawpy.imread(str(path)) as raw:
                sz = raw.sizes
                info["dimensions"] = f"{sz.width} × {sz.height}"
        except Exception:
            pass

    return info
