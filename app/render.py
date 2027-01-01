# app/render.py
from __future__ import annotations
import functools, hashlib, json, os
from dataclasses import dataclass, replace
import numpy as np
import rasterio
from rasterio.windows import from_bounds
from rasterio.enums import Resampling
from scipy.ndimage import gaussian_filter
from PIL import Image, ImageDraw
from app.spec import CompositionSpec, OffDemError
from app.relief import shaded_relief, TEXTURE_RADIUS_M, VALLEY_RADIUS_M
from app import contours, fonts, furniture, markers, photopaint, placenames, route, serialize, water
from app.canvas import Box, Canvas
from app import panels as panel_geo

MARGIN_FRAC = 0.06   # read a little past the crop so shadows entering the frame are correct
# Fabricated-terrain guard (invariant 5 / red-team V1-1): if more than this fraction
# of the crop itself has no DEM coverage, the crop overhangs real data and painting it
# would invent smooth terrain under real tracks -- refuse loudly instead. A sliver of
# interior nodata below this is repaired by relief._fill_nan.
MAX_OFFDEM_NAN_FRAC = 0.01
# The coverage is measured on a FIXED probe grid (not the output-resolution window), so
# the verdict is identical at proof (96 dpi) and final (300 dpi) -- one spec, one
# coverage verdict (invariant 1). Measuring on the DPI-scaled render window let a crop
# marginally overhanging the DEM pass the proof yet be rejected at the final.
OFFDEM_PROBE_PX = 384

def _pt_to_px(pt, dpi):  # points -> pixels
    return pt * dpi / 72.0

# ---- the spec side of the relief extension seam (see app/relief.py) ----
# A registered relief pass needs its knob, and its knob is a spec field. Rather than
# grow `_paint_base`'s shaded_relief() call by a parameter per module -- the edit the
# seam exists to avoid -- a module registers a reader here and the value arrives in
# `ReliefFrame.extras`. The registry ships EMPTY, so `_relief_extras` returns None and
# the call below is character-for-character the pre-seam one.
RELIEF_EXTRAS = {}

def relief_extra(name):
    """Register `fn(spec) -> value` as `frame.extras[name]` for every render."""
    def deco(fn):
        RELIEF_EXTRAS[name] = fn
        return fn
    return deco

def _relief_extras(spec):
    return {name: fn(spec) for name, fn in RELIEF_EXTRAS.items()} or None

# Terrain-depth ramp (v1.3, Dom): keyed to the DPI-INDEPENDENT map-scale denominator
# (ground metres per print metre), NOT gpp -- gpp varies with dpi, the scale does not,
# so proof and final share one depth value. 0 below ~1:150k (county scale, where the
# single-light look is already right and every relief test renders), full by ~1:430k
# (corridor scale). The Lassen proof/final MAD test sits at ~1:118k -> a strict no-op.
DEPTH_SCALE_LO = 150_000.0
DEPTH_SCALE_HI = 430_000.0

def _smoothstep(lo, hi, x):
    t = min(1.0, max(0.0, (x - lo) / (hi - lo)))
    return t * t * (3.0 - 2.0 * t)

def _terrain_depth(spec):
    """0..1 terrain-depth strength for this spec's map scale, times the client's
    terrain_depth multiplier. A pure function of the spec, so proof == final."""
    scale_denom = (spec.crop[2] - spec.crop[0]) / (spec.print_w_in * 0.0254)
    return _smoothstep(DEPTH_SCALE_LO, DEPTH_SCALE_HI, scale_denom) * spec.terrain_depth

# Cast-shadow working grid: shadows/AO are ray-marched on a grid whose GROUND
# resolution is a pure function of the spec (96 samples per print inch -- exactly the
# proof's own pixel grid), never the render DPI. The proof and the final therefore
# march the same terrain and their shadow masks agree by construction (invariant 1);
# the 300-dpi final also gets a ~3x smaller (cheaper) shadow computation for free.
SHADOW_GRID_SPI = 96.0

def _shadow_res_m(spec):
    """Ground metres per shadow-grid sample. A pure function of the spec."""
    return (spec.crop[2] - spec.crop[0]) / (spec.print_w_in * SHADOW_GRID_SPI)

