# app/photos.py
"""Read a customer's photo metadata and write an upright sRGB work JPEG. Never writes in/."""
from __future__ import annotations

import io
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from PIL import ExifTags, Image, ImageCms, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover - declared dependency
    pass

PHOTO_EXTS = (
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp", ".gif", ".dng",
)
WORK_JPEG_QUALITY = 92
_SWAPS_AXES = {5, 6, 7, 8}
_SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


@dataclass(frozen=True, slots=True)
class PhotoMeta:
    name: str
    lonlat: tuple[float, float] | None
    taken_utc: float | None
    size_px: tuple[int, int]


def _deg(value: object, ref: object) -> float | None:
    if not isinstance(value, Iterable) or ref is None:
        return None
    try:
        d, m, s = (float(x) for x in value)
        deg = d + m / 60.0 + s / 3600.0
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if not math.isfinite(deg):
        return None
    text = ref.decode("ascii", "ignore") if isinstance(ref, bytes) else str(ref)
    return -deg if text.strip().upper() in ("S", "W") else deg


def _lonlat(exif: Image.Exif) -> tuple[float, float] | None:
    gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
    lat, lon = _deg(gps.get(2), gps.get(1)), _deg(gps.get(4), gps.get(3))
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        return None
    return (lon, lat)


def _taken_utc(exif: Image.Exif) -> float | None:
    """Unix seconds UTC, only when both DateTimeOriginal and OffsetTimeOriginal are present."""
    sub = exif.get_ifd(ExifTags.IFD.Exif)
    taken = sub.get(ExifTags.Base.DateTimeOriginal)
    offset = sub.get(ExifTags.Base.OffsetTimeOriginal)
    if not taken or not offset:
        return None
    try:
        dt = datetime.strptime(f"{str(taken).strip()}{str(offset).strip()}", "%Y:%m:%d %H:%M:%S%z")
        return dt.timestamp()
    except ValueError:
        return None


def read_meta(path: str) -> PhotoMeta:
    with Image.open(path) as im:
        exif = im.getexif()
        w, h = im.size
        if exif.get(ExifTags.Base.Orientation) in _SWAPS_AXES:
            w, h = h, w
        return PhotoMeta(os.path.basename(path), _lonlat(exif), _taken_utc(exif), (w, h))


def _to_srgb(im: Image.Image, icc: bytes | None) -> Image.Image:
    """Convert non-sRGB profiles (e.g. Display P3) to sRGB perceptual; keep pixels on error."""
    if icc:
        try:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            desc = ImageCms.getProfileDescription(profile) or ""
            if "srgb" not in desc.lower():
                mode = im.mode if im.mode in ("RGB", "CMYK", "L") else "RGB"
                out = ImageCms.profileToProfile(
                    im.convert(mode), profile, _SRGB,
                    renderingIntent=ImageCms.Intent.PERCEPTUAL, outputMode="RGB",
                )
                if out is not None:
                    return out
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    return im.convert("RGB")


def write_work_jpeg(src: str, dst: str, max_px: int = 4000) -> tuple[int, int]:
    """Write an upright sRGB JPEG capped at max_px on the long side; return its size."""
    with Image.open(src) as im:
        icc = im.info.get("icc_profile")
        out = _to_srgb(ImageOps.exif_transpose(im), icc if isinstance(icc, bytes) else None)
        if max(out.size) > max_px:
            out.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        out.save(dst, "JPEG", quality=WORK_JPEG_QUALITY)
        return out.size
