# app/route.py
"""The route on the sheet: its journeys, its colours, its ink and its end pins.

A journey is one day's tracks: a device splits an outing at each pause. The ink is a gold
line on a light paper halo, so it separates from dark and from pale ground. A road
travelled on several days grows wider, like a desire path. With `track_weave` each journey
is its own cased strand instead, the newest on top.

A strand is stored only where it has ink, about 1% of a sheet, and it never reads the sheet
under it. That is why the proof loop can keep strands and lay them on any terrain."""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import rasterio
from numpy.typing import NDArray
from PIL import Image, ImageDraw
from rasterio.transform import rowcol
from rasterio.windows import Window
from scipy.ndimage import gaussian_filter

from app.canvas import Canvas, Point
from app.relief import grain
from app.spec import CompositionSpec

type Floats = NDArray[np.floating[Any]]
type Pixels = NDArray[np.uint8]
type Journey = list[int]                # indices into spec.tracks
type Ramp = tuple[tuple[float, tuple[int, int, int]], ...]

TRACK_INK = (214, 158, 58)              # desert gold
TRACK_CASING = (246, 240, 226)          # the paper halo under it
CASING_PAD_PT = 1.0                     # the halo's reach past the line
CASING_BLUR_PT = 1.0
INK_FEATHER_PT = 0.45
INK_FREQ_K = 2.5                        # one pass is near-solid
INK_GRAIN = 0.16
WORN_WIDTH_FACTOR = 1.6                 # the width repeat days grow toward
WORN_FREQ_K = 0.9
TERMINUS_INK = (54, 40, 30)
TERMINUS_RING = (246, 240, 226)

ELEVATION_RAMP: Ramp = ((0.0, (46, 110, 120)), (0.35, (86, 150, 92)), (0.65, (206, 168, 74)),
                        (0.85, (208, 120, 66)), (1.0, (238, 226, 200)))
GRADE_RAMP: Ramp = ((0.0, (70, 120, 176)), (0.5, (214, 158, 58)), (1.0, (188, 74, 60)))
# The grade that fills the ramp. Roads here run 2 to 8%, so 30% left them all one gold. It is
# fixed, so a new journey never repaints an old one.
GRADE_FULL_SCALE = 0.10
# One window over every sample point, unless it would be bigger than this.
DEM_WINDOW_MAX_PX = 64_000_000


# ---- journeys ----

def group_by_day(days: Sequence[str | None] | None, count: int) -> list[Journey]:
    """`count` tracks as journeys, in first-track order. A track with no day is its own."""
    groups: dict[tuple[str | None, int], Journey] = {}
    for i, day in enumerate(_padded(days, count)):
        groups.setdefault((day, -1 if day is not None else i), []).append(i)
    return list(groups.values())


def _padded(days: Sequence[str | None] | None, count: int) -> list[str | None]:
    return [*(days or []), *[None] * count][:count]


def journeys(spec: CompositionSpec) -> list[Journey]:
    return group_by_day(spec.track_days, len(spec.tracks))


def oldest_first(spec: CompositionSpec, groups: list[Journey]) -> list[Journey]:
    """By ISO day, then the undated ones. Ties keep their order."""
    days = _padded(spec.track_days, len(spec.tracks))
    return sorted(groups, key=lambda g: (not days[g[0]], days[g[0]] or ""))


# ---- what the elevation data says about a track ----

def elevations(ds: Any, xy: Floats) -> Floats:
    """The plate's own elevation at each point, NaN where it has none. It does not read the
    dpi, so the proof and the final agree."""
    out = np.full(len(xy), np.nan)
    rows, cols = (np.asarray(v).ravel() for v in rowcol(ds.transform, xy[:, 0], xy[:, 1]))
    on = (rows >= 0) & (rows < ds.height) & (cols >= 0) & (cols < ds.width)
    if not on.any():
        return out
    rows, cols = rows[on], cols[on]
    top, left = int(rows.min()), int(cols.min())
    height, width = int(rows.max()) + 1 - top, int(cols.max()) + 1 - left
    if height * width <= DEM_WINDOW_MAX_PX:
        out[on] = ds.read(1, window=Window(left, top, width, height))[rows - top, cols - left]
    else:
        out[on] = [value[0] for value in ds.sample(xy[on])]
    if ds.nodata is not None:
        out[out == ds.nodata] = np.nan
    return out


def _ramp(stops: Ramp, t: Floats) -> Pixels:
    """Each value's colour between its two stops. Values are clamped, and NaN is the first."""
    at, colour = (np.array(column, float) for column in zip(*stops, strict=True))
    t = np.clip(np.where(np.isfinite(t), t, 0.0), 0.0, 1.0)
    i = np.searchsorted(at[1:], t)
    f = (t - at[i]) / (at[i + 1] - at[i])
    mixed: Floats = colour[i] + (colour[i + 1] - colour[i]) * f[:, None]
    return np.rint(mixed).astype(np.uint8)