def _padded_bounds(crop, out_w, out_h, pad_x, pad_y):
    """CRS bounds of the crop grown by integer-pixel pads. One definition shared by the
    DEM and landcover reads, so the two windows register by construction."""
    gx = (crop[2] - crop[0]) / out_w; gy = (crop[3] - crop[1]) / out_h
    return (crop[0] - pad_x*gx, crop[1] - pad_y*gy,
            crop[2] + pad_x*gx, crop[3] + pad_y*gy)

def _read_window(region_dir, cfg, crop, out_w, out_h):
    """Read the DEM for the crop (plus a margin) at the output resolution.
    rasterio picks the right overview level for us (the image pyramid)."""
    # Pad by an INTEGER number of output pixels and derive the big bounds from that
    # pad, so the trimmed central window maps to the crop exactly at every DPI
    # (a continuous margin + round() leaves a sub-pixel terrain/track offset).
    pad_x = round(out_w * MARGIN_FRAC); pad_y = round(out_h * MARGIN_FRAC)
    big = _padded_bounds(crop, out_w, out_h, pad_x, pad_y)
    with rasterio.open(os.path.join(region_dir, cfg["dem_path"])) as ds:
        win = from_bounds(*big, transform=ds.transform)
        elev = ds.read(1, window=win,
                       out_shape=(out_h + 2*pad_y, out_w + 2*pad_x),
                       resampling=Resampling.bilinear, boundless=True, fill_value=np.nan)
    ground_per_px = (crop[2]-crop[0]) / out_w
    return elev, pad_x, pad_y, ground_per_px

BIOME_EDGE_BLUR_PX96 = 1.6      # soften 30 m NLCD class edges (scaled by dpi)

def _biome_layers(region_dir, cfg, crop, pads, shape, dpi):
    """(tint01, weight01) aligned to the padded render window, from the region's
    baked NLCD landcover -- or None when the asset is absent (graceful fallback to
    the pure elevation tint). Same windowed-read discipline as the DEM, so the tint
    registers with the terrain by construction."""
    p = os.path.join(region_dir, cfg.get("landcover_path", "landcover.tif"))
    if not os.path.exists(p):
        return None
    from app.relief import BIOME_TINT
    pad_x, pad_y = pads
    out_h = shape[0] - 2 * pad_y
    out_w = shape[1] - 2 * pad_x
    big = _padded_bounds(crop, out_w, out_h, pad_x, pad_y)
    with rasterio.open(p) as ds:
        win = from_bounds(*big, transform=ds.transform)
        lc = ds.read(1, window=win, out_shape=shape,
                     resampling=Resampling.nearest, boundless=True, fill_value=0)
    tint = np.zeros(shape + (3,), np.float32)
    weight = np.zeros(shape, np.float32)
    for cls, rgb in BIOME_TINT.items():
        m = lc == cls
        tint[m] = rgb
        weight[m] = 1.0
    # soften class edges without bleeding tint into untinted ground:
    # blur(tint*weight)/blur(weight) is a weighted (normalized) blur
    sigma = BIOME_EDGE_BLUR_PX96 * dpi / 96.0
    wb = gaussian_filter(weight, sigma)
    safe = wb + 1e-6
    for ch in range(3):
        tint[..., ch] = gaussian_filter(tint[..., ch] * weight, sigma) / safe
    # `tint` and `wb` are this call's own planes and `safe` is already built from
    # `wb`, so both results are finished in place: the dividing and clipping copies
    # were 16 bytes a pixel on top of everything above.
    tint /= 255.0
    return tint, np.clip(wb, 0, 1, out=wb)

def _probe_dem(region_dir, cfg, rect):
    """Sample the DEM over `rect` (CRS metres) on a fixed probe grid so the values do
    not depend on the render DPI (the off-DEM verdict must be identical at
    proof and final -- invariant 1). Nearest resampling: presence and coarse level,
    not interpolated detail. Returns None for an empty rect."""
    cw, ch = rect[2] - rect[0], rect[3] - rect[1]
    if cw <= 0 or ch <= 0:
        return None
    if cw >= ch:
        pw, ph = OFFDEM_PROBE_PX, max(1, round(OFFDEM_PROBE_PX * ch / cw))
    else:
        ph, pw = OFFDEM_PROBE_PX, max(1, round(OFFDEM_PROBE_PX * cw / ch))
    with rasterio.open(os.path.join(region_dir, cfg["dem_path"])) as ds:
        win = from_bounds(*rect, transform=ds.transform)
        return ds.read(1, window=win, out_shape=(ph, pw),
                       resampling=Resampling.nearest, boundless=True, fill_value=np.nan)

