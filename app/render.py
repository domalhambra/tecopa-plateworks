# app/render.py
from __future__ import annotations
import functools, hashlib, json, math as _m, os
from dataclasses import dataclass, replace
import numpy as np
import rasterio
from rasterio.windows import from_bounds
from rasterio.enums import Resampling
from scipy.ndimage import gaussian_filter
from PIL import Image, ImageChops, ImageDraw, ImageFilter
from app.spec import CompositionSpec, OffDemError
from app.relief import shaded_relief, TEXTURE_RADIUS_M, VALLEY_RADIUS_M
from app import contours, fonts, furniture, provenance, route, serialize, water
from app.canvas import Box, Canvas
from app import panels as panel_geo
from app.route import TERMINUS_INK, TERMINUS_RING, TRACK_CASING, TRACK_INK
from app.water import WATER_FILL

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

# ---- named geography (GNIS labels, v1.4): terrain names from labels.json (ranges,
# summits, passes, valleys) + water names already in hydro.json, placed with priority
# + greedy collision avoidance. Physical sizes so proof == final; a knockout paper halo
# keeps them legible over busy relief. Ranges/deserts read as wide tracked caps (the
# cartographic convention for an area name); everything else is a titlecase point label.
GEO_LABEL_INK = (46, 38, 30)          # warm dark umber, the map-ink family
GEO_LABEL_HALO = (244, 238, 225)      # paper, drawn as a knockout halo behind the ink
# The halo is a true round stroke of the name (Pillow's stroke_width), not the eight
# shifted copies it was until 2026-09-27: at 1.1 pt those left gaps and streaks between
# the copies, and "Kingston Range" on tecopa_ca read poorly over busy relief (sample-kit
# finding #6). Past the solid stroke a Gaussian feather fades the paper into the
# ground, so the name sits in a soft clearing rather than a hard cut-out.
GEO_HALO_PT = 1.4                     # solid halo stroke, points
GEO_HALO_SOFT_PT = 1.2                # feather (Gaussian radius) past the stroke, points
GEO_HALO_SOFT_GAIN = 1.6              # feather strength: the blurred mask is scaled by this
GEO_HALO_ALPHA = 235                  # paper opacity at the solid stroke
GEO_TRACKING_EM = 0.18                # tracked-caps letterspacing for area names
# per-kind (point size in pt, ALL-CAPS tracked?, keep-rank, type role). Rank orders both
# the collision pass and, with the density cap, which names survive on a busy sheet. The
# role picks the face through _font(size, role) -- the cartographic registers: point
# features roman, area features tracked caps, hydrography italic (typography-standards).
GEO_KINDS = {
    "range":   (12.5, True,  100, "area"),   # the headline: a range name in wide tracked caps
    "summit":  (7.6,  False, 85,  "point"),  # peaks are the iconic terrain -> above the meadows
    "lake":    (7.0,  False, 66,  "water"),
    "gap":     (7.0,  False, 60,  "point"),  # passes / saddles
    "flat":    (10.0, True,  52,  "area"),   # playa / desert (reads big on the NV/UT sheets)
    "basin":   (9.0,  True,  50,  "area"),
    "valley":  (6.8,  False, 44,  "area"),   # incl. Colorado's many "... Park" meadows
    "river":   (6.8,  False, 40,  "water"),
}
GEO_LABELS_PER_100IN2 = 6.0           # density cap: ~ this many labels per 100 sq inch
# Reserved slots per kind, considered BEFORE the strict rank order. Hydrography ranks
# last on purpose (a creek should never outrank a range), but rank + a density cap is a
# starvation rule, not a priority: on a name-dense sheet the cap was spent entirely on
# summits, lakes and flats before a river was ever reached, so a plate carrying 30
# distinct creek names drew none of them. Reserving a couple of slots is the standard
# answer -- a label class gets its own small budget -- and it changes only WHO is
# considered, never the ranking within either group. A reserved candidate still has to
# clear collision and the sheet edge like any other; the floor buys a chance, not a slot.
GEO_KIND_FLOOR = {"river": 2, "lake": 2}
# ...but never more than this share of the cap. The cap floors at 6 labels, and an
# unbounded 4-slot reserve took two thirds of that -- the guard against water starving
# had become terrain starving, and on a small sheet smart placement went inert because
# too few terrain names survived to ever collide. See `_label_order`.
GEO_FLOOR_MAX_SHARE = 1.0 / 3.0
GEO_EDGE_IN = 0.32                    # keep labels this far inside the sheet edge
# Curved along-feature labels: a linear landform (range, valley) sets its name along its
# own spine -- the NatGeo/USGS convention -- instead of a horizontal block at the
# centroid. Point/area kinds stay straight. A path shorter than the text falls back to a
# straight centered label, so a hairpinned or barely-in-frame feature never crams.
GEO_CURVE_KINDS = {"range", "valley"}
GEO_PATH_SMOOTH_M = 1200.0            # spine-smoothing window in GROUND metres (dpi-stable)
GEO_MIN_PATH_IN = 1.1                 # min in-frame spine length (inches) to bother curving
GEO_CURVE_VERTICAL_COS = 0.09         # |mean glyph cos| under this reads as vertical (~5 deg),
                                      # where left-vs-right can't decide the reading direction
GEO_CURVE_MAX_BEND = _m.radians(60)   # a glyph turning further than this from the name's own
                                      # direction means the spine doubles back through the
                                      # label -> decline the curve, set it straight instead
# Smart label placement (v1.10, spec.label_place == "smart"): a ranked ring of candidate
# offsets (Imhof/Maplex convention) so a colliding name tries alternative slots instead of
# dropping; the drawn route as a placement obstacle so a name never crosses the journey it
# describes; and a hairline leader from a far-displaced name back to its feature. Physical /
# unitless so proof == final. "anchor" (the default) uses none of this.
GEO_LABEL_GAP_PT = 2.0                # gap between a feature anchor and an offset label, pt
GEO_LEADER_PT = 0.5                   # leader hairline stroke, points
GEO_ROUTE_PRESENT = 0.15             # route-mask coverage above which a pixel is "on the route"
GEO_ROUTE_TOL = 0.06                 # max mean route coverage under a box in the route-avoiding pass
# ------------------------------------------------------------------------------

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

def _crs_to_px(x, y, crop, out_w, out_h):
    px = (x - crop[0]) / (crop[2]-crop[0]) * out_w
    py = (crop[3] - y) / (crop[3]-crop[1]) * out_h
    return px, py

# ---- rich markers (v1.1): labels, vector icons, pinned photos ----
MARKER_FILL = (190, 158, 92)        # muted rabbitbrush gold disc
ICON_INK = (38, 33, 26)             # dark vector glyph drawn inside the disc
LABEL_INK = (38, 33, 26)
LABEL_PLATE = (243, 237, 223)       # cream plate behind label text for legibility
PHOTO_FRAME = (243, 237, 223)       # cream mat around a pinned photo
PHOTO_EDGE = (54, 40, 30)           # thin dark keyline + connector stem
# -------------------------------------------------------------------