def _colours(spec: CompositionSpec, track: Floats, height: Floats,
             cfg: Mapping[str, Any]) -> Pixels:
    if spec.track_color_by == "elevation":
        low, high = cfg["elevation_min"], cfg["elevation_max"]
        colours = _ramp(ELEVATION_RAMP, (height - low) / (high - low + 1e-9))
    else:
        run = np.hypot(*np.diff(track, axis=0).T)
        grade = np.divide(np.diff(height), run, out=np.zeros_like(run), where=run > 1e-6)
        grade = np.concatenate([grade[:1] if len(grade) else np.zeros(len(track)), grade])
        colours = _ramp(GRADE_RAMP, 0.5 + 0.5 * np.clip(grade / GRADE_FULL_SCALE, -1.0, 1.0))
    colours[np.isnan(height)] = spec.track_rgb
    return colours


def track_colours(spec: CompositionSpec, region_dir: str,
                  cfg: Mapping[str, Any]) -> list[Pixels] | None:
    """A colour for each vertex by elevation or by grade, or None for the plain swatch."""
    if spec.track_color_by == "none" or not spec.tracks:
        return None
    with rasterio.open(os.path.join(region_dir, cfg["dem_path"])) as ds:
        tracks = [np.asarray(t, float) for t in spec.tracks]
        return [_colours(spec, t, elevations(ds, t), cfg) for t in tracks]


def profile(spec: CompositionSpec, region_dir: str,
            cfg: Mapping[str, Any]) -> tuple[Floats, Floats] | None:
    """(distance, elevation) in metres along all the tracks, end to end, for the strip."""
    if not spec.profile or not spec.tracks:
        return None
    tracks = [np.asarray(t, float) for t in spec.tracks]
    distance, start = [], 0.0
    for track in tracks:
        steps = np.hypot(*np.diff(track, axis=0).T)
        distance.append(np.concatenate([[0.0], np.cumsum(steps)]) + start)
        start = distance[-1][-1]
    with rasterio.open(os.path.join(region_dir, cfg["dem_path"])) as ds:
        return np.concatenate(distance), elevations(ds, np.concatenate(tracks))


# ---- ink ----

def coverage(canvas: Canvas, tracks: Sequence[Floats], groups: list[Journey],
             width_px: int) -> Floats:
    """How many journeys cover each pixel. One journey counts once, however often it crosses
    itself."""
    total = np.zeros((canvas.height, canvas.width), np.float32)
    for group in groups:
        layer = Image.new("L", (canvas.width, canvas.height), 0)
        draw = ImageDraw.Draw(layer)
        for i in group:
            if len(tracks[i]) >= 2:
                draw.line(canvas.line(tracks[i]), fill=255, width=width_px, joint="curve")
        total += np.asarray(layer, np.float32) / 255.0
    return total


def _worn(ink_px: int) -> int:
    return max(ink_px + 2, round(ink_px * WORN_WIDTH_FACTOR))


def ribbon_px(spec: CompositionSpec, canvas: Canvas, *, worn: bool = False) -> int:
    """The drawn width of the route, its halo included."""
    ink_px = canvas.stroke(spec.track_width_pt)
    return (_worn(ink_px) if worn else ink_px) + 2 * canvas.stroke(CASING_PAD_PT)


@dataclass(frozen=True, slots=True, eq=False)
class Strand:
    """One cased line, at the pixels it can change. `track_halo` and `track_max_darken` are
    applied when it is laid, so a cached strand serves every value of both."""
    at: NDArray[np.int32]               # flat pixel indices
    ink: Floats
    grain: Floats
    casing: Floats | None               # None when the halo is off
    colour: Floats | None               # None for the plain swatch

    def __post_init__(self) -> None:
        for array in self._arrays():
            array.flags.writeable = False       # the cache hands one strand to many renders

    def _arrays(self) -> list[NDArray[Any]]:
        every = (self.at, self.ink, self.grain, self.casing, self.colour)
        return [a for a in every if a is not None]

    @property
    def nbytes(self) -> int:
        return sum(a.nbytes for a in self._arrays())


def strands(spec: CompositionSpec, canvas: Canvas, groups: list[Journey],
            colours: list[Pixels] | None) -> list[Strand]:
    """The route in painting order: a strand for each journey when they weave, else one."""
    if not groups:
        return []
    weave = spec.track_weave and len(groups) >= 2
    parts = [[g] for g in oldest_first(spec, groups)] if weave else [groups]
    field = None if colours is None else _colour_field(spec, canvas, colours)
    shape = canvas.height, canvas.width
    tooth = np.clip(grain(shape, max(1.0, spec.grain_cell_in * canvas.dpi), INK_GRAIN, spec.seed),
                    0, 1).ravel()
    out = []
    for part in parts:
        ink, casing = _rasters(spec, canvas, part)
        at = np.flatnonzero(ink if casing is None else (ink != 0) | (casing != 0)).astype(np.int32)
        out.append(Strand(at, ink[at], tooth[at], None if casing is None else casing[at],
                          None if field is None else field[at]))
    return out