def _offdem_fraction(region_dir, cfg, crop):
    """Fraction of the crop (margin excluded) with no DEM coverage, on the fixed probe
    grid (invariant 5)."""
    probe = _probe_dem(region_dir, cfg, crop)
    if probe is None:
        return 1.0
    return float(np.isnan(probe).mean())


def _load_region_json(region_dir, name):
    """A region asset, or None when the plate doesn't carry it. Closed explicitly:
    the old `json.load(open(p))` leaked the handle to the garbage collector, and a
    film or a wallpaper bundle re-reads these once per frame / per device."""
    p = os.path.join(region_dir, name)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)

def _load_hydro(region_dir):
    return _load_region_json(region_dir, "hydro.json")

def _load_labels(region_dir):
    return _load_region_json(region_dir, "labels.json")

def _load_playa(region_dir):
    """The plate's dry lakes, or None on a plate that has no playa.json (every
    mountain plate, and every plate baked before the sidecar existed)."""
    return _load_region_json(region_dir, "playa.json")

# The compose->rasterize seam, split into three stages so a time-lapse can paint the
# static base ONCE and re-ink only the route per frame. rasterize = base -> journey(all
# journeys) -> overlays, byte-identical to the pre-split single function (invariant 1);
# app/timelapse.py reuses the same three stages so a film's last frame is pixel-equal
# to the still poster.

def _luminance(rgb):
    """The marker-contrast luminance plane of a painted sheet (Rec. 709 weights). ONE
    definition, because it is now computed in two places: at the end of a cold
    _paint_base, and again from a CACHED base. It is a pure function of the pixels, so
    recomputing on a cache hit is byte-identical -- and far cheaper than storing a
    float64 plane ~2.7x the size of the uint8 sheet it derives from."""
    return (0.2126*rgb[...,0] + 0.7152*rgb[...,1] + 0.0722*rgb[...,2]) / 255.0