def _draw_glyph(d, name, cx, cy, r, color):
    """Draw a small cartographic icon centred at (cx,cy), scaled to radius r. Vector
    primitives only (no font/emoji dependency) so the same spec renders identically
    on any machine (invariant 3)."""
    a = color + (255,)
    paper = PHOTO_FRAME + (255,)
    if name == "peak":                         # mountain triangle
        d.polygon([(cx, cy-r), (cx+r, cy+r*0.7), (cx-r, cy+r*0.7)], fill=a)
    elif name == "camp":                       # tent
        d.polygon([(cx, cy-r), (cx+r, cy+r*0.7), (cx-r, cy+r*0.7)], fill=a)
        d.line([(cx, cy-r), (cx, cy+r*0.7)], fill=paper, width=max(1, round(r*0.18)))
    elif name == "water":                      # droplet
        d.ellipse([cx-r*0.8, cy-r*0.2, cx+r*0.8, cy+r*0.9], fill=a)
        d.polygon([(cx, cy-r), (cx+r*0.62, cy+r*0.2), (cx-r*0.62, cy+r*0.2)], fill=a)
    elif name == "flag":                       # pennant on a pole
        d.line([(cx-r*0.5, cy-r), (cx-r*0.5, cy+r)], fill=a, width=max(1, round(r*0.22)))
        d.polygon([(cx-r*0.5, cy-r), (cx+r*0.8, cy-r*0.55), (cx-r*0.5, cy-r*0.1)], fill=a)
    elif name == "camera":                     # body + lens
        d.rounded_rectangle([cx-r*0.85, cy-r*0.5, cx+r*0.85, cy+r*0.6],
                            radius=max(1, round(r*0.2)), fill=a)
        d.ellipse([cx-r*0.35, cy-r*0.2, cx+r*0.35, cy+r*0.5], fill=paper)
    elif name == "star":                       # 5-point star
        import math
        pts = []
        for k in range(10):
            rad = r if k % 2 == 0 else r * 0.42
            th = -math.pi/2 + k * math.pi/5
            pts.append((cx + rad*math.cos(th), cy + rad*math.sin(th)))
        d.polygon(pts, fill=a)
    # "dot"/unknown -> bare disc (already drawn by the caller)

def _draw_markers(img, spec, elev_lum, out_w, out_h, dpi):
    dia = max(5, round(spec.marker_diameter_in * dpi))
    r = dia / 2.0
    drop = max(1, round(dia * 0.07))
    placed = _marker_spots(spec, out_w, out_h)

    # soft drop shadow on its own layer -> markers sit on the paper, not over it
    shadow = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    for cx, cy, _, _ in placed:
        sd.ellipse([cx-r, cy-r+drop, cx+r, cy+r+drop], fill=(22, 19, 16, 105))
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(1.0, dia * 0.11)))
    img = Image.alpha_composite(img.convert("RGBA"), shadow)

    d = ImageDraw.Draw(img, "RGBA")
    label_font = fonts.font(max(8, round(_pt_to_px(spec.label_pt, dpi))))
    # the gallery band: a photo's spot is a numbered mark, its caption hangs in the band.
    # Keyed by the hotspot's index, never by the object: one dict can sit twice in a list.
    numbers = ({i: k + 1 for k, i in enumerate(_photo_indices(spec))}
               if _band_active(spec) else {})
    for cx, cy, i, hs in placed:
        # contrast ring: light on dark terrain, dark on light
        yy = int(np.clip(cy, 0, out_h-1)); xx = int(np.clip(cx, 0, out_w-1))
        on_dark = elev_lum[yy, xx] < 0.5
        ring = (243, 237, 223, 235) if on_dark else (43, 42, 40, 230)
        # ring width = the client's marker-outline slider (fraction of diameter; 0 = none)
        ring_w = round(dia * spec.marker_ring)
        d.ellipse([cx-r, cy-r, cx+r, cy+r], fill=MARKER_FILL + (255,),
                   outline=ring if ring_w > 0 else None,
                   width=max(1, ring_w))
        number = numbers.get(i)
        if number is not None:
            _draw_number(d, str(number), cx, cy, dia * 0.62, ICON_INK + (255,))
            continue
        icon = (hs.get("icon") or "").strip()
        if icon:
            _draw_glyph(d, icon, cx, cy, r * 0.62, ICON_INK)
        label = (hs.get("label") or "").strip()
        if label:
            # a marker label never crosses a seam: it stays in its anchor's panel. On
            # a set a seam can be anywhere on the map, so a label with no room on the
            # right goes left of its marker; a single sheet keeps the one placement
            x, kw = _marker_label_slot(spec, cx, r, dia, dpi, out_w)
            _draw_label(d, label, x, cy, label_font, out_w, out_h, **kw)
    return img

def _marker_label_slot(spec, cx, r, dia, dpi, out_w):
    """Where a marker's label plate starts, and the limits _label_plate reads. One
    source for the painter and the keep-out of the place names."""
    lo, hi = panel_geo.span_px_at(spec, cx, dpi, out_w)
    return cx + r + dia*0.25, {
        "x_lo": lo, "x_hi": hi,
        "right_end": cx - r - dia*0.25 if panel_geo.is_set(spec) else None}

def _label_plate(d, text, x, cy, font, out_w, out_h, x_lo=0, x_hi=None, right_end=None):
    """The plate of a label as (x, y, tw, th, pad, l, t), measured and kept inside."""
    l, t, rt, b = d.textbbox((0, 0), text, font=font)
    tw, th = rt - l, b - t
    pad = max(2, round(th * 0.3))
    x_max = (out_w if x_hi is None else x_hi) - tw - 2*pad - 1
    if right_end is not None and x > x_max and right_end - tw - 2*pad >= x_lo:
        x = right_end - tw - 2*pad
    x = min(x, x_max)                                                # keep the plate inside
    if x_lo:
        x = max(x, x_lo)
    y = float(np.clip(cy - th/2 - pad, 0, out_h - th - 2*pad - 1))
    return x, y, tw, th, pad, l, t

def _draw_label(d, text, x, cy, font, out_w, out_h, x_lo=0, x_hi=None, right_end=None):
    """A label on a soft cream plate, left-anchored at x and vertically centred on cy.
    x_lo and x_hi are the panel of a set: the plate stays inside it. right_end is the
    second place: when the plate does not fit at x, it ends there, if it fits there.
    Pulled left from x it would cover the marker it names."""
    x, y, tw, th, pad, l, t = _label_plate(d, text, x, cy, font, out_w, out_h,
                                           x_lo=x_lo, x_hi=x_hi, right_end=right_end)
    d.rounded_rectangle([x, y, x + tw + 2*pad, y + th + 2*pad],
                        radius=pad, fill=LABEL_PLATE + (220,))
    d.text((x + pad - l, y + pad - t), text, fill=LABEL_INK + (255,), font=font)

