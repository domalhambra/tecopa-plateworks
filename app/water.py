# app/water.py
"""Water cartography and dry lakes (playas), painted over relief and under tracks.

Lakes are either filled flat (at `water_depth == 0`, preserving PIL's exact polygon blend)
or graded from a pale littoral shelf to deeper open water using a decimated distance field
at a fixed ground resolution so proof and final agree. Rivers taper upstream to downstream
between adjacent Strahler orders. Playas are drawn as stippled salt ground with a broken
edge, never as water."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import Any, NamedTuple

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw
from scipy.ndimage import distance_transform_edt

from app.canvas import Canvas, Point
from app.relief import _resize_to
from app.spec import CompositionSpec

type Floats = NDArray[np.floating[Any]]
type Pixels = NDArray[np.uint8]
type Mask = NDArray[np.bool_]
type Ring = list[Point]
type RGB = tuple[int, int, int]

WATER_FILL: RGB = (104, 128, 134)
WATER_SHORELINE: RGB = (74, 96, 102)
SHORELINE_PT = 0.5
RIVER_COLOR: RGB = (92, 118, 126)
RIVER_BASE_PT = 0.7             # width of an order-3 river, in points
RIVER_STEP_PT = 0.5             # extra width per stream order above 3
RIVER_MAX_PT = 3.0

WATER_SHALLOW: RGB = (150, 174, 178)
WATER_DEEP: RGB = (70, 96, 112)
VIGNETTE_REACH_M = 900.0        # ground distance over which shelf -> deep completes
VIGNETTE_GAMMA = 0.75           # < 1 holds the pale band tight against the shore
VIGNETTE_GRID_M = 40.0          # fixed ground cell for bounded, dpi-stable EDT

PLAYA_FILL: RGB = (236, 231, 219)
PLAYA_SPECK: RGB = (176, 166, 148)
PLAYA_FILL_ALPHA = 0.55
PLAYA_SPECK_ALPHA = 0.5
PLAYA_SPECK_COVER = 0.30
PLAYA_SPECK_CELL_PT = 2.2       # paper-space stipple ruling, points
PLAYA_SPECK_R_PT = 0.42
PLAYA_SPECK_JITTER = 0.7
PLAYA_EDGE_PT = 0.5
PLAYA_DASH_PT = 3.0
PLAYA_GAP_PT = 2.4
PLAYA_EDGE_INK: RGB = (108, 100, 86)  # darker than both salt ground and surrounding relief


class River(NamedTuple):
    line: list[Point]
    order: int


def _coords(row: Mapping[str, Any], canvas: Canvas) -> list[Point]:
    return [canvas.at(float(x), float(y)) for x, y, *_ in row.get("coords") or ()]


def parse_rings(data: Mapping[str, Any], key: str, canvas: Canvas) -> list[Ring]:
    return [pts for row in data.get(key, ()) if len(pts := _coords(row, canvas)) >= 3]


def _rivers(data: Mapping[str, Any], canvas: Canvas) -> list[River]:
    return [River(pts, int(row.get("order", 3)))
            for row in data.get("rivers", ()) if len(pts := _coords(row, canvas)) >= 2]


def _mask(rings: Sequence[Ring], size: tuple[int, int]) -> Mask:
    buf = Image.new("1", size, 0)
    d = ImageDraw.Draw(buf)
    for pts in rings:
        d.polygon(pts, fill=1)
    return np.asarray(buf, dtype=bool)


def _blend(arr: Pixels, sel: Any, colour: RGB | Floats, alpha: float) -> None:
    """Alpha-blend `colour` onto the selected RGBA pixels of `arr` in place."""
    px = arr[sel][:, :3].astype(np.float32)
    px *= 1.0 - alpha
    px += np.asarray(colour, np.float32) * alpha
    np.clip(px, 0, 255, out=px)
    chunk = arr[sel]
    chunk[:, :3] = px.astype(np.uint8)
    arr[sel] = chunk


def dash_segments(pts: Sequence[Point], dash_px: float,
                  gap_px: float) -> list[tuple[Point, Point]]:
    """Arc-length dash segments along a closed ring. Every step advances by at least one
    float so non-binary dash periods cannot stall the walk."""
    period = max(1e-6, dash_px + gap_px)
    carry, out = 0.0, []
    for (x0, y0), (x1, y1) in pairwise((*pts, pts[0])):
        seg = math.hypot(x1 - x0, y1 - y0)
        s = 0.0
        while s < seg:
            phase = (carry + s) % period
            if phase < dash_px:
                run = min(dash_px - phase, seg - s)
                t0, t1 = s / seg, (s + run) / seg
                out.append(((x0 + (x1 - x0) * t0, y0 + (y1 - y0) * t0),
                            (x0 + (x1 - x0) * t1, y0 + (y1 - y0) * t1)))
            else:
                run = period - phase
            s = max(s + run, math.nextafter(s, math.inf))
        carry = (carry + seg) % period
    return out


def speck_dots(px_x: NDArray[Any], px_y: NDArray[Any], seed: int,
               canvas: Canvas) -> Mask:
    """Which pixels fall inside a jittered paper-space stipple dot. Sized from the full
    sheet so a cell's dot does not shift with the pan's extent."""
    cell = max(1.0, canvas.pt(PLAYA_SPECK_CELL_PT))
    ix = np.floor(px_x / cell).astype(np.int32)
    iy = np.floor(px_y / cell).astype(np.int32)
    nx, ny = int(canvas.width // cell) + 2, int(canvas.height // cell) + 2
    jx, jy, keep = np.random.default_rng(int(seed) ^ 0x51A17).random(
        (3, ny, nx), dtype=np.float32)
    dx = (ix + (0.5 + (jx[iy, ix] - 0.5) * PLAYA_SPECK_JITTER)) * cell - px_x
    dy = (iy + (0.5 + (jy[iy, ix] - 0.5) * PLAYA_SPECK_JITTER)) * cell - px_y
    r = max(0.5, canvas.pt(PLAYA_SPECK_R_PT))
    hit: Mask = (keep[iy, ix] < PLAYA_SPECK_COVER) & (dx * dx + dy * dy <= r * r)
    return hit


def playa(img: Image.Image, data: Mapping[str, Any] | None,
          spec: CompositionSpec, canvas: Canvas) -> Image.Image:
    """Stipple dry lakes with a pale salt fill, seeded speckle and broken edge."""
    if not data:
        return img
    pans = parse_rings(data, "playas", canvas)
    mask = _mask(pans, (canvas.width, canvas.height))
    if not mask.any():
        return img
    arr = np.array(img)
    pan_y, pan_x = np.nonzero(mask)
    speck = speck_dots(pan_x, pan_y, spec.seed, canvas)
    _blend(arr, (pan_y, pan_x), PLAYA_FILL, PLAYA_FILL_ALPHA)
    _blend(arr, (pan_y[speck], pan_x[speck]), PLAYA_SPECK, PLAYA_SPECK_ALPHA)
    out = Image.fromarray(arr, "RGBA")
    d = ImageDraw.Draw(out, "RGBA")
    edge_w = canvas.stroke(PLAYA_EDGE_PT)
    dash_px, gap_px = canvas.pt(PLAYA_DASH_PT), canvas.pt(PLAYA_GAP_PT)
    for pts in pans:
        for seg in dash_segments(pts, dash_px, gap_px):
            d.line(seg, fill=(*PLAYA_EDGE_INK, 255), width=edge_w)
    return out


def depth_field(lakes: Sequence[Ring], canvas: Canvas) -> tuple[Mask, Floats]:
    """`(mask, t)` for the sheet's lakes: `t` runs 0 at the shore to 1 at `VIGNETTE_REACH_M`
    inland, measured on a fixed ground grid so proof and final match."""
    west, _, east, _ = canvas.crop
    span_m = east - west
    k = max(1.0, VIGNETTE_GRID_M / (span_m / canvas.width))
    sw, sh = max(2, round(canvas.width / k)), max(2, round(canvas.height / k))
    scaled = [[(x * sw / canvas.width, y * sh / canvas.height) for x, y in pts]
              for pts in lakes]
    small = _mask(scaled, (sw, sh))
    if not small.any():
        empty = np.zeros((canvas.height, canvas.width), np.float32)
        return empty.astype(bool), empty
    t_small = distance_transform_edt(small).astype(np.float32) * (span_m / sw)
    t_small /= VIGNETTE_REACH_M
    np.clip(t_small, 0.0, 1.0, out=t_small)
    t_small **= VIGNETTE_GAMMA
    t: Floats = _resize_to(  # type: ignore[no-untyped-call]  # app.relief is legacy
        t_small, (canvas.height, canvas.width)).astype(np.float32)
    np.clip(t, 0.0, 1.0, out=t)
    mask = _mask(lakes, (canvas.width, canvas.height))
    t *= mask
    return mask, t


def vignette(img: Image.Image, lakes: Sequence[Ring],
             canvas: Canvas, depth: float) -> Image.Image:
    """Composite the depth-graded lake body over the selected water pixels only."""
    mask, t = depth_field(lakes, canvas)
    if not mask.any():
        return img
    arr = np.array(img)
    tv = t[mask].astype(np.float32)[:, None]
    del t
    shallow = np.array(WATER_SHALLOW, np.float32)
    deep = np.array(WATER_DEEP, np.float32)
    flat = np.array(WATER_FILL, np.float32)
    graded = shallow * (1.0 - tv) + deep * tv
    graded *= depth
    graded += flat * (1.0 - depth)
    _blend(arr, mask, graded, 235.0 / 255.0)
    return Image.fromarray(arr, "RGBA")


def river_width_pt(order: int) -> float:
    return min(RIVER_MAX_PT, RIVER_BASE_PT + RIVER_STEP_PT * max(0, order - 3))


def river_taper_pt(order: int) -> tuple[float, float]:
    """`(upstream_pt, downstream_pt)` so a reach joins the order below without a step."""
    return river_width_pt(order - 1), river_width_pt(order)


def _draw_river(d: ImageDraw.ImageDraw, river: River, canvas: Canvas) -> None:
    w0_pt, w1_pt = river_taper_pt(river.order)
    ink = (*RIVER_COLOR, 255)
    seg = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in pairwise(river.line)]
    total = sum(seg)
    if w0_pt == w1_pt or total <= 0:
        d.line(river.line, fill=ink, width=canvas.stroke(w1_pt), joint="curve")
        return
    w0, w1 = canvas.pt(w0_pt), canvas.pt(w1_pt)
    run = 0.0
    for i, s in enumerate(seg):
        mid = (run + s / 2) / total
        w = max(1, round(w0 + (w1 - w0) * mid))
        d.line([river.line[i], river.line[i + 1]], fill=ink, width=w)
        if i and w > 2:
            x, y = river.line[i]
            rr = w / 2.0
            d.ellipse([x - rr, y - rr, x + rr, y + rr], fill=ink)
        run += s


def draw(img: Image.Image, hydro: Mapping[str, Any] | None,
         spec: CompositionSpec, canvas: Canvas) -> Image.Image:
    """Composite lakes (flat or depth-graded) and order-weighted rivers onto `img`."""
    if not hydro:
        return img
    lakes = parse_rings(hydro, "lakes", canvas)
    depth = spec.water_depth
    if depth > 0:
        img = vignette(img, lakes, canvas, depth)
        fill: tuple[int, int, int, int] | None = None
    else:
        fill = (*WATER_FILL, 235)
    d = ImageDraw.Draw(img, "RGBA")
    sw = canvas.stroke(SHORELINE_PT)
    for pts in lakes:
        d.polygon(pts, fill=fill, outline=(*WATER_SHORELINE, 255), width=sw)
    for river in _rivers(hydro, canvas):
        _draw_river(d, river, canvas)
    return img