def _paint_terrain(spec: CompositionSpec, dpi: int, region_dir: str, cfg: dict,
                   hydro=None):
    """Everything UNDER the place names: the off-DEM guard, relief, contours
    and the water.

    Split out of `_paint_base` so the base cache can store the sheet *before* labels
    are drawn. Labels are only 2-3% of the base, but they read the sheet furniture
    (via `_label_keepout`) and, in smart mode, the drawn route -- so caching them in
    made every furniture and track knob a cache miss. Nothing in here reads any of
    that, which is what lets `BASE_KEY_MASK_ALWAYS` cover those fields.

    Returns `(himg_rgba, hydro)`. `hydro` is handed back resolved so the cold path reads
    the plate exactly once."""
    out_w, out_h = spec.pixel_size(dpi)
    # Off-DEM guard: refuse a plausible-but-wrong poster before any painting invents
    # terrain under the tracks (red-team V1-1). DPI-independent probe, so proof and
    # final agree on the same spec (invariant 1).
    nan_frac = _offdem_fraction(region_dir, cfg, spec.crop)
    if nan_frac > MAX_OFFDEM_NAN_FRAC:
        raise OffDemError(
            f"The selected frame extends past the available elevation data "
            f"({nan_frac * 100:.0f}% of it has no DEM coverage). "
            f"Pan or shrink the crop to keep it inside the region.")
    elev, pad_x, pad_y, gpp = _read_window(region_dir, cfg, spec.crop, out_w, out_h)
    # optional biome tint (Dom, v1.2): hue from the region's baked NLCD land cover,
    # lightness from elevation + shade; None (asset absent or toggle off) falls back
    # to the pure elevation tint.
    # Handed over as a function, not as the two planes: relief.base_colour calls it
    # once, blends, and returns, and the planes (16 bytes a pixel) are freed there.
    # Read here, they stayed alive in this frame until the whole terrain was painted.
    # (partial binds the window's shape now, and holds no reference to `elev`.)
    biome = (functools.partial(_biome_layers, region_dir, cfg, spec.crop,
                               (pad_x, pad_y), elev.shape, dpi)
             if spec.biome else None)
    # Journey Light (v1.9): in journey mode the resolved sun drives the cast shadows +
    # golden grade INSIDE shaded_relief. archival -> None/0.
    journey = spec.light_mode == "journey"
    rgb = shaded_relief(
        elev, res_m=gpp,
        elev_min=cfg["elevation_min"], elev_max=cfg["elevation_max"],
        azimuth=cfg["light_azimuth"], altitude=cfg["light_altitude"],
        z_factor=cfg["z_factor"], seed=spec.seed,
        grain_cell_px=max(1.0, spec.grain_cell_in * dpi),
        grain_strength=spec.grain_strength,
        # physical (ground-metre) blur radii -> identical relief at any DPI
        texture_radius_px=max(1.0, TEXTURE_RADIUS_M / gpp),
        valley_radius_px=max(1.0, VALLEY_RADIUS_M / gpp),
        biome=biome, depth=_terrain_depth(spec),
        shadow=spec.shadow_strength, shadow_res_m=_shadow_res_m(spec),
        sun_azimuth=spec.sun_azimuth_deg if journey else None,
        sun_altitude=spec.sun_altitude_deg if journey else None,
        golden=spec.golden_strength if journey else 0.0,
        extras=_relief_extras(spec))

    # trim the margin back to the exact crop
    core = (slice(pad_y, pad_y + out_h), slice(pad_x, pad_x + out_w))
    rgb = rgb[core]
    canvas = Canvas(spec.crop, out_w, out_h, dpi)

    # optional elevation contours: over the relief, under water/tracks, computed on the
    # SAME trimmed elevation window the relief was painted from (registration).
    if spec.contours:
        rgb = contours.draw(rgb, elev[core], spec, canvas)

    # water sits on the relief, under the tracks (relief -> water -> tracks -> markers)
    if hydro is None:
        hydro = _load_hydro(region_dir)
    if hydro and hydro.get("crs") and hydro["crs"] != cfg["crs"]:
        # invariant 4: water must be in the region CRS or it mis-registers silently
        raise ValueError(f"hydro CRS {hydro['crs']} != region CRS {cfg['crs']}")
    himg = Image.fromarray(rgb, "RGB").convert("RGBA")
    # dry lakes go UNDER the water: a playa is ground, and where NHD maps a pan and a
    # lake over the same place (a reservoir inside its own dry bed) the wet feature is
    # the one on top. Opt-in, and a plate with no playa.json paints nothing either way.
    if spec.dry_lakes:
        himg = water.playa(himg, _load_playa(region_dir), spec, canvas)
    himg = water.draw(himg, hydro, spec, canvas)
    return himg, hydro

def _apply_labels(himg, spec: CompositionSpec, dpi: int, region_dir: str,
                  hydro=None, labels=None, trim=None):
    """Named geography over a painted terrain sheet: on the terrain, under the
    route/markers (the journey stays the subject). Opt-in (spec.labels); terrain names
    come from labels.json, water names from hydro.

    The other half of the `_paint_base` split. Drawn per request rather than cached,
    because it is the part of the base that reads the furniture and the route."""
    if not spec.labels:
        return himg
    out_w, out_h = spec.pixel_size(dpi)
    if labels is None:
        labels = _load_labels(region_dir)
    if hydro is None:
        hydro = _load_hydro(region_dir)
    canvas = Canvas(spec.crop, out_w, out_h, dpi)
    return placenames.draw(himg, placenames.candidates(labels, hydro, canvas), spec, canvas,
                           Box(*trim) if trim else canvas.box)

def _paint_base(spec: CompositionSpec, dpi: int, region_dir: str, cfg: dict,
                hydro=None, labels=None, trim=None):
    """The static layers UNDER the route -- relief, contours, hydro, geography labels --
    plus the luminance plane the markers key on. Identical for every frame of a
    time-lapse, so it is painted once. Raises the off-DEM guard (invariant 5) before
    any pixels are invented under the tracks.

    Now a composition of `_paint_terrain` + `_apply_labels`; this is the uncached
    reference path, and the cache's job is to be byte-identical to it."""
    himg, hydro = _paint_terrain(spec, dpi, region_dir, cfg, hydro=hydro)
    himg = _apply_labels(himg, spec, dpi, region_dir, hydro=hydro, labels=labels,
                         trim=trim)
    rgb = np.asarray(himg.convert("RGB"))
    return rgb, _luminance(rgb)

