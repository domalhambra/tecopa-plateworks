# app/orderplate.py
"""Pure plate planning for one order: nestled framing, projection, 3DEP grid choice,
band framing, and curated plate reuse."""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pyproj import Transformer

from app.regionbuild import utm_epsg
from app.spec import MAX_UPSAMPLE as MAX_UPSAMPLE

type Box = tuple[float, float, float, float]

DPI = 300
NESTLE_FILL = 0.60
FILL_WARN = 0.40
PLATE_MARGIN = 0.10
PLATE_PAD_M = 1000.0
MIN_FRAME_M = 2000.0
ALBERS_EPSG = 5070
ALBERS_ABOVE_M = 600_000.0
COVERAGE_TOLERANCE = 0.005
US_SHARE_MIN = 0.5
STATIC_LAYERS_M = (10, 30, 60)
STATIC_SPAN = 2.0
USE_DYNAMIC_FINE = True
CONUS: Box = (-125.5, 24.3, -66.8, 49.5)


class PlateError(ValueError):
    """An order's plate cannot be planned or built."""


class CoverageError(PlateError):
    """The 3DEP index query failed or printed no result."""


def conus_covered(bbox: Box) -> bool:
    w, s, e, n = bbox
    return w >= CONUS[0] and s >= CONUS[1] and e <= CONUS[2] and n <= CONUS[3]


def _transform_bbox(bbox: Box, src: str, dst: str) -> Box:
    """Sample all four edges before projecting: edges curve, so corners alone do not bound."""
    w, s, e, nn = bbox
    t = [i / 40 for i in range(41)]
    xs = [w + f * (e - w) for f in t] * 2 + [w] * 41 + [e] * 41
    ys = [s] * 41 + [nn] * 41 + [s + f * (nn - s) for f in t] * 2
    ox, oy = Transformer.from_crs(src, dst, always_xy=True).transform(xs, ys)
    return (float(min(ox)), float(min(oy)), float(max(ox)), float(max(oy)))


def project_bbox(bbox_lonlat: Box, epsg: int) -> Box:
    return _transform_bbox(bbox_lonlat, "EPSG:4326", f"EPSG:{epsg}")


def to_lonlat_bbox(bounds_m: Box, epsg: int, pad_m: float = 0.0) -> Box:
    x0, y0, x1, y1 = bounds_m
    return _transform_bbox((x0 - pad_m, y0 - pad_m, x1 + pad_m, y1 + pad_m),
                           f"EPSG:{epsg}", "EPSG:4326")


def _centred(cx: float, cy: float, w: float, h: float) -> Box:
    return (cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)


def nestled_frame(track_bounds_m: Box, aspect: float, fill: float = NESTLE_FILL) -> Box:
    minx, miny, maxx, maxy = track_bounds_m
    w = max((maxx - minx) / fill, (maxy - miny) / fill * aspect, MIN_FRAME_M)
    return _centred((minx + maxx) / 2.0, (miny + maxy) / 2.0, w, w / aspect)


def track_shares(track_bounds_m: Box, frame: Box) -> tuple[float, float]:
    return ((track_bounds_m[2] - track_bounds_m[0]) / (frame[2] - frame[0]),
            (track_bounds_m[3] - track_bounds_m[1]) / (frame[3] - frame[1]))


def track_fill(track_bounds_m: Box, frame: Box) -> float:
    return max(track_shares(track_bounds_m, frame))


def order_epsg(bbox: Box, aspect: float) -> int:
    """UTM zone of the tracks' centre, or CONUS Albers when the nestled frame exceeds 600 km."""
    utm = int(utm_epsg(bbox))
    frame = nestled_frame(project_bbox(bbox, utm), aspect)
    return ALBERS_EPSG if (frame[2] - frame[0]) > ALBERS_ABOVE_M else utm


def widen_frame(frame: Box, width_m: float) -> Box:
    w0, h0 = frame[2] - frame[0], frame[3] - frame[1]
    if width_m <= w0:
        return frame
    return _centred((frame[0] + frame[2]) / 2.0, (frame[1] + frame[3]) / 2.0,
                    width_m, width_m * h0 / w0)


def plate_bounds(frame: Box, margin: float = PLATE_MARGIN) -> Box:
    w, h = frame[2] - frame[0], frame[3] - frame[1]
    return (frame[0] - margin * w, frame[1] - margin * h,
            frame[2] + margin * w, frame[3] + margin * h)


def needed_resolution(frame: Box, print_w_in: float, dpi: float = DPI) -> float:
    return (frame[2] - frame[0]) / (print_w_in * dpi)


def _nice_grid(need_m: float, finest: int) -> float:
    if need_m < STATIC_LAYERS_M[0]:
        return max(float(finest), math.floor(need_m * 4) / 4.0)
    step = 5.0 if need_m < 100 else 10.0 if need_m < 500 else 50.0
    return step * math.floor(need_m / step)


type Coverage = Mapping[int, float] | Mapping[str, float] | Mapping[int | str, float]