def _photo_frame_params(style, box, dpi):
    """(mat_side, mat_top, mat_bottom, edge_w) per photo frame style. All derived
    from the photo box (physical), so proof == final for every style."""
    m = max(2, round(box * 0.05))
    if style == "keyline":
        k = max(1, round(box * 0.012))
        return k, k, k, max(1, round(_pt_to_px(0.8, dpi)))
    if style == "borderless":
        return 0, 0, 0, 0
    if style == "polaroid":
        return m, m, max(4, round(box * 0.16)), max(1, m // 3)
    return m, m, m, max(1, m // 2)                     # "mat" (the classic default)

# ---- order photos (sub-project 3): a box where the layout puts it, or the band -------
BAND_PAD_IN = 0.25              # clear air: keyline to box, box to box, caption to edge
PHOTO_ROUTE_CLEARANCE_IN = 0.15 # open ground keeps a box this far off the drawn route
PHOTO_CAPTION_LINE_EM = 1.6     # a band caption's line, as a multiple of label_pt

def _photo_frame_fracs(style):
    """(side, top, bottom) of the frame as fractions of the box: the inch-level twin of
    _photo_frame_params, so the band's height is known from the spec alone."""
    if style == "keyline":
        return 0.012, 0.012, 0.012
    if style == "borderless":
        return 0.0, 0.0, 0.0
    if style == "polaroid":
        return 0.05, 0.05, 0.16
    return 0.05, 0.05, 0.05

def _photo_indices(spec):
    """Indices of the hotspots that carry a photo, in hotspot order: the photo numbers
    of a band (index k here is photo number k + 1)."""
    return [i for i, hs in enumerate(spec.hotspots or [])
            if isinstance(hs, dict) and hs.get("photo")]

def _band_active(spec):
    """The gallery band is drawn: the layout says band and there is a photo to hang.
    A band layout with no photo changes nothing."""
    return getattr(spec, "photo_layout", "open") == "band" and bool(_photo_indices(spec))

def _finite_real(v):
    """A finite real number, never a bool; a huge int that overflows a float is not."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    return f if _m.isfinite(f) else None

def _photo_box_offset(hs):
    """(dx_in, dy_in) of a hotspot's box centre from its spot, y down the sheet, or None
    when the hotspot has no box or a malformed one. A live session is not bounded at
    the manifest door, so a box that is not a dict of finite numbers is absent here:
    today's placement stands, and the render never raises on it."""
    box = hs.get("box")
    if not isinstance(box, dict):
        return None
    dx, dy = _finite_real(box.get("dx_in")), _finite_real(box.get("dy_in"))
    return None if dx is None or dy is None else (dx, dy)

def _photo_crop_focus(hs):
    """(cx, cy) of the centre-crop window, each clamped to 0..1, or None when absent or
    malformed (the centre)."""
    crop = hs.get("crop")
    if not isinstance(crop, dict):
        return None
    cx, cy = _finite_real(crop.get("cx")), _finite_real(crop.get("cy"))
    if cx is None or cy is None:
        return None
    return min(max(cx, 0.0), 1.0), min(max(cy, 0.0), 1.0)

def _crop_square(photo, box, focus):
    """The photo centre-cropped to a box x box square (spec section 5): the largest
    square of the source, its centre moved toward `focus` (0..1 on each axis) as far
    as the photo allows, resampled once. Deterministic for fixed pixels."""
    w, h = photo.size
    side = min(w, h)
    fx, fy = focus if focus is not None else (0.5, 0.5)
    x0 = min(max(round(fx * w - side / 2), 0), w - side)
    y0 = min(max(round(fy * h - side / 2), 0), h - side)
    return photo.crop((x0, y0, x0 + side, y0 + side)).resize((box, box), Image.LANCZOS)

def _leader_end(ax, ay, rect):
    """Where the straight leader from the spot (ax, ay) toward the centre of `rect`
    (x0, y0, x1, y1, inclusive) meets the rect's edge; None when the spot is inside.
    The layout's leaders run on the same line: spot to box centre."""
    x0, y0, x1, y1 = rect
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    if x0 <= ax <= x1 and y0 <= ay <= y1:
        return None
    t = 0.0
    for a, c, lo, hi in ((ax, cx, x0, x1), (ay, cy, y0, y1)):
        if a < lo:
            t = max(t, (lo - a) / (c - a))
        elif a > hi:
            t = max(t, (hi - a) / (c - a))
    return ax + t * (cx - ax), ay + t * (cy - ay)

def _band_segments_in(spec, w_in):
    """[(x0, x1)] in inches from the trim's left edge where band boxes may sit: one per
    panel of a set (so no box crosses a seam band), else one across the sheet; each
    inside its keyline by the band pad."""
    inset = furniture.KEYLINE_INSET_IN + BAND_PAD_IN
    spans = panel_geo.panel_spans_in(spec) if panel_geo.is_set(spec) else [(0.0, w_in)]
    return [(x0 + inset, x1 - inset) for x0, x1 in spans]

def band_height_in(spec):
    """The gallery band's height in inches: the framed box, a pad on each side, and the
    caption line. A pure function of the spec (no dpi, no photo count), so Prepare can
    grow the frame by it before the layout is known (B2)."""
    _, ft, fb = _photo_frame_fracs(spec.photo_frame_style)
    return (spec.photo_box_in * (1 + ft + fb) + 2 * BAND_PAD_IN
            + spec.label_pt * PHOTO_CAPTION_LINE_EM / 72.0)

def _band_layout_in(spec, w_in, h_in):
    """The band in inches from the trim's top-left: {"box_in", "strip", "slots"}.
    strip is (x0, y0, x1, y1) inside the keyline at the band's end; slots is one
    (cx, cy, slot_w) per photo in hotspot order, left to right, the photo square's
    centre and the width its caption may use. A crowded band shrinks its boxes until
    one row fits; a set spreads its boxes across the panels, never over a seam."""
    n = len(_photo_indices(spec))
    fs, ft, _ = _photo_frame_fracs(spec.photo_frame_style)
    pad = BAND_PAD_IN
    segs = _band_segments_in(spec, w_in)
    widths = [max(0.0, x1 - x0) for x0, x1 in segs]

    def capacity(s):
        return [int((wd + pad) // (s * (1 + 2 * fs) + pad)) for wd in widths]

    box = float(spec.photo_box_in)
    if n and sum(capacity(box)) < n:
        lo, hi = 0.0, box
        for _ in range(48):                         # deterministic bisection
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if sum(capacity(mid)) >= n else (lo, mid)
        box = lo
    cap = capacity(box) if box > 0 else [0] * len(segs)
    counts = [0] * len(segs)
    for _ in range(n):                              # even share, by width, left first
        open_ = [k for k in range(len(segs)) if counts[k] < cap[k]]
        if not open_:
            break
        k = min(open_, key=lambda k: ((counts[k] + 1) / widths[k], k))
        counts[k] += 1
    height = band_height_in(spec)
    inset = furniture.KEYLINE_INSET_IN
    y0 = inset if spec.photo_band_side != "bottom" else h_in - inset - height
    cy = y0 + pad + box * ft + box / 2
    slots = []
    for (x0, _x1), wd, c in zip(segs, widths, counts):
        for j in range(c):
            slot = wd / c
            slots.append((x0 + (j + 0.5) * slot, cy, slot))
    return {"box_in": box, "strip": (inset, y0, w_in - inset, y0 + height), "slots": slots}

def _sheet_in(spec, trim, out_w, out_h, dpi):
    """The trim box in inches for a spec handed to a keep-out: the spec's own print size
    when it is the sheet spec, or the trim measured in pixels when it is the bleed-grown
    paint spec (its print size includes the bleed). Sub-pixel only, and only there."""
    if trim is None or tuple(trim) == (0, 0, out_w, out_h) or spec.bleed_in > 0:
        return float(spec.print_w_in), float(spec.print_h_in)
    tx0, ty0, tx1, ty1 = trim
    return (tx1 - tx0) / dpi, (ty1 - ty0) / dpi

def _band_strip_px(spec, out_w, out_h, dpi, trim=None):
    """(x0, y0, x1, y1) of the band's strip on the canvas, right and bottom exclusive."""
    tx0, ty0 = (trim or (0, 0, out_w, out_h))[:2]
    w_in, h_in = _sheet_in(spec, trim, out_w, out_h, dpi)
    x0, y0, x1, y1 = _band_layout_in(spec, w_in, h_in)["strip"]
    return (tx0 + round(x0 * dpi), ty0 + round(y0 * dpi),
            tx0 + round(x1 * dpi), ty0 + round(y1 * dpi))

def _draw_number(d, text, cx, cy, size, fill):
    """A photo number centred on (cx, cy): the band box's badge and the spot's mark."""
    font = fonts.font(max(6, round(size)))
    l, t, r, b = d.textbbox((0, 0), text, font=font)
    d.text((cx - (r - l) / 2 - l, cy - (b - t) / 2 - t), text, fill=fill, font=font)

def _paste_framed(img, photo, fx, fy, ms, mt, mb, edge_w, shadow_r):
    """One framed photo at frame corner (fx, fy): drop shadow, mat, photo, keyline."""
    out_w, out_h = img.size
    fw, fh = photo.size[0] + 2 * ms, photo.size[1] + mt + mb
    shadow = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle([fx, fy, fx + fw, fy + fh], fill=(20, 16, 12, 110))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(shadow_r)))
    d = ImageDraw.Draw(img, "RGBA")
    if ms or mt or mb:
        d.rectangle([fx, fy, fx + fw, fy + fh], fill=PHOTO_FRAME + (255,))
    img.paste(photo, (fx + ms, fy + mt))
    if edge_w:
        d.rectangle([fx, fy, fx + fw, fy + fh], outline=PHOTO_EDGE + (255,), width=edge_w)
    return d

def _draw_photos(img, spec, out_w, out_h, dpi, trim=None, sheet=None):
    """Pin user photos to their markers in the client's chosen frame style (classic
    mat / thin keyline / borderless / polaroid), each with a drop shadow and a short
    stem back to the anchor point. Tolerant of a missing/unreadable file (skip it)
    so one bad photo can't fail the render.

    Order photos (B1): a hotspot with a `box` draws its box centred at the spot plus
    the offset (inches, y down), clamped inside the trim and the panel that holds it,
    with one straight leader from the spot to the box edge; a `crop` moves the
    centre-crop window. A hotspot with neither is placed and fitted exactly as before
    (invariant 7). Under `photo_layout == "band"` the photos hang in the gallery band
    instead (_draw_photo_band). `trim` is the trim box, `sheet` the sheet spec when
    `spec` is the bleed-grown paint spec; both default to the canvas and `spec`."""
    if not any(isinstance(hs, dict) and hs.get("photo") for hs in spec.hotspots):
        return img
    if _band_active(spec):
        return _draw_photo_band(img, spec, out_w, out_h, dpi, trim=trim,
                                sheet=sheet if sheet is not None else spec)
    box = max(24, round(spec.photo_box_in * dpi))
    ms, mt, mb, edge_w = _photo_frame_params(spec.photo_frame_style, box, dpi)
    stem = max(1, round(box * 0.02))
    shadow_r = max(1.0, box * 0.04)
    d = ImageDraw.Draw(img, "RGBA")
    for hs in spec.hotspots:
        src = hs.get("photo") if isinstance(hs, dict) else None
        if not src:
            continue
        try:
            photo = provenance.load_photo(src)     # embedded data URI or a session path
        except Exception:
            continue
        offset, focus = _photo_box_offset(hs), _photo_crop_focus(hs)
        if offset is None and focus is None:
            photo.thumbnail((box, box))            # an old hotspot: fitted, as before
        else:
            photo = _crop_square(photo, box, focus)
        pw, ph = photo.size
        fx, fy, fw, fh, ax, ay = _photo_frame_at(hs, spec, out_w, out_h, dpi, box,
                                                 (ms, mt, mb), (pw, ph), trim)
        if offset is None:
            # stem from anchor to the frame's near corner
            d.line([(ax, ay), (fx + max(ms, 1), fy + fh - max(mb, 1))],
                   fill=PHOTO_EDGE + (255,), width=stem)
        else:
            end = _leader_end(ax, ay, (fx, fy, fx + fw, fy + fh))
            if end is not None:
                d.line([(ax, ay), end], fill=PHOTO_EDGE + (255,), width=stem)
        d = _paste_framed(img, photo, fx, fy, ms, mt, mb, edge_w, shadow_r)
    return img

def _photo_frame_at(hs, spec, out_w, out_h, dpi, box, mats, size, trim=None):
    """(fx, fy, fw, fh, ax, ay): the frame's top-left corner and outer size, and the
    spot's pixel, of a photo `size` (w, h) px with mats (side, top, bottom) px. The ONE
    placement _draw_photos paints and the label keep-out reads (_photo_frame_rects), so
    the two cannot drift."""
    ms, mt, mb = mats
    pw, ph = size
    fw, fh = pw + 2 * ms, ph + mt + mb             # frame outer size
    tx0, ty0, tx1, ty1 = trim or (0, 0, out_w, out_h)
    ax, ay = _crs_to_px(hs["x"], hs["y"], spec.crop, out_w, out_h)
    offset = _photo_box_offset(hs)
    if offset is None:
        # place the framed photo up-and-right of the anchor, clamped to the frame.
        # A photo box never crosses a seam: it stays in the panel that holds its anchor
        lo, hi = panel_geo.span_px_at(spec, ax, dpi, out_w)
        fx = int(np.clip(ax + box * 0.35, lo, hi - fw - 1))
        fy = int(np.clip(ay - fh - box * 0.35, 0, out_h - fh - 1))
    else:
        # the box where the layout (or Dom's drag) put it: centred on spot + offset,
        # inside the trim and inside the panel that holds that centre
        tcx, tcy = ax + offset[0] * dpi, ay + offset[1] * dpi
        lo, hi = panel_geo.span_px_at(spec, min(max(tcx, -1.0), out_w + 1.0), dpi, out_w)
        lo, hi = max(lo, tx0), min(hi, tx1)
        fx = int(round(np.clip(tcx - pw / 2 - ms, lo, max(lo, hi - fw - 1))))
        fy = int(round(np.clip(tcy - ph / 2 - mt, ty0, max(ty0, ty1 - fh - 1))))
    return fx, fy, fw, fh, ax, ay

def _photo_frame_rects(spec, out_w, out_h, dpi, trim=None):
    """[(x0, y0, x1, y1)] (right and bottom exclusive) of each open-ground photo frame
    whose size is known from the spec alone: a photo cut to its box square (a hotspot
    with a box or a crop, as every order photo is). Empty under the band, whose strip is
    its own keep-out. A fitted photo of an old session is left out: its size is its
    pixels', and its labels stay as they always were. For label placement only, never
    for occupancy(): the layout must not avoid its own previous boxes."""
    if _band_active(spec):
        return []
    box = max(24, round(spec.photo_box_in * dpi))
    ms, mt, mb, _ = _photo_frame_params(spec.photo_frame_style, box, dpi)
    rects = []
    for hs in spec.hotspots or []:
        if not (isinstance(hs, dict) and hs.get("photo")):
            continue
        if _photo_box_offset(hs) is None and _photo_crop_focus(hs) is None:
            continue
        fx, fy, fw, fh, _, _ = _photo_frame_at(hs, spec, out_w, out_h, dpi, box,
                                               (ms, mt, mb), (box, box), trim)
        rects.append((fx, fy, fx + fw + 1, fy + fh + 1))
    return rects

def _draw_photo_band(img, spec, out_w, out_h, dpi, trim=None, sheet=None):
    """The gallery band (B2): the photos in one row across the map inside the trim, at
    the top or the bottom (spec.photo_band_side), left to right in hotspot order, each
    centre-cropped to its box with its number on the frame corner and its caption under
    it. The spots get numbered marks (_draw_markers) instead of leaders. Every size is
    from the spec in inches (_band_layout_in), so proof and final hang the same band."""
    sheet = sheet if sheet is not None else spec
    tx0, ty0 = (trim or (0, 0, out_w, out_h))[:2]
    lay = _band_layout_in(sheet, float(sheet.print_w_in), float(sheet.print_h_in))
    box = max(4, round(lay["box_in"] * dpi))
    ms, mt, mb, edge_w = _photo_frame_params(spec.photo_frame_style, box, dpi)
    shadow_r = max(1.0, box * 0.04)
    _, ft, fb = _photo_frame_fracs(spec.photo_frame_style)
    full_frame_in = spec.photo_box_in * (1 + ft + fb)
    cap_font = fonts.font(max(8, round(_pt_to_px(spec.label_pt, dpi))))
    dia = max(5, round(spec.marker_diameter_in * dpi))
    for k, (i, (cx_in, cy_in, slot_in)) in enumerate(zip(_photo_indices(spec), lay["slots"])):
        hs = spec.hotspots[i]
        try:
            photo = provenance.load_photo(hs["photo"])
        except Exception:
            continue
        photo = _crop_square(photo, box, _photo_crop_focus(hs))
        px = tx0 + round(cx_in * dpi - box / 2)
        py = ty0 + round(cy_in * dpi - box / 2)
        fx, fy = px - ms, py - mt
        d = _paste_framed(img, photo, fx, fy, ms, mt, mb, edge_w, shadow_r)
        # the number on the frame's top-left corner: the key to the spot's mark
        r = dia / 2
        d.ellipse([fx - r, fy - r, fx + r, fy + r], fill=PHOTO_EDGE + (255,),
                  outline=PHOTO_FRAME + (255,), width=max(1, round(dia * 0.08)))
        _draw_number(d, str(k + 1), fx, fy, dia * 0.62, PHOTO_FRAME + (255,))
        label = (hs.get("label") or "").strip()
        if label:
            # the caption under the full-size frame, shortened to its slot so
            # neighbours never collide
            text = label
            l, t, rt, b = d.textbbox((0, 0), text, font=cap_font)
            pad = max(2, round((b - t) * 0.3))
            avail = (slot_in - BAND_PAD_IN) * dpi - 2 * pad
            while len(text) > 1 and d.textlength(text, font=cap_font) > avail:
                text = text[:-2].rstrip() + "\u2026"
            l, t, rt, b = d.textbbox((0, 0), text, font=cap_font)
            # every frame's top is the strip's top + the pad, so the captions line up
            cap_top = (lay["strip"][1] + BAND_PAD_IN + full_frame_in) * dpi
            ccy = ty0 + cap_top + max(1, round(0.04 * dpi)) + pad + (b - t) / 2
            lo, hi = panel_geo.span_px_at(spec, px, dpi, out_w)
            _draw_label(d, text, tx0 + cx_in * dpi - (rt - l) / 2 - pad, ccy, cap_font,
                        out_w, out_h, x_lo=lo, x_hi=hi)
    return img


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

MARKER_NAME_SAME_IN = 1.0       # a place name this near a marker of its name is that place

def _load_labels(region_dir):
    return _load_region_json(region_dir, "labels.json")

def _load_playa(region_dir):
    """The plate's dry lakes, or None on a plate that has no playa.json (every
    mountain plate, and every plate baked before the sidecar existed)."""
    return _load_region_json(region_dir, "playa.json")

def _label_candidates(labels, hydro, spec, out_w, out_h):
    """Build the ranked label candidates in output pixels, from the terrain names
    (labels.json) and the water names already in hydro.json. Each candidate is
    (rank, kind, text, anchor_px). A feature is a candidate only if it actually falls
    in the crop; a multi-point feature (range/valley/river) anchors at the centroid of
    the part inside the frame, so a range crossing the sheet is named where it lies."""
    def to_px(x, y):
        return _crs_to_px(x, y, spec.crop, out_w, out_h)
    def inside(px, py):
        return 0 <= px <= out_w and 0 <= py <= out_h
    cands = []
    for feat in ((labels or {}).get("features", []) if labels else []):
        kind = feat.get("kind")
        spec_kind = GEO_KINDS.get(kind)
        name = (feat.get("name") or "").strip()
        if not spec_kind or not name:
            continue
        pxs = [to_px(x, y) for x, y in (feat.get("coords") or [])]
        inpts = [(px, py) for px, py in pxs if inside(px, py)]
        if not inpts:
            continue
        ax = sum(px for px, _ in inpts) / len(inpts)
        ay = sum(py for _, py in inpts) / len(inpts)
        # linear landforms carry their ordered in-crop spine so the name can arc along
        # it (curved labels); points/areas carry no path and label at the centroid.
        path = inpts if (kind in GEO_CURVE_KINDS and len(inpts) >= 2) else None
        cands.append((spec_kind[2], kind, name, (ax, ay), path))
    # water names ride in hydro.json (lakes: polygon centroid; rivers: one label per
    # distinct name at the midpoint of its longest in-frame run).
    if hydro:
        for lake in hydro.get("lakes", []):
            name = (lake.get("name") or "").strip()
            pts = [to_px(x, y) for x, y, *_ in (lake.get("coords") or [])]
            inpts = [p for p in pts if inside(*p)]
            if name and len(inpts) >= 1:
                ax = sum(p[0] for p in inpts) / len(inpts)
                ay = sum(p[1] for p in inpts) / len(inpts)
                cands.append((GEO_KINDS["lake"][2], "lake", name, (ax, ay), None))
        rivers = {}
        for r in hydro.get("rivers", []):
            name = (r.get("name") or "").strip()
            if not name or name == " ":
                continue
            pts = [to_px(x, y) for x, y, *_ in (r.get("coords") or [])]
            inpts = [p for p in pts if inside(*p)]
            if len(inpts) > rivers.get(name, (0, None))[0]:
                mid = inpts[len(inpts) // 2]
                rivers[name] = (len(inpts), mid)
        for name, (_, mid) in rivers.items():
            if mid is not None:
                cands.append((GEO_KINDS["river"][2], "river", name, mid, None))
    cands.sort(key=lambda c: -c[0])
    return cands


def _label_order(cands, cap=None):
    """The order the placer considers candidates in: a reserve of water names first
    (strongest of each kind first), then everything else by rank.

    `cands` arrives rank-sorted from `_label_candidates`, so the reserve is taken by
    scanning it once -- which is what keeps both groups internally ranked.

    The reserve is BOUNDED BY THE CAP, and that bound is the whole subtlety. A flat
    "two rivers and two lakes" is a couple of slots on a 24x36 sheet, whose cap is 51 --
    and two thirds of a 9x12 sheet, whose cap is the 6-label floor. Unbounded, the guard
    against water starving became terrain starving: on a small sheet almost nothing but
    water was ever considered. So the reserve may never take more than
    GEO_FLOOR_MAX_SHARE of the cap, handed out one kind at a time so a single kind
    cannot eat the allowance either."""
    if not GEO_KIND_FLOOR or not cands:
        return list(cands)
    room = dict(GEO_KIND_FLOOR)
    if cap is not None:
        allowance = int(cap * GEO_FLOOR_MAX_SHARE)
        if allowance < sum(room.values()):        # share it out round-robin, so a small
            room = {k: 0 for k in room}           # cap trims every kind, not the last
            kinds, i = sorted(GEO_KIND_FLOOR), 0
            while allowance > 0 and kinds:
                k = kinds[i % len(kinds)]
                if room[k] < GEO_KIND_FLOOR[k]:
                    room[k] += 1
                    allowance -= 1
                i += 1
                if i % len(kinds) == 0 and all(room[k] >= GEO_KIND_FLOOR[k] for k in kinds):
                    break
    reserved, rest = [], []
    for c in cands:
        kind = c[1]
        if room.get(kind, 0) > 0:
            room[kind] -= 1
            reserved.append(c)
        else:
            rest.append(c)
    return reserved + rest

def _resample_path(poly, step_px, smooth_px):
    """Densify `poly` to ~step_px spacing, then moving-average smooth it over a
    ~smooth_px window so a name laid along it follows the spine instead of jittering on
    a jagged ridge. Pure geometry; step/smooth arrive in px converted from GROUND metres
    by the caller, so the smoothed spine is identical at any DPI (proof == final)."""
    if len(poly) < 2:
        return [tuple(p) for p in poly]
    dense = []
    for (x0, y0), (x1, y1) in zip(poly, poly[1:]):
        seg = _m.hypot(x1 - x0, y1 - y0)
        n = max(1, int(seg / max(1.0, step_px)))
        for k in range(n):
            t = k / n
            dense.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
    dense.append(tuple(poly[-1]))
    w = int(round(smooth_px / max(1.0, step_px)))
    if w <= 1 or len(dense) <= 2:
        return dense
    xs = [p[0] for p in dense]; ys = [p[1] for p in dense]
    n = len(dense)
    return [((sum(xs[max(0, i-w):min(n, i+w+1)]) / (min(n, i+w+1) - max(0, i-w))),
             (sum(ys[max(0, i-w):min(n, i+w+1)]) / (min(n, i+w+1) - max(0, i-w))))
            for i in range(n)]

def _arclen(poly):
    cum = [0.0]
    for (x0, y0), (x1, y1) in zip(poly, poly[1:]):
        cum.append(cum[-1] + _m.hypot(x1 - x0, y1 - y0))
    return cum

def _point_at(poly, cum, s):
    """(x, y, angle_rad) at arc-length s along poly (clamped to the ends); angle is the
    local tangent in image coords (y down)."""
    s = min(max(s, 0.0), cum[-1])
    i = 0
    while i < len(poly) - 2 and cum[i + 1] < s:
        i += 1
    seg = cum[i + 1] - cum[i]
    t = 0.0 if seg <= 0 else (s - cum[i]) / seg
    (x0, y0), (x1, y1) = poly[i], poly[i + 1]
    return x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, _m.atan2(y1 - y0, x1 - x0)

def _curved_plan(d, poly, text, font, tracking, halo, min_len):
    """Lay `text` along `poly` (px), centered on the spine midpoint. Returns
    (glyphs, bbox) where glyphs is [(ch, cx, cy, angle_rad)] anchored at each glyph
    CENTRE, or None when the spine is shorter than the text or than min_len, or when it
    doubles back through the name -- the caller then falls back to a straight centered
    label, so nothing ever crams or hairpins."""
    cum = _arclen(poly); L = cum[-1]
    if L < min_len:
        return None
    advances = [d.textlength(ch, font=font) + tracking for ch in text]
    T = sum(advances) - tracking                       # drop the trailing track
    if T > L:
        return None
    ascent, descent = font.getmetrics(); th = ascent + descent

    def lay(poly, cum):
        s = (cum[-1] - T) / 2.0
        out = []
        for ch, adv in zip(text, advances):
            gw = adv - tracking
            cx, cy, ang = _point_at(poly, cum, s + gw / 2.0)
            out.append((ch, cx, cy, ang))
            s += adv
        return out

    # Reading direction, decided on the stretch the GLYPHS occupy rather than on the whole
    # spine. Sampling the spine at 25%/75% reads the arms of a long feature, which can point
    # backward while the middle -- where the centered text actually sits -- reads fine; that
    # flipped DIAMOND MOUNTAINS upside down. Near-vertical the x-component decides nothing,
    # so fall back to the rotated-label convention: top-to-bottom, head tilted right.
    glyphs = lay(poly, cum)
    n = len(glyphs)
    mean_cos = sum(_m.cos(g[3]) for g in glyphs) / n
    mean_sin = sum(_m.sin(g[3]) for g in glyphs) / n
    # A spine that doubles back inside the glyph span (BALD HILLS sits on a hairpin) sets
    # half the name against the other half -- no reading direction rescues that, so decline
    # the curve and let the caller set a straight label. Measured on the real plate, the
    # margin is wide: DIAMOND MOUNTAINS bends 0.0 deg across its name, BALD HILLS 134 deg.
    mean_ang = _m.atan2(mean_sin, mean_cos)
    if max(abs((g[3] - mean_ang + _m.pi) % (2 * _m.pi) - _m.pi)
           for g in glyphs) > GEO_CURVE_MAX_BEND:
        return None
    vertical = abs(mean_cos) < GEO_CURVE_VERTICAL_COS
    if (mean_sin < 0) if vertical else (mean_cos < 0):
        poly = poly[::-1]; cum = _arclen(poly)
        glyphs = lay(poly, cum)

    minx = miny = 1e18; maxx = maxy = -1e18
    for (ch, cx, cy, _), adv in zip(glyphs, advances):
        r = th / 2 + (adv - tracking) / 2 + halo       # conservative per-glyph footprint
        minx = min(minx, cx - r); maxx = max(maxx, cx + r)
        miny = min(miny, cy - r); maxy = max(maxy, cy + r)
    return glyphs, (round(minx), round(miny), round(maxx), round(maxy))

def _draw_glyph_rotated(img, ch, center, angle_rad, font, halo, halo_mask=None):
    """One glyph, centred at `center` and rotated to the path tangent. With
    `halo_mask` (an "L" sheet) the glyph's halo stroke is stamped into the mask, for
    _composite_halo to lay down as paper before any ink; without it, the ink alone is
    drawn. angle_rad is measured y-down, so the tile rotates by -angle to align its +x
    axis with the tangent."""
    l, t, r, b = font.getbbox(ch)
    gw, gh = r - l, b - t
    if gw <= 0 or gh <= 0:
        return
    pad = halo + 2
    size = (gw + 2 * pad, gh + 2 * pad)
    ox, oy = pad - l, pad - t
    if halo_mask is not None:
        tile = Image.new("L", size, 0)
        ImageDraw.Draw(tile).text((ox, oy), ch, font=font, fill=255,
                                  stroke_width=halo, stroke_fill=255)
        rot = tile.rotate(-_m.degrees(angle_rad), expand=True, resample=Image.BILINEAR)
        x0 = round(center[0] - rot.width / 2); y0 = round(center[1] - rot.height / 2)
        box = (x0, y0, x0 + rot.width, y0 + rot.height)
        halo_mask.paste(ImageChops.lighter(halo_mask.crop(box), rot), box)
        return
    tile = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((ox, oy), ch, font=font, fill=GEO_LABEL_INK + (255,))
    rot = tile.rotate(-_m.degrees(angle_rad), expand=True, resample=Image.BILINEAR)
    img.alpha_composite(rot, (round(center[0] - rot.width / 2),
                              round(center[1] - rot.height / 2)))

def _composite_halo(img, halo_mask, dpi):
    """Lay the paper halo down from its mask: the solid stroke at GEO_HALO_ALPHA, and
    past it a Gaussian feather GEO_HALO_SOFT_PT wide (physical, so proof and final
    match). Only the mask's bounding box, padded by the feather, is processed."""
    bbox = halo_mask.getbbox()
    if bbox is None:
        return img
    soft = _pt_to_px(GEO_HALO_SOFT_PT, dpi)
    grow = _m.ceil(3 * soft) + 1
    box = (max(0, bbox[0] - grow), max(0, bbox[1] - grow),
           min(img.width, bbox[2] + grow), min(img.height, bbox[3] + grow))
    # uint8 throughout (lookup tables, not float arrays): a 24x36 final is 78 Mpx
    crisp = halo_mask.crop(box)
    feather = crisp.filter(ImageFilter.GaussianBlur(soft)).point(
        [min(255, round(v * GEO_HALO_SOFT_GAIN)) for v in range(256)])
    a = ImageChops.lighter(crisp, feather).point(
        [round(v * GEO_HALO_ALPHA / 255) for v in range(256)])
    paper = Image.new("RGBA", crisp.size, GEO_LABEL_HALO + (0,))
    paper.putalpha(a)
    img.alpha_composite(paper, (box[0], box[1]))
    return img

def _draw_leader(d, anchor, label_box, dpi):
    """A hairline haloed leader from a displaced label back to its feature anchor, ending in
    a small anchor dot -- the NatGeo/Swiss convention for a decluttered cluster. Drawn UNDER
    the label text; physical widths (points) so proof == final."""
    ax, ay = anchor
    lx0, ly0, lx1, ly1 = label_box
    tx = min(max(ax, lx0), lx1)                       # nearest point on the box to the anchor
    ty = min(max(ay, ly0), ly1)
    w = max(1, round(_pt_to_px(GEO_LEADER_PT, dpi)))
    hw = w + 2 * max(1, round(_pt_to_px(GEO_HALO_PT, dpi)))
    d.line([(ax, ay), (tx, ty)], fill=GEO_LABEL_HALO + (235,), width=hw)   # paper halo
    d.line([(ax, ay), (tx, ty)], fill=GEO_LABEL_INK + (255,), width=w)     # ink
    r = max(2, hw)
    d.ellipse([ax - r, ay - r, ax + r, ay + r], fill=GEO_LABEL_INK + (255,),
              outline=GEO_LABEL_HALO + (235,), width=max(1, w))

def _leader_bounds(anchor, label_box, dpi):
    """The box a leader and its anchor dot are painted in: (x0, y0, x1, y1), right and
    bottom exclusive. It repeats the arithmetic of _draw_leader, and a test holds the
    two together. The dot is at least as wide as the haloed line, so its radius is
    the margin on every side."""
    ax, ay = anchor
    lx0, ly0, lx1, ly1 = label_box
    tx = min(max(ax, lx0), lx1)
    ty = min(max(ay, ly0), ly1)
    w = max(1, round(_pt_to_px(GEO_LEADER_PT, dpi)))
    r = max(2, w + 2 * max(1, round(_pt_to_px(GEO_HALO_PT, dpi))))
    return (min(ax, tx) - r, min(ay, ty) - r, max(ax, tx) + r + 1, max(ay, ty) + r + 1)

def _place_point_label(ax, ay, tw, th, halo, dpi, in_frame, overlaps, route_mask,
                       out_w, out_h, leader_ok=None):
    """Smart point-label placement: try a ranked ring of offset positions (Imhof order --
    centered first so uncrowded sheets read as before, then the four adjacent diagonals,
    then pushed-out slots) and keep the first whose haloed box is in-frame, clears every
    placed box, and -- on the first pass -- avoids the drawn route. A second pass tolerates
    the route but widens the halo, because a name crossing the line still beats a dropped
    name. Returns (x0, y0, halo, leader_box): leader_box is the ink box when the chosen slot
    is a pushed-out one (draw a leader) else None; or None to drop the name entirely.
    leader_ok(anchor, leader_box) is the test a set adds for a pushed-out slot: False
    when the leader may not be drawn there. None, as on a single sheet, adds no test."""
    gap = max(2.0, _pt_to_px(GEO_LABEL_GAP_PT, dpi))
    dx, dy = tw / 2 + gap, th / 2 + gap
    ring = [(0.0, 0.0, False),                                   # centered on the anchor
            (dx, -dy, False), (-dx, -dy, False),                 # upper-right, upper-left
            (dx, dy, False), (-dx, dy, False),                   # lower-right, lower-left
            (2.2 * dx, -2.0 * dy, True), (-2.2 * dx, -2.0 * dy, True),   # pushed diagonals
            (2.2 * dx, 2.0 * dy, True), (-2.2 * dx, 2.0 * dy, True),
            (0.0, -2.6 * dy, True), (0.0, 2.6 * dy, True)]       # pushed above / below

    def route_frac(x0, y0, hl):
        if route_mask is None:
            return 0.0
        bx0, by0 = max(0, x0 - hl), max(0, y0 - hl)
        bx1, by1 = min(out_w, x0 + tw + hl), min(out_h, y0 + th + hl)
        if bx1 <= bx0 or by1 <= by0:
            return 0.0
        sub = route_mask[by0:by1, bx0:bx1]
        return float(sub.mean()) if sub.size else 0.0

    for allow_route in (False, True):
        hl = halo if not allow_route else halo * 2       # a forced crossing gets a wider halo
        for ox, oy, is_leader in ring:
            x0 = round(ax - tw / 2 + ox)
            y0 = round(ay - th / 2 + oy)
            box = (x0 - hl, y0 - hl, x0 + tw + hl, y0 + th + hl)
            if not in_frame(box) or overlaps(box):
                continue
            if not allow_route and route_frac(x0, y0, hl) > GEO_ROUTE_TOL:
                continue
            leader_box = (x0, y0, x0 + tw, y0 + th) if is_leader else None
            if (leader_box and leader_ok is not None
                    and not leader_ok((round(ax), round(ay)), leader_box)):
                continue
            return x0, y0, hl, leader_box
    return None

def _marker_spots(spec, out_w, out_h):
    """Each marker on the sheet as (cx, cy, i, hotspot)."""
    return [(cx, cy, i, hs) for i, hs in enumerate(spec.hotspots)
            for (cx, cy) in [_crs_to_px(hs["x"], hs["y"], spec.crop, out_w, out_h)]
            if 0 <= cx <= out_w and 0 <= cy <= out_h]

def _marker_rects(spec, d, out_w, out_h, dpi):
    """The rects a marker occupies: its disc and its label plate, as _draw_markers
    paints them. A band's numbered photo mark has no plate: its caption hangs in the band."""
    dia = max(5, round(spec.marker_diameter_in * dpi))
    r = dia / 2.0
    font = fonts.font(max(8, round(_pt_to_px(spec.label_pt, dpi))))
    numbered = set(_photo_indices(spec)) if _band_active(spec) else set()
    rects = []
    for cx, cy, i, hs in _marker_spots(spec, out_w, out_h):
        rects.append((cx - r, cy - r, cx + r, cy + r))
        label = (hs.get("label") or "").strip()
        if label and i not in numbered:
            x, kw = _marker_label_slot(spec, cx, r, dia, dpi, out_w)
            x, y, tw, th, pad, _, _ = _label_plate(d, label, x, cy, font, out_w, out_h, **kw)
            rects.append((x, y, x + tw + 2*pad, y + th + 2*pad))
    return rects

def _names_a_marker_prints(cands, spec, out_w, out_h, dpi):
    """The candidates less the ones a marker already names: the same name within
    MARKER_NAME_SAME_IN of its marker is the same place, and printing it twice leaves a
    stub beside the pin. Farther off it is a namesake, and stays."""
    near = round(MARKER_NAME_SAME_IN * dpi)
    spots = [(cx, cy, (hs.get("label") or "").strip().casefold())
             for cx, cy, _, hs in _marker_spots(spec, out_w, out_h)]
    def repeated(cand):
        _, _, name, (ax, ay), *_ = cand
        return any(label == name.casefold() and (ax - cx)**2 + (ay - cy)**2 <= near**2
                   for cx, cy, label in spots)
    return [c for c in cands if not repeated(c)]

def _label_keepout(spec, d, out_w, out_h, dpi, trim=None):
    """The occupied rects auto label placement must avoid: the furniture stack's
    measured boxes, the clear bands, and the elevation strip's exact rect."""
    canvas = Canvas(spec.crop, out_w, out_h, dpi)
    trim_box = Box(*trim) if trim is not None else canvas.box
    ftrim = Box(*panel_geo.furniture_trim_px(spec, dpi, trim_box))
    corner = furniture.stack(spec, canvas, ftrim)
    keepout = list(corner.boxes)
    if spec.top_clear_frac > 0:
        keepout.append((0, 0, out_w, round(spec.top_clear_frac * out_h)))
    if spec.bottom_clear_frac > 0:
        keepout.append((0, out_h - round(spec.bottom_clear_frac * out_h), out_w, out_h))
    if spec.profile:
        keepout.append(furniture.profile_rect(spec, canvas, ftrim, corner))
    if panel_geo.is_set(spec):
        keepout += panel_geo.seam_bands_px(spec, dpi, round(GEO_EDGE_IN * dpi))
        frames = [Box(*r) for r in panel_geo.panel_rects_px(spec, dpi)]
        keepout += [m.box for m in furniture.panel_marks(spec, canvas, frames)]
    if _band_active(spec):
        keepout.append(_band_strip_px(spec, out_w, out_h, dpi, trim_box))
    return keepout


def _draw_labels(img, labels, hydro, spec, out_w, out_h, dpi, trim=None):
    """Place named geography with priority + greedy collision avoidance: strongest
    names first (range > summit > lake > pass > valley > river), each kept only if its
    haloed text box clears every already-placed box and the bottom-left cartouche/
    compass keep-out. A density cap keeps a name-dense region from over-inking.

    In smart mode (spec.label_place == "smart") each point label tries a ranked ring of
    offset slots instead of a single centered box, treats the drawn route as an obstacle,
    and draws a leader from a pushed-out name back to its feature (_place_point_label).
    On a set, a name whose feature lies in a seam band is not drawn, and a pushed-out
    slot is refused when its leader would enter a band.
    "anchor" (the default) is the original single-centered-position, drop-on-overlap
    placement, byte-identical to before."""
    cands = _label_candidates(labels, hydro, spec, out_w, out_h)
    cands = _names_a_marker_prints(cands, spec, out_w, out_h, dpi)
    if not cands:
        return img
    d = ImageDraw.Draw(img, "RGBA")
    edge = round(GEO_EDGE_IN * dpi)
    halo = max(1, round(_pt_to_px(GEO_HALO_PT, dpi)))
    cap = max(6, round(spec.print_w_in * spec.print_h_in / 100.0 * GEO_LABELS_PER_100IN2))
    # keep-out for the sheet furniture (cartouche + compass corner, clear bands, and
    # -- rev 2 -- the exact elevation-strip rect): one shared builder so the drawn
    # furniture and the placement obstacles can't drift.
    keepout = _label_keepout(spec, d, out_w, out_h, dpi, trim=trim)
    # the open-ground photo frames: a name under a box is a name nobody reads. Here and
    # not in _label_keepout, which occupancy() reads: the layout must not avoid its own
    # previous boxes.
    frames = _photo_frame_rects(spec, out_w, out_h, dpi, trim=trim)
    keepout += frames
    # a marker draws over the names, so a name under its plate is half a name. Here and
    # not in _label_keepout, for the same reason as the frames: occupancy() reads that.
    keepout += _marker_rects(spec, d, out_w, out_h, dpi)
    placed, occupied = [], list(keepout)

    def overlaps(box):
        ax0, ay0, ax1, ay1 = box
        for bx0, by0, bx1, by1 in occupied:
            if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
                return True
        return False

    # ground metres per output px -> spine smoothing sized in GROUND units, so the
    # curved geometry (and thus every glyph angle) is identical at proof and final dpi.
    gpp = (spec.crop[2] - spec.crop[0]) / out_w
    smooth_px = GEO_PATH_SMOOTH_M / gpp
    min_path = round(GEO_MIN_PATH_IN * dpi)

    def in_frame(box):
        return not (box[0] < edge or box[1] < edge or box[2] > out_w - edge or box[3] > out_h - edge)

    # smart mode: the drawn route as a placement obstacle. One coverage mask at
    # the ribbon+halo width, so a name is kept off the journey it describes. Boolean so _place_point_label averages presence.
    route_mask = None
    if spec.label_place == "smart" and spec.tracks:
        canvas = Canvas(spec.crop, out_w, out_h, dpi)
        route_mask = route.coverage(canvas, spec.tracks, route.journeys(spec),
                                    route.ribbon_px(spec, canvas)) > GEO_ROUTE_PRESENT

    # smart mode: a leader and its anchor dot stay out of each seam band of a set, as the
    # name does, and out of each open-ground photo frame. A leader into a gap strip points
    # at ground that is never printed, and a leader across a seam is cut in two; a leader
    # or dot over a photo frame is painted onto the picture, and the feature under a frame
    # is not drawn (the photo is what shows there). The seam bands are the ones in the
    # keep-out. With no set and no photo the list is empty and nothing changes.
    seams, leader_ok = [], None
    if spec.label_place == "smart":
        if panel_geo.is_set(spec):
            seams = panel_geo.seam_bands_px(spec, dpi, edge)
        seams = seams + frames
    if seams:
        def leader_ok(anchor, label_box):
            lx0, ly0, lx1, ly1 = _leader_bounds(anchor, label_box, dpi)
            return not any(lx0 < bx1 and bx0 < lx1 and ly0 < by1 and by0 < ly1
                           for bx0, by0, bx1, by1 in seams)

    for rank, kind, name, (ax, ay), path in _label_order(cands, cap):
        if len(placed) >= cap:
            break
        pt_size, caps, _, role = GEO_KINDS[kind]
        # casing follows the binding (small-caps faces want lowercase); tracking follows
        # the REGISTER -- an area name stays letterspaced in either casing.
        text = name.upper() if caps and fonts.role_case(role) == "upper" else name
        px = _pt_to_px(pt_size, dpi) * fonts.size_scale(role, caps=caps)
        tracking = px * GEO_TRACKING_EM if caps else 0
        font = fonts.font(max(9, round(px)), role)

        # curved along the spine for a long-enough linear landform; else straight.
        if kind in GEO_CURVE_KINDS and path and len(path) >= 2:
            spine = _resample_path(path, max(1.0, smooth_px / 6.0), smooth_px)
            plan = _curved_plan(d, spine, text, font, tracking, halo, min_path)
            if plan is not None:
                glyphs, box = plan
                if in_frame(box) and not overlaps(box):
                    occupied.append(box)
                    placed.append(("curved", glyphs, font, halo))
                continue

        tw = fonts.Tracked(font, tracking).width(text)
        l, t, r, b = d.textbbox((0, 0), text, font=font)
        th = b - t
        if spec.label_place == "smart":
            if any(bx0 <= ax < bx1 and by0 <= ay < by1 for bx0, by0, bx1, by1 in seams):
                continue          # the feature is behind a gap strip, on a seam or under a photo
            place = _place_point_label(ax, ay, tw, th, halo, dpi, in_frame, overlaps,
                                       route_mask, out_w, out_h, leader_ok=leader_ok)
            if place is None:
                continue
            x0, y0, lhalo, leader_box = place
            occupied.append((x0 - lhalo, y0 - lhalo, x0 + tw + lhalo, y0 + th + lhalo))
            leader = ((round(ax), round(ay)), leader_box) if leader_box else None
            placed.append(("straight", x0, y0 - t, text, font, tracking, lhalo, leader))
        else:
            x0 = round(ax - tw / 2)              # centered on the anchor
            y0 = round(ay - th / 2)
            box = (x0 - halo, y0 - halo, x0 + tw + halo, y0 + th + halo)
            if not in_frame(box) or overlaps(box):
                continue
            occupied.append(box)
            placed.append(("straight", x0, y0 - t, text, font, tracking, halo, None))

    if not placed:
        return img
    # three passes so no name's paper covers another name's ink: pushed-out smart
    # labels' leaders, then every halo as one paper layer (a solid stroke with a soft
    # feather, _composite_halo), then every name's ink on top.
    for entry in placed:
        if entry[0] == "straight" and entry[7] is not None:
            _draw_leader(d, entry[7][0], entry[7][1], dpi)
    halo_mask = Image.new("L", img.size, 0)
    hd = ImageDraw.Draw(halo_mask)
    for entry in placed:
        if entry[0] == "curved":
            _, glyphs, font, halo = entry
            for ch, cx, cy, ang in glyphs:
                _draw_glyph_rotated(img, ch, (cx, cy), ang, font, halo, halo_mask=halo_mask)
        else:
            _, x0, y0, text, font, tracking, halo, _ = entry
            fonts.Tracked(font, tracking, halo).draw(hd, (x0, y0), text, 255)
    _composite_halo(img, halo_mask, dpi)
    d = ImageDraw.Draw(img, "RGBA")
    for entry in placed:
        if entry[0] == "curved":
            _, glyphs, font, halo = entry
            for ch, cx, cy, ang in glyphs:
                _draw_glyph_rotated(img, ch, (cx, cy), ang, font, halo)
        else:
            _, x0, y0, text, font, tracking, halo, _ = entry
            fonts.Tracked(font, tracking).draw(d, (x0, y0), text, GEO_LABEL_INK + (255,))
    return img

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
    return _draw_labels(himg, labels, hydro, spec, out_w, out_h, dpi, trim=trim)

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
    img = _draw_markers(img, paint, lum, out_w, out_h, dpi)
    img = _draw_photos(img, paint, out_w, out_h, dpi,   # personal photos: the top layer
                       trim=trim_box, sheet=spec)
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
    where the drawn route is, grown by PHOTO_ROUTE_CLEARANCE_IN; rects are the label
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
                           width + 2 * round(PHOTO_ROUTE_CLEARANCE_IN * dpi)) > GEO_ROUTE_PRESENT
    d = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    rects = [tuple(int(v) for v in r)
             for r in _label_keepout(spec, d, out_w, out_h, dpi, trim=trim)]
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