def _paint_overlays(img, spec, lum, out_w, out_h, dpi, watermark=False,
                    profile=None, paint=None, trim=None, watermark_text="PROOF"):
    """The layers ABOVE the route, identical across time-lapse frames: markers, photos,
    keyline, compass, title block, and the optional proof watermark. Returns RGB."""
    if paint is None:
        paint = spec
    canvas = Canvas(paint.crop, out_w, out_h, dpi)
    trim_box = Box(*trim) if trim is not None else canvas.box
    ftrim = Box(*panel_geo.furniture_trim_px(spec, dpi, trim_box))
    frames = [Box(*r) for r in panel_geo.frame_rects_px(spec, dpi, trim_box)]
    img = markers.draw(img, spec, canvas, lum)
    img = photopaint.draw(img, spec, canvas, trim_box)      # personal photos: the top layer
    corner = furniture.stack(spec, canvas, ftrim)
    if spec.profile:
        img = furniture.draw_profile(
            img, canvas, furniture.profile_rect(spec, canvas, ftrim, corner), profile)
    if spec.keyline:
        for frame in frames:
            img = furniture.draw_keyline(img, canvas, frame)
    img = furniture.draw_compass(img, corner)
    img = furniture.draw_title_block(img, corner)
    if panel_geo.is_set(spec):
        img = furniture.draw_panel_marks(img, furniture.panel_marks(spec, canvas, frames))
    if watermark:
        d = ImageDraw.Draw(img, "RGBA")
        for fx0, fy0, fx1, fy1 in frames:
            tw, th = fx1 - fx0, fy1 - fy0
            wm_font = fonts.font(max(24, round(tw * 0.09)))
            l, t, rt, b = d.textbbox((0, 0), watermark_text, font=wm_font)
            d.text((fx0 + (tw - (rt - l)) / 2 - l, fy0 + th * 0.24 - t), watermark_text,
                   fill=(255, 255, 255, 80), font=wm_font)
    return img.convert("RGB")

def sheet_geometry(spec, dpi):
    """(paint_spec, trim_px) -- the ONE bleed seam. paint_spec is what the CONTENT
    painters see: at bleed 0 it IS spec (identity -- the provable no-op); at bleed
    > 0 the sheet and the crop grow by the bleed on every side (ground-per-inch is
    invariant, so every content painter registers by construction -- the crop has
    always mapped to the full canvas). bleed_in is zeroed on paint_spec so nothing
    can double-apply it. trim_px is the trim box on the canvas: the datum ALL sheet
    furniture measures from (trim-box-relative furniture, red-team 2026-07-17 §5); at
    bleed 0 it is exactly the canvas, so every pre-feature poster is untouched."""
    out_w, out_h = spec.pixel_size(dpi)
    if not spec.bleed_in:
        return spec, (0, 0, out_w, out_h)
    gpi = (spec.crop[2] - spec.crop[0]) / spec.print_w_in     # ground metres per inch
    b = spec.bleed_in * gpi
    paint = replace(spec,
                    crop=(spec.crop[0] - b, spec.crop[1] - b,
                          spec.crop[2] + b, spec.crop[3] + b),
                    print_w_in=spec.print_w_in + 2 * spec.bleed_in,
                    print_h_in=spec.print_h_in + 2 * spec.bleed_in,
                    bleed_in=0.0)
    bpx = round(spec.bleed_in * dpi)
    return paint, (bpx, bpx, out_w - bpx, out_h - bpx)


# ---- what open ground is not: the occupancy the photo layout reads (Task 6) ----------

@dataclass(frozen=True)
class Occupancy:
    """What a photo box in open ground must stay off, on the canvas at `dpi`.
    size_px is the canvas (width, height); route is a bool (height, width) mask, True
    where the drawn route is, grown by photopaint.ROUTE_CLEARANCE_IN; rects are the label
    keep-out boxes (x0, y0, x1, y1, right and bottom exclusive) -- the furniture stack
    with the title block, the elevation strip, a set's seam bands and panel marks, the
    wallpaper clear bands, and the gallery band when one is active. trim_px is the trim
    box on the canvas (None for a hand-built Occupancy: the whole canvas)."""
    size_px: tuple
    route: np.ndarray
    rects: list
    dpi: float
    trim_px: tuple | None = None

