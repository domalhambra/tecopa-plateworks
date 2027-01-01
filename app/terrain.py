# app/terrain.py
"""The painted ground: relief, contours and water, from a plate's files.

Nothing here reads the route, the names or the furniture, so a proof can keep this layer while
any of those change (app/cachekeys.py)."""
from __future__ import annotations

import functools
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

import numpy as np
import rasterio
from numpy.typing import NDArray
from PIL import Image
from rasterio.enums import Resampling
from rasterio.windows import from_bounds
from scipy.ndimage import gaussian_filter

from app import contours, water
from app.canvas import Canvas, Rect
from app.relief import (
    BIOME_TINT,
    TEXTURE_RADIUS_M,
    VALLEY_RADIUS_M,
    relief_extras,
    shaded_relief,
)
from app.spec import CompositionSpec, OffDemError

type Floats = NDArray[np.floating[Any]]
type Asset = Mapping[str, Any]

MARGIN_FRAC = 0.06              # ground read past the frame, so its shadows fall into it
MAX_OFF_DEM = 0.01              # a sliver of missing elevation is repaired; more is refused
PROBE_PX = 384                  # coverage is judged on one grid, so a proof and a final agree
DEPTH_FROM = 150_000.0          # map scale where the terrain-depth look starts
DEPTH_FULL = 430_000.0
SHADOW_SAMPLES_PER_IN = 96.0
BIOME_BLUR_IN = 1.6 / 96.0      # softens the 30 m steps of the land cover


def _load(path: str) -> Asset:
    with open(path) as f:
        found: Asset = json.load(f)
    return found


def read_asset(folder: str, name: str) -> Asset | None:
    """One of a plate's JSON files, or None when it has none."""
    path = os.path.join(folder, name)
    return _load(path) if os.path.exists(path) else None


class Plate:
    """A region's folder. Each file is read once, when it is first needed. A caller can hand
    over its own settings, water or names in place of the folder's."""

    def __init__(self, folder: str, cfg: Asset | None = None, hydro: Asset | None = None,
                 labels: Asset | None = None) -> None:
        self.folder = folder
        self.cfg = _load(os.path.join(folder, "region.json")) if cfg is None else cfg
        self.is_folder_only = hydro is None and labels is None
        self._hydro, self._labels = hydro, labels

    @cached_property
    def hydro(self) -> Asset | None:
        return self._hydro if self._hydro is not None else read_asset(self.folder, "hydro.json")

    @cached_property
    def labels(self) -> Asset | None:
        return self._labels if self._labels is not None else read_asset(self.folder, "labels.json")

    @property
    def dem(self) -> str:
        return os.path.join(self.folder, self.cfg["dem_path"])

    @property
    def landcover(self) -> str:
        return os.path.join(self.folder, self.cfg.get("landcover_path", "landcover.tif"))


def _read(path: str, bounds: Rect, shape: tuple[int, int], resampling: Resampling,
          fill: float) -> Floats:
    with rasterio.open(path) as ds:
        found: Floats = ds.read(1, window=from_bounds(*bounds, transform=ds.transform),
                                out_shape=shape, resampling=resampling, boundless=True,
                                fill_value=fill)
    return found


def off_dem(plate: Plate, crop: Rect) -> float:
    """The share of the crop with no elevation data."""
    w, h = crop[2] - crop[0], crop[3] - crop[1]
    if w <= 0 or h <= 0:
        return 1.0
    shape = max(1, round(PROBE_PX * h / max(w, h))), max(1, round(PROBE_PX * w / max(w, h)))
    return float(np.isnan(_read(plate.dem, crop, shape, Resampling.nearest, np.nan)).mean())


@dataclass(frozen=True, slots=True)
class Window:
    """The frame and its margin. The margin is whole pixels, so the middle of anything read
    here is exactly the frame, and the elevation and the land cover lie on each other."""
    bounds: Rect
    shape: tuple[int, int]
    frame: tuple[slice, slice]

    @classmethod
    def around(cls, canvas: Canvas) -> Window:
        w, h, (west, south, east, north) = canvas.width, canvas.height, canvas.crop
        px, py = round(w * MARGIN_FRAC), round(h * MARGIN_FRAC)
        gx, gy = px * ((east - west) / w), py * ((north - south) / h)
        return cls((west - gx, south - gy, east + gx, north + gy), (h + 2 * py, w + 2 * px),
                   (slice(py, py + h), slice(px, px + w)))


