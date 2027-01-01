# app/contours.py
"""Elevation contours over the relief, under water and tracks.

Minor lines sit at a conventional interval that tracks both map scale and local relief;
every fifth level is drawn slightly firmer as an index line. Blending runs in row bands
in its own float buffer so a 300 dpi sheet never allocates full-sheet RGB temporaries."""
from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray

from app.canvas import Canvas
from app.relief import _bands, _fill_nan, _fits
from app.spec import CompositionSpec

type Floats = NDArray[np.floating[Any]]
type Pixels = NDArray[np.uint8]

CONTOUR_INK = (54, 40, 30)
CONTOUR_MINOR_OPACITY = 0.32
CONTOUR_INDEX_OPACITY = 0.55
CONTOUR_MINOR_PT = 0.45
CONTOUR_INDEX_PT = 0.8
CONTOUR_MAX_LINES = 26          # local-relief cap across a crop
CONTOUR_SCALE_FRAC = 0.05       # interval floor as a fraction of ground metres per inch
CONTOUR_STEPS = (5, 10, 20, 25, 50, 100, 200, 250, 500, 1000)


def interval(range_m: float, ground_m_per_in: float) -> int:
    """The finest conventional interval that is at least `CONTOUR_SCALE_FRAC` of the
    ground-per-inch and stays within `CONTOUR_MAX_LINES` over `range_m`."""
    floor = CONTOUR_SCALE_FRAC * ground_m_per_in
    for iv in CONTOUR_STEPS:
        if iv >= floor and range_m / iv <= CONTOUR_MAX_LINES:
            return iv
    return 2000


def distance(elev: Floats, step: int) -> tuple[Floats, NDArray[np.int64]]:
    """(distance in pixels to the nearest contour level, nearest level index).
    Dividing by |gradient| keeps screen width constant across slopes and leaves flat
    ground uninked even when it sits on a contour level."""
    t = elev / float(step)
    f = np.abs(t - np.round(t))
    gy, gx = np.gradient(t)
    g = np.hypot(gx, gy)
    del gy, gx                  # 8 bytes a pixel, dead before the next two planes
    with np.errstate(divide="ignore", invalid="ignore"):
        d_px: Floats = np.where(g > 1e-6, f / g, np.inf)
    return d_px, np.round(t).astype(np.int64)


def draw(rgb: Pixels, elev_core: Floats, spec: CompositionSpec, canvas: Canvas) -> Pixels:
    """Composite elevation contours over `rgb` without mutating it."""
    elev: Floats = _fill_nan(  # type: ignore[no-untyped-call]  # app.relief is legacy
        np.array(elev_core, dtype="float32", copy=True))
    rng = float(elev.max() - elev.min())
    if rng < 1.0:
        return rgb
    iv = interval(rng, (spec.crop[2] - spec.crop[0]) / spec.print_w_in)
    d_px, levels = distance(elev, iv)
    # Drop each plane at its last reader so the blend holds only the sheet and alpha.
    del elev
    a_minor = np.clip(1.0 - d_px / max(canvas.pt(CONTOUR_MINOR_PT), 0.5), 0.0, 1.0)
    a_index = np.clip(1.0 - d_px / max(canvas.pt(CONTOUR_INDEX_PT), 0.5), 0.0, 1.0)
    del d_px
    is_index = levels % 5 == 0
    del levels
    alpha = np.where(is_index, a_index * CONTOUR_INDEX_OPACITY,
                     a_minor * CONTOUR_MINOR_OPACITY)[..., None].astype(np.float32)
    del a_minor, a_index, is_index
    ink = np.array(CONTOUR_INK, np.float32) / 255.0
    img = rgb.astype(np.float32)
    img /= 255.0
    if _fits(alpha.shape[:2] + (3,), img):  # type: ignore[no-untyped-call]  # app.relief is legacy
        for rows in _bands(img.shape[0]):  # type: ignore[no-untyped-call]  # app.relief is legacy
            ib = img[rows]
            ib *= 1 - alpha[rows]
            ib += ink[None, None, :] * alpha[rows]
    else:
        img = img * (1 - alpha) + ink[None, None, :] * alpha
    np.clip(img, 0, 1, out=img)
    img *= 255
    out: Pixels = img.astype(np.uint8)
    return out