def occupancy(spec, region_dir, dpi, cfg=None) -> Occupancy:
    """The occupied sheet at a working `dpi` for the open-ground photo layout: the
    route mask and the keep-out rects, on the canvas `rasterize` would paint. It paints
    no relief: the route is a coverage raster of the tracks. The rects
    are the spec as given: a spec whose band is active reports the band's strip and,
    for a bottom band, the furniture in the upper left. Deterministic (invariant 3)."""
    if cfg is None:
        with open(os.path.join(region_dir, "region.json")) as f:
            cfg = json.load(f)
    paint, trim = sheet_geometry(spec, dpi)
    out_w, out_h = paint.pixel_size(dpi)
    canvas = Canvas(paint.crop, out_w, out_h, dpi)
    width = route.ribbon_px(paint, canvas, worn=len(route.journeys(paint)) >= 2)
    drawn = route.coverage(canvas, paint.tracks, [list(range(len(paint.tracks)))],
                           width + 2 * round(photopaint.ROUTE_CLEARANCE_IN * dpi)) > placenames.ON_ROUTE
    rects = [tuple(int(v) for v in r) for r in placenames.sheet_keepout(
        spec, Canvas(spec.crop, out_w, out_h, dpi), Box(*trim))]
    return Occupancy(size_px=(out_w, out_h), route=drawn, rects=rects, dpi=float(dpi),
                     trim_px=tuple(int(v) for v in trim))

# ---- the base-layer cache (the store is app/basecache.py) ---------------------------

def _plate_fingerprint(region_dir, cfg):
    """A cheap identity for the plate's assets so a rebuilt region invalidates the
    cache. (mtime_ns, size), NOT a content hash: hashing a 188 MB DEM on every proof
    would cost more than the render this cache exists to skip. A shared or
    cross-process cache would have to upgrade this."""
    parts = []
    for name in (cfg.get("dem_path", "dem.tif"),
                 cfg.get("landcover_path", "landcover.tif"),
                 "hydro.json", "labels.json", "playa.json"):
        try:
            st = os.stat(os.path.join(region_dir, name))
            parts.append(f"{name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{name}:-")          # an absent asset is part of the identity
    return "|".join(parts)


# The key is derived by MASKING, never by listing. It is the serialized spec MINUS the
# fields that provably cannot reach _paint_base; everything else -- including a field
# added years from now -- stays in the key by default. That direction is the whole
# safety argument: an unclassified new field costs a cache MISS (slow but correct),
# where an allowlist would quietly serve stale terrain and the proof would stop
# predicting the print. tests/test_base_cache.py enumerates the dataclass to enforce it.
#
# ALWAYS safe: nothing reachable from `_paint_terrain` reads these.
#
# The old BASE_KEY_MASK_UNLABELLED is folded in here. It existed because `_draw_labels`
# used to run INSIDE the cached unit, which dragged the whole sheet furniture into the
# terrain's identity: `_label_keepout` measures the bottom-left stack, and at
# the profile strip that reaches _profile_rect -> _furniture_stack_top ->
# _title_block_metrics, so the title/label point sizes, the credit line and the edition
# were terrain inputs; under smart placement the drawn route was a placement obstacle,
# so the track geometry was too. Labels are now drawn by `_apply_labels` AFTER the
# cached terrain, so none of that reaches it any more and every one of these knobs hits
# the cache -- place names on or off.
BASE_KEY_MASK_ALWAYS = (
    # route ink, point symbols, photo frames -- route.draw / _paint_overlays
    "track_rgb", "track_halo", "track_max_darken", "track_color_by", "track_weave",
    "marker_diameter_in", "marker_ring", "photo_frame_style", "photo_box_in",
    "photo_layout", "photo_band_side", "keyline", "hotspots",
    # the place-name switches themselves: the label pass is outside the cached unit,
    # so toggling names on reuses the terrain it was already showing
    "labels", "label_place",
    # sheet furniture -- read only by the label keep-out and by _paint_overlays
    "title_text", "title_pt", "label_pt", "credit_text", "edition",
    "compass", "furniture_scale", "profile", "profile_height_in",
    # track geometry -- reached the base only as a smart-label obstacle
    "tracks", "track_days", "track_width_pt",
    # panel sets -- the cut, the seam keep-out and the per-panel furniture; the
    # terrain is painted across the whole sheet, gap strips included
    "panels", "panel_gap_in",
)