def reference_share(coverage: Coverage) -> float:
    """Best share among layers <= 10 m (US-only), else best share of any layer present."""
    by_m = {int(r): float(s) for r, s in coverage.items()}
    us = [s for r, s in by_m.items() if r <= 10]
    return max(us) if us else max(by_m.values())


def choose_grid(need_m: float, coverage: Coverage) -> dict[str, Any]:
    """Pick the DEM grid and 3DEP source layer for `need_m`. Prefers covered static tiles
    (10 or 30 m; 60 m is Alaska-only) within STATIC_SPAN over the dynamic WMS."""
    eligible = {int(r): float(s) for r, s in coverage.items()
                if USE_DYNAMIC_FINE or int(r) in STATIC_LAYERS_M}
    if not eligible:
        raise PlateError("No 3DEP elevation layer reports any coverage for this ground.")
    best = reference_share(eligible)
    if best < US_SHARE_MIN:
        raise PlateError("Most of this plate has no US elevation data (ocean or "
                         "across a border). Frame the tracks tighter or choose a "
                         "smaller print.")
    covered = sorted(r for r, s in eligible.items() if s >= best - COVERAGE_TOLERANCE)
    finest = covered[0]
    if finest > need_m:
        up = finest / need_m
        return {"grid_m": float(finest), "layer_m": finest, "upsample": up,
                "widen": up > MAX_UPSAMPLE, "us_share": best}
    static = max((L for L in STATIC_LAYERS_M[:-1]
                  if L in covered and L <= need_m <= STATIC_SPAN * L), default=None)
    if static is not None:
        return {"grid_m": float(static), "layer_m": static,
                "upsample": 1.0, "widen": False, "us_share": best}
    grid = _nice_grid(need_m, finest)
    uncovered_static = grid in STATIC_LAYERS_M and int(grid) not in covered
    grid = _nice_grid(grid - 1e-6, finest) if uncovered_static else grid
    layer = int(grid) if grid in STATIC_LAYERS_M and not uncovered_static else finest
    return {"grid_m": grid, "layer_m": layer, "upsample": 1.0, "widen": False, "us_share": best}


def widen_for_upsample(frame: Box, layer_m: float, print_w_in: float, dpi: float = DPI) -> Box:
    """Grow frame until layer_m is within MAX_UPSAMPLE (1e-6 headroom for float round-trip)."""
    return widen_frame(frame, layer_m / MAX_UPSAMPLE * print_w_in * dpi * (1.0 + 1e-6))


def _scale_band(frame: Box, print_h_in: float, band_h_in: float, side: str,
                *, invert: bool = False) -> Box:
    if band_h_in <= 0:
        return (frame[0], frame[1], frame[2], frame[3])
    if print_h_in <= band_h_in:
        raise PlateError(f"A {band_h_in:.2f} in photo band does not fit a "
                         f"{print_h_in:g} in tall print.")
    ratio = (print_h_in - band_h_in) / print_h_in
    factor = ratio if invert else 1.0 / ratio
    w, h = (frame[2] - frame[0]) * factor, (frame[3] - frame[1]) * factor
    cy = frame[3] - h / 2.0 if side == "bottom" else frame[1] + h / 2.0
    return _centred((frame[0] + frame[2]) / 2.0, cy, w, h)


def band_frame(frame: Box, print_h_in: float, band_h_in: float, side: str) -> Box:
    """Grow `frame` to add `band_h_in` on `side`, keeping the opposite edge fixed."""
    return _scale_band(frame, print_h_in, band_h_in, side)


def unband_frame(frame: Box, print_h_in: float, band_h_in: float, side: str) -> Box:
    """Inverse of band_frame."""
    return _scale_band(frame, print_h_in, band_h_in, side, invert=True)


def photo_plan_frame(frame: Box, print_h_in: float, band_h_in: float, side: str) -> Box:
    """Union of open `frame` and its band frame on `side`, so one plate serves both layouts."""
    grown = band_frame(frame, print_h_in, band_h_in, side)
    return (min(frame[0], grown[0]), min(frame[1], grown[1]),
            max(frame[2], grown[2]), max(frame[3], grown[3]))


def curated_fit(track_bbox_lonlat: Box, aspect: float, print_w_in: float,
                regions: Sequence[Mapping[str, Any]],
                grow: Callable[[Box], Box] | None = None) -> dict[str, Any] | None:
    """First curated plate holding the frame's plate_bounds at <= need_m with no upsampling."""
    for r in regions:
        epsg = int(str(r["crs"]).split(":")[1])
        frame = nestled_frame(project_bbox(track_bbox_lonlat, epsg), aspect)
        need = needed_resolution(frame, print_w_in)
        plate = plate_bounds(grow(frame) if grow else frame)
        b = r["bounds"]
        if (plate[0] >= b[0] and plate[1] >= b[1] and plate[2] <= b[2] and plate[3] <= b[3]
                and r["native_resolution_m"] <= need):
            return {"region": r, "frame": frame, "need_m": need, "epsg": epsg}
    return None
