# app/render.py
"""One spec to one picture: the ground, the place names, the route, then everything over it.

A film paints the ground once and inks each frame on it (app/timelapse.py), through the same
functions, so its last frame is the poster."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw

from app import cachekeys, fonts, furniture, looks, markers, photopaint, placenames, route, terrain
from app import panels as panel_geo
from app.basecache import BaseCache
from app.canvas import Box, Rect, Sheet
from app.spec import CompositionSpec
from app.terrain import Plate

type Floats = NDArray[np.floating[Any]]
type Pixels = NDArray[np.uint8]

looks.register()                # the shipped relief passes
NO_CACHE = BaseCache(0)


def _ground(sheet: Sheet, plate: Plate, cache: BaseCache) -> Image.Image:
    """The ground, from the cache when there is one. A caller's own water or names are not in
    the key, so they are never cached. The alpha is kept: a name over a lake reads it."""
    paint, canvas = sheet.paint, sheet.canvas
    if not (cache.enabled and plate.is_folder_only):
        return terrain.paint(paint, canvas, plate)
    key = cachekeys.ground(paint, canvas.dpi, plate)
    kept: Pixels | None = cache.get(key)
    if kept is None:
        kept = np.array(terrain.paint(paint, canvas, plate))
        kept.flags.writeable = False            # a write downstream must fail, not spoil it
        cache.put(key, kept, kept.nbytes)
    return Image.fromarray(np.array(kept), "RGBA")


def base(sheet: Sheet, plate: Plate, cache: BaseCache = NO_CACHE) -> tuple[Pixels, Floats]:
    """Everything under the route, and its lightness, which picks each marker's ring."""
    img = _ground(sheet, plate, cache)
    if sheet.paint.labels:
        names = placenames.candidates(plate.labels, plate.hydro, sheet.canvas)
        img = placenames.draw(img, names, sheet.paint, sheet.canvas, sheet.trim)
    rgb = np.asarray(img.convert("RGB"))
    return rgb, (0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]) / 255.0


def _strands(sheet: Sheet, plate: Plate, cache: BaseCache) -> list[route.Strand]:
    paint, canvas = sheet.paint, sheet.canvas
    key = cachekeys.ink(paint, canvas.dpi, plate) if cache.enabled else ""
    strands: list[route.Strand] | None = cache.get(key)
    if strands is None:
        strands = route.strands(paint, canvas, route.journeys(paint),
                                route.track_colours(paint, plate.folder, plate.cfg))
        cache.put(key, strands, sum(strand.nbytes for strand in strands))
    return strands


def _watermark(img: Image.Image, text: str, frames: list[Box]) -> None:
    d = ImageDraw.Draw(img, "RGBA")
    for frame in frames:
        font = fonts.font(max(24, round(frame.width * 0.09)))
        left, top, right, _ = font.getbbox(text)
        d.text((frame.x0 + (frame.width - (right - left)) / 2 - left,
                frame.y0 + frame.height * 0.24 - top), text, fill=(255, 255, 255, 80), font=font)


def overlays(img: Image.Image, sheet: Sheet, lum: Floats, *,
             profile: tuple[Floats, Floats] | None = None, watermark: str = "") -> Image.Image:
    """Everything over the route: markers, photos, the furniture and a proof's watermark."""
    spec, canvas, trim = sheet.spec, sheet.canvas, sheet.trim
    frames = [Box(*frame) for frame in panel_geo.frame_rects_px(spec, canvas.dpi, trim)]
    first = Box(*panel_geo.furniture_trim_px(spec, canvas.dpi, trim))
    corner = furniture.stack(spec, canvas, first)
    img = markers.draw(img, spec, canvas, lum)
    img = photopaint.draw(img, spec, canvas, trim)
    if spec.profile:
        strip = furniture.profile_rect(spec, canvas, first, corner)
        img = furniture.draw_profile(img, canvas, strip, profile)
    for frame in frames if spec.keyline else ():
        img = furniture.draw_keyline(img, canvas, frame)
    img = furniture.draw_compass(img, corner)
    img = furniture.draw_title_block(img, corner)
    if panel_geo.is_set(spec):
        img = furniture.draw_panel_marks(img, furniture.panel_marks(spec, canvas, frames))
    if watermark:
        _watermark(img, watermark, frames)
    return img.convert("RGB")


def rasterize(  # noqa: PLR0913  # the one way in, called by name from everywhere
        spec: CompositionSpec, dpi: float, region_dir: str, *, watermark: bool = False,
        hydro: Mapping[str, Any] | None = None, cfg: Mapping[str, Any] | None = None,
        labels: Mapping[str, Any] | None = None, base_cache: BaseCache = NO_CACHE,
        ink_cache: BaseCache = NO_CACHE, watermark_text: str = "PROOF") -> Image.Image:
    """Paint `spec` at `dpi`. The same spec, seed and build give the same bytes."""
    spec.validate(dpi)
    sheet, plate = Sheet.of(spec, dpi), Plate(region_dir, cfg, hydro, labels)
    rgb, lum = base(sheet, plate, base_cache)
    img = route.draw(rgb, sheet.paint, sheet.canvas, route.journeys(sheet.paint),
                     _strands(sheet, plate, ink_cache))
    return overlays(img, sheet, lum, profile=route.profile(sheet.paint, region_dir, plate.cfg),
                    watermark=watermark_text if watermark else "")


@dataclass(frozen=True, slots=True)
class Occupancy:
    """What a photo in open ground must stay off. `route` is True on the drawn route and the
    clear air beside it, and `rects` are the boxes a place name stays off too."""
    size_px: tuple[int, int]
    route: NDArray[np.bool_]
    rects: list[Rect]
    dpi: float
    trim_px: Box | None = None


def occupancy(spec: CompositionSpec, dpi: float) -> Occupancy:
    """The sheet `rasterize` would fill, for the photo layout. No relief is painted."""
    sheet = Sheet.of(spec, dpi)
    paint, canvas = sheet.paint, sheet.canvas
    width = (route.ribbon_px(paint, canvas, worn=len(route.journeys(paint)) >= 2)
             + 2 * round(photopaint.ROUTE_CLEARANCE_IN * dpi))
    drawn = route.coverage(canvas, paint.tracks, [list(range(len(paint.tracks)))], width)
    return Occupancy((canvas.width, canvas.height), drawn > placenames.ON_ROUTE,
                     placenames.sheet_keepout(spec, canvas, sheet.trim), dpi, sheet.trim)