def base_cache_key(spec, dpi, region_dir, cfg):
    """A stable digest of everything `_paint_terrain` can see for this (spec, dpi,
    plate). `spec` is the PAINT spec (post-bleed), because that is what it receives."""
    payload = serialize.spec_to_json(spec)
    for name in BASE_KEY_MASK_ALWAYS:
        payload.pop(name, None)
    # cfg is in the key, not just the file fingerprint. rasterize takes cfg as an
    # OVERRIDE (a caller can render a turntable as
    # {**cfg, "light_azimuth": az}), so the same spec + dpi + plate can legitimately
    # paint different terrain. region.json is small and pure JSON, so keying on it
    # costs nothing and the override can never collide.
    blob = json.dumps([payload, os.path.abspath(region_dir), float(dpi), cfg,
                       _plate_fingerprint(region_dir, cfg)],
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---- the route-ink cache key (the store is app/basecache.py) -----------------------
# Same construction as BASE_KEY_MASK_ALWAYS one layer up: derived by MASKING, never by
# listing. A spec field added years from now stays in the key by default, so the worst
# case is a cache MISS rather than a stale route inked under a fresh sheet.
# tests/test_ink_cache.py enumerates the dataclass to enforce it, and -- because that
# test can only prove the mask is self-CONSISTENT -- a second test perturbs every masked
# field and asserts the painted layer does not move.
#
# The base key is folded in whole (see ink_cache_key), which covers the crop, the dpi
# and the plate.
INK_KEY_MASK_ALWAYS = (
    # point symbols, photo frames, the sheet frame -- _paint_overlays, above the route
    "marker_ring", "photo_frame_style", "photo_box_in", "keyline", "hotspots",
    "photo_layout", "photo_band_side",
    # the terminus pins DO read marker_diameter_in, but route.pins draws over the
    # inked sheet rather than into the layer, so it is outside the cached unit
    "marker_diameter_in",
    # place names and the sheet furniture: painted under or over the route, never into
    # it (_apply_labels already runs outside the base cache's unit too)
    "labels", "label_place",
    "title_text", "title_pt", "label_pt", "credit_text", "edition",
    "compass", "furniture_scale", "profile", "profile_height_in",
    # scalars applied at COMPOSITE time, deliberately not folded into the layer -- this
    # is what makes two of the appearance sliders hits instead of misses:
    #   casing_op = track_halo * clip(cas)      op = clip(op_raw, 0, track_max_darken)
    # track_halo's VALUE is therefore a hit; zero is not, because it skips building the
    # casing raster at all, so the key carries the boolean below.
    "track_halo", "track_max_darken",
    # panel sets -- the route is inked across the whole sheet, gap strips included
    "panels", "panel_gap_in",
)
# Left in the key on purpose: track_rgb, track_color_by, track_weave, tracks,
# track_days, track_width_pt. track_rgb is the one worth explaining -- under
# track_color_by != "none" it is route._colour_field's swatch background AND its
# off-DEM fallback, so it genuinely reaches the layer. Masking it only when colouring
# is off would reintroduce exactly the conditional mask Phase 2 of the base-layer cache
# dissolved, and for one discrete swatch picker rather than a dragged slider.

def ink_cache_key(spec, dpi, region_dir, cfg):
    """A stable digest of everything `route.strands` can see for this (spec, dpi, plate).
    `spec` is the PAINT spec (post-bleed), because that is what it receives."""
    payload = serialize.spec_to_json(spec)
    for name in INK_KEY_MASK_ALWAYS:
        payload.pop(name, None)
    blob = json.dumps([payload, base_cache_key(spec, dpi, region_dir, cfg),
                       bool(spec.track_halo > 0)],
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _base_layer(paint, dpi, region_dir, cfg, hydro, labels, trim, base_cache):
    """`_paint_base` through the cache when one is supplied. `base_cache=None` -- every
    caller except the two proof endpoints -- is the pre-cache path, unchanged.

    What is cached is the TERRAIN: the sheet as it stands before place names. Labels
    are only 2-3% of the base, but they read the sheet furniture (via `_label_keepout`)
    and, in smart mode, the drawn route -- so caching them in made every furniture and
    track knob a miss. They are redrawn per request, hit or miss, which is what lets
    `BASE_KEY_MASK_ALWAYS` cover those fields and extends the win to all 25 non-terrain
    knobs regardless of label settings.

    On a hit `lum` is recomputed from the pixels rather than stored: it is a pure
    function of them, so the hit is byte-identical to a cold render, and a float64
    plane would be ~2.7x the size of the uint8 sheet it derives from.

    A render that RAISES (the off-DEM guard) is never cached -- and need not be, since
    the guard reads only crop + plate, both of which are in the key, so a
    hit already implies it passed."""
    # Explicit hydro/labels are plate data the caller pre-loaded (the wallpaper bundle
    # reads them once for a dozen device sheets). They are NOT in the key -- only the
    # plate's files are -- so a caller could hand us data that differs from what is on
    # disk and the key could not tell. Nothing does that today and neither proof path
    # passes them; refusing to cache keeps it that way by construction rather than by
    # convention. Same direction as the mask: an unclassified input costs a miss.
    if (base_cache is None or not base_cache.enabled
            or hydro is not None or labels is not None):
        return _paint_base(paint, dpi, region_dir, cfg, hydro=hydro, labels=labels,
                           trim=trim)
    key = base_cache_key(paint, dpi, region_dir, cfg)
    hit = base_cache.get(key)
    if hit is not None:
        # A fresh writable image every time: _apply_labels draws onto it in place, and
        # the cached plane is frozen. RGBA, not RGB -- _draw_hydro fills lakes at 235
        # alpha so the lakebed relief ghosts through, and _draw_glyph_rotated composites
        # curved labels with img.alpha_composite, which READS that destination alpha. A
        # curved name crossing a lake would land on different pixels if the alpha were
        # rebuilt as opaque, so the 25% an RGB plane would save is not available.
        himg = Image.fromarray(np.array(hit), "RGBA")
    else:
        himg, _ = _paint_terrain(paint, dpi, region_dir, cfg, hydro=None)
        terrain = np.array(himg)      # a copy -- labels are about to draw onto himg
        # Read-only: an in-place write downstream raises instead of poisoning the cache,
        # and on the first render rather than only on a later hit.
        terrain.flags.writeable = False
        base_cache.put(key, terrain, terrain.nbytes)
    himg = _apply_labels(himg, paint, dpi, region_dir, trim=trim)
    rgb = np.asarray(himg.convert("RGB"))
    return rgb, _luminance(rgb)


def _strands(paint, canvas, region_dir, cfg, ink_cache) -> list[route.Strand]:
    """The whole route's ink, from the cache when the proof loop hands one in."""
    def build():
        return route.strands(paint, canvas, route.journeys(paint),
                             route.track_colours(paint, region_dir, cfg))
    if ink_cache is None or not ink_cache.enabled:
        return build()
    key = ink_cache_key(paint, canvas.dpi, region_dir, cfg)
    strands = ink_cache.get(key)
    if strands is None:
        strands = build()
        ink_cache.put(key, strands, sum(s.nbytes for s in strands))
    return strands


def rasterize(spec: CompositionSpec, dpi: int, region_dir: str,
              watermark: bool = False, hydro=None, cfg=None, labels=None,
              base_cache=None, ink_cache=None,
              watermark_text: str = "PROOF") -> Image.Image:
    spec.validate(dpi)
    if cfg is None:                        # callers holding regions.Region pass .cfg
        with open(os.path.join(region_dir, "region.json")) as f:
            cfg = json.load(f)
    # bleed seam: content paints the grown sheet; furniture measures from the trim box
    paint, trim = sheet_geometry(spec, dpi)
    out_w, out_h = paint.pixel_size(dpi)
    base_rgb, lum = _base_layer(paint, dpi, region_dir, cfg, hydro=hydro,
                                labels=labels, trim=trim, base_cache=base_cache)
    canvas = Canvas(paint.crop, out_w, out_h, dpi)
    strands = _strands(paint, canvas, region_dir, cfg, ink_cache)
    img = route.draw(base_rgb, paint, canvas, route.journeys(paint), strands)
    profile = route.profile(paint, region_dir, cfg)
    return _paint_overlays(img, spec, lum, out_w, out_h, dpi, watermark=watermark,
                           profile=profile, paint=paint, trim=trim,
                           watermark_text=watermark_text)


# The shipped relief-pass module registers on import. Imported HERE, at the bottom,
# because looks.py needs this module's relief_extra -- by this line the module object
# is fully populated, so the circular import resolves cleanly and deterministically.
from . import looks  # noqa: E402,F401