def biome_layers(plate: Plate, window: Window, dpi: float) -> tuple[Floats, Floats] | None:
    """(tint, weight), 0..1, of the land cover. None on a plate that has none."""
    if not os.path.exists(plate.landcover):
        return None
    cover = _read(plate.landcover, window.bounds, window.shape, Resampling.nearest, 0)
    tint = np.zeros((*window.shape, 3), np.float32)
    weight = np.zeros(window.shape, np.float32)
    for kind, rgb in BIOME_TINT.items():
        here = cover == kind
        tint[here], weight[here] = rgb, 1.0
    # blur(tint * weight) / blur(weight): the classes blend, and bare ground stays untinted
    sigma = BIOME_BLUR_IN * dpi
    spread: Floats = gaussian_filter(weight, sigma)
    for channel in range(3):
        tint[..., channel] = gaussian_filter(tint[..., channel] * weight, sigma) / (spread + 1e-6)
    tint /= 255.0
    return tint, np.clip(spread, 0, 1, out=spread)


def depth(spec: CompositionSpec) -> float:
    """How much of the terrain-depth look this map scale takes: none for a county, all of it
    for a corridor. It reads the scale and not the pixels, so a proof and a final agree."""
    scale = (spec.crop[2] - spec.crop[0]) / (spec.print_w_in * 0.0254)
    t = min(1.0, max(0.0, (scale - DEPTH_FROM) / (DEPTH_FULL - DEPTH_FROM)))
    return t * t * (3.0 - 2.0 * t) * spec.terrain_depth


def shadow_res_m(spec: CompositionSpec) -> float:
    """Metres for each sample of the cast shadows: the same grid at every dpi."""
    return (spec.crop[2] - spec.crop[0]) / (spec.print_w_in * SHADOW_SAMPLES_PER_IN)


def _relief(spec: CompositionSpec, canvas: Canvas, plate: Plate) -> NDArray[np.uint8]:
    cfg, window = plate.cfg, Window.around(canvas)
    elev = _read(plate.dem, window.bounds, window.shape, Resampling.bilinear, np.nan)
    metres = (canvas.crop[2] - canvas.crop[0]) / canvas.width
    journey = spec.light_mode == "journey"
    rgb: NDArray[np.uint8] = shaded_relief(  # type: ignore[no-untyped-call]  # relief.py is legacy
        elev, res_m=metres, elev_min=cfg["elevation_min"], elev_max=cfg["elevation_max"],
        azimuth=cfg["light_azimuth"], altitude=cfg["light_altitude"], z_factor=cfg["z_factor"],
        seed=spec.seed, grain_strength=spec.grain_strength,
        grain_cell_px=max(1.0, spec.grain_cell_in * canvas.dpi),
        texture_radius_px=max(1.0, TEXTURE_RADIUS_M / metres),
        valley_radius_px=max(1.0, VALLEY_RADIUS_M / metres),
        # a function, so that the two planes live only inside the blend that reads them
        biome=functools.partial(biome_layers, plate, window, canvas.dpi) if spec.biome else None,
        depth=depth(spec), shadow=spec.shadow_strength, shadow_res_m=shadow_res_m(spec),
        sun_azimuth=spec.sun_azimuth_deg if journey else None,
        sun_altitude=spec.sun_altitude_deg if journey else None,
        golden=spec.golden_strength if journey else 0.0, extras=relief_extras(spec))  # type: ignore[no-untyped-call]  # relief.py is legacy
    rgb = rgb[window.frame]
    return contours.draw(rgb, elev[window.frame], spec, canvas) if spec.contours else rgb


def paint(spec: CompositionSpec, canvas: Canvas, plate: Plate) -> Image.Image:
    """The ground as an RGBA sheet. A lake is not quite opaque, so its bed shows through."""
    missing = off_dem(plate, canvas.crop)
    if missing > MAX_OFF_DEM:
        raise OffDemError(
            f"The selected frame extends past the available elevation data "
            f"({missing * 100:.0f}% of it has no DEM coverage). "
            f"Pan or shrink the crop to keep it inside the region.")
    hydro, crs = plate.hydro, plate.cfg["crs"]
    if hydro and (hydro.get("crs") or crs) != crs:
        raise ValueError(f"hydro CRS {hydro['crs']} != region CRS {crs}")
    img = Image.fromarray(_relief(spec, canvas, plate), "RGB").convert("RGBA")
    if spec.dry_lakes:                      # a dry lake is ground, so the water goes over it
        img = water.playa(img, read_asset(plate.folder, "playa.json"), spec, canvas)
    return water.draw(img, hydro, spec, canvas)