def _rasters(spec: CompositionSpec, canvas: Canvas,
             groups: list[Journey]) -> tuple[Floats, Floats | None]:
    """(ink opacity, halo coverage), flat. One journey is never worn, so it skips that work."""
    ink_px, worn = canvas.stroke(spec.track_width_pt), len(groups) >= 2

    def visits(width_px: int) -> Floats:
        return coverage(canvas, spec.tracks, groups, width_px)

    feather = max(0.3, canvas.pt(INK_FEATHER_PT))
    ink = 1.0 - np.exp(-INK_FREQ_K * gaussian_filter(visits(ink_px), feather))
    if worn:
        repeats = np.clip(gaussian_filter(visits(_worn(ink_px)), feather) - 1.0, 0.0, None)
        ink = np.maximum(ink, 1.0 - np.exp(-WORN_FREQ_K * repeats))
    if spec.track_halo <= 0:
        return ink.ravel(), None
    casing = np.clip(visits(ribbon_px(spec, canvas)), 0, 1)
    if worn:
        casing = np.maximum(casing, np.clip(visits(ribbon_px(spec, canvas, worn=True)) - 1, 0, 1))
    return ink.ravel(), gaussian_filter(casing, max(0.3, canvas.pt(CASING_BLUR_PT))).ravel()


def _colour_field(spec: CompositionSpec, canvas: Canvas, colours: list[Pixels]) -> Floats:
    """The ink colour of every pixel, as (N, 3): each segment in its end vertex's colour."""
    image = Image.new("RGB", (canvas.width, canvas.height), tuple(spec.track_rgb))
    draw, width = ImageDraw.Draw(image), canvas.stroke(spec.track_width_pt)
    for track, colour in zip(spec.tracks, colours, strict=True):
        line = canvas.line(track)
        for start, end, rgb in zip(line, line[1:], colour[1:].tolist(), strict=False):
            draw.line([start, end], fill=tuple(rgb), width=width, joint="curve")
    return (np.asarray(image, np.float32) / 255.0).reshape(-1, 3)


def ink(base: Pixels, spec: CompositionSpec, laid: list[Strand]) -> Pixels:
    """A new sheet with the strands over `base`. Only a strand's own pixels move. The ink
    blends toward its colour, because multiplying would turn gold to mud."""
    sheet = base.reshape(-1, 3).astype(np.float32) / 255.0
    swatch, paper = (np.array(c, np.float32) / 255.0 for c in (spec.track_rgb, TRACK_CASING))
    for strand in laid:
        under = sheet[strand.at]
        if strand.casing is not None:
            halo = (spec.track_halo * np.clip(strand.casing, 0, 1))[:, None]
            under = under * (1 - halo) + paper * halo
        opacity = (np.clip(strand.ink, 0.0, spec.track_max_darken) * strand.grain)[:, None]
        colour = swatch if strand.colour is None else strand.colour
        sheet[strand.at] = under * (1 - opacity) + colour * opacity
    inked: Pixels = (np.clip(sheet, 0, 1) * 255).astype(np.uint8)
    return inked.reshape(base.shape)


def _ends(spec: CompositionSpec, groups: list[Journey]) -> list[Point]:
    """The first and the last point of each journey. A pause in the middle has no pin."""
    drawn = [[spec.tracks[i] for i in g if len(spec.tracks[i]) >= 2] for g in groups]
    return [point for tracks in drawn if tracks for point in (tracks[0][0], tracks[-1][-1])]


def pins(img: Image.Image, spec: CompositionSpec, canvas: Canvas,
         groups: list[Journey]) -> Image.Image:
    """Draw a dark pin with a paper ring at each end of each journey, sized off the markers."""
    draw = ImageDraw.Draw(img, "RGBA")
    r = max(2.0, spec.marker_diameter_in * canvas.dpi * 0.21)
    for x, y in (canvas.at(*end) for end in _ends(spec, groups)):
        if canvas.holds((x, y)):
            draw.ellipse([x - r, y - r, x + r, y + r], fill=(*TERMINUS_INK, 255),
                         outline=(*TERMINUS_RING, 235), width=max(1, round(r * 0.45)))
    return img


def draw(base: Pixels, spec: CompositionSpec, canvas: Canvas, groups: list[Journey],
         laid: list[Strand]) -> Image.Image:
    """The sheet with the route and its pins, as RGBA. `base` is not changed, so a film can
    draw many frames on one."""
    return pins(Image.fromarray(ink(base, spec, laid), "RGB").convert("RGBA"), spec, canvas, groups)
