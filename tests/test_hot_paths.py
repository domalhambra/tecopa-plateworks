# tests/test_hot_paths.py
"""Differential tests for the vectorized hot paths.

Four scalar loops were replaced with array maths for speed: the visit rasterizer
behind the hotspot pass, the track-colour ramp, the DEM point sampler, and the
polyline projection. Every one of them feeds pixels, so "faster" is only acceptable
if it is also *identical* -- a poster printed before the rewrite must reprint
byte-for-byte after it (the forever-contract).

Each test therefore keeps the ORIGINAL scalar implementation inline and asserts the
new one agrees on adversarial input: degenerate tracks, duplicate vertices, points
outside the plate, values exactly on a ramp stop, NaN and infinity. They are cheap
and they are the reason the rewrites can be trusted; do not replace them with a
"looks about right" tolerance.
"""
import dataclasses
import json
import os

import numpy as np
import pytest
import rasterio

from app import density, render, route
from app.canvas import Canvas
from app.relief import grain
from app.ingest import Track
from app.spec import CompositionSpec

REGION_DIR = "regions/lassen_ca"


def _cfg():
    return json.load(open(os.path.join(REGION_DIR, "region.json")))


# --------------------------------------------------------------------------
# 1. density._rasterize_visits -- the upload path's visitation grid
# --------------------------------------------------------------------------

def _scalar_rasterize_visits(tracks, bounds, cell_m):
    """The pre-vectorization implementation, verbatim."""
    min_x, min_y, max_x, max_y = bounds
    nx = max(1, int((max_x - min_x) / cell_m))
    ny = max(1, int((max_y - min_y) / cell_m))
    sets = [[set() for _ in range(nx)] for _ in range(ny)]
    for i, t in enumerate(tracks):
        key = t.day or f"__anon-{i}"
        c = t.coords
        seg_len = np.hypot(np.diff(c[:, 0]), np.diff(c[:, 1]))
        for j in range(len(c) - 1):
            n_pts = max(2, int(seg_len[j] / (cell_m * 0.5)) + 1)
            xs = np.linspace(c[j, 0], c[j + 1, 0], n_pts)
            ys = np.linspace(c[j, 1], c[j + 1, 1], n_pts)
            for x, y in zip(xs, ys):
                gx = int((x - min_x) / cell_m)
                gy = int((max_y - y) / cell_m)
                if 0 <= gx < nx and 0 <= gy < ny:
                    sets[gy][gx].add(key)
    return np.array([[len(sets[j][i]) for i in range(nx)] for j in range(ny)],
                    dtype=float), nx, ny


def _fuzz_tracks(rng, bounds):
    tracks = []
    for k in range(int(rng.integers(1, 7))):
        n = int(rng.integers(0, 2) if rng.random() < 0.15 else rng.integers(0, 40))
        coords = (np.column_stack([rng.uniform(bounds[0] - 8000, bounds[2] + 8000, n),
                                   rng.uniform(bounds[1] - 8000, bounds[3] + 8000, n)])
                  if n else np.zeros((0, 2)))
        if n >= 2 and rng.random() < 0.3:
            coords[1] = coords[0]                    # a duplicated vertex
        day = None if rng.random() < 0.3 else f"2026-01-{int(rng.integers(1, 4)):02d}"
        tracks.append(Track(track_id=f"t{k}", coords=coords, day=day))
    return tracks


@pytest.mark.parametrize("cell_m", [250.0, 1000.0, 3333.0])
def test_visit_grid_matches_the_scalar_rasterizer(cell_m):
    bounds = (500000.0, 4400000.0, 560000.0, 4470000.0)
    rng = np.random.default_rng(0)
    for _ in range(25):
        tracks = _fuzz_tracks(rng, bounds)
        want, nxw, nyw = _scalar_rasterize_visits(tracks, bounds, cell_m)
        got, nxg, nyg = density._rasterize_visits(tracks, bounds, cell_m)
        assert (nxg, nyg) == (nxw, nyw)
        assert np.array_equal(got, want)


def test_shared_days_still_count_as_one_visit():
    """The grid counts DISTINCT journeys, not track segments -- the property the
    grid-of-sets encoded and the (cell, key) de-duplication has to preserve."""
    bounds = (0.0, 0.0, 10000.0, 10000.0)
    line = np.array([[1000.0, 5000.0], [9000.0, 5000.0]])
    same_day = [Track("a", line, "2026-01-01"), Track("b", line.copy(), "2026-01-01")]
    two_days = [Track("a", line, "2026-01-01"), Track("b", line.copy(), "2026-01-02")]
    g1, _, _ = density._rasterize_visits(same_day, bounds, 500.0)
    g2, _, _ = density._rasterize_visits(two_days, bounds, 500.0)
    assert g1.max() == 1
    assert g2.max() == 2


def test_dateless_tracks_each_count_separately():
    bounds = (0.0, 0.0, 10000.0, 10000.0)
    line = np.array([[1000.0, 5000.0], [9000.0, 5000.0]])
    tracks = [Track("a", line, None), Track("b", line.copy(), None)]
    grid, _, _ = density._rasterize_visits(tracks, bounds, 500.0)
    assert grid.max() == 2


# --------------------------------------------------------------------------
# 2. route._ramp -- the per-vertex track colour ramp
# --------------------------------------------------------------------------

def _scalar_ramp(stops, t):
    """The plain definition of the colour ramp, one value at a time: the reference."""
    t = 0.0 if not np.isfinite(t) else float(min(1.0, max(0.0, t)))
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t <= t1:
            f = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
            return tuple(int(round(c0[k] + (c1[k] - c0[k]) * f)) for k in range(3))
    return stops[-1][1]


@pytest.mark.parametrize("stops", [route.ELEVATION_RAMP, route.GRADE_RAMP])
def test_ramp_array_matches_the_scalar_ramp(stops):
    stop_ts = np.array([s[0] for s in stops])
    vals = np.concatenate([
        np.random.default_rng(7).uniform(-0.5, 1.5, 3000),
        np.array([0.0, 1.0, -0.0, np.nan, np.inf, -np.inf]),
        stop_ts, stop_ts - 1e-16, stop_ts + 1e-16,     # exactly on / astride a stop
        np.linspace(0.0, 1.0, 2001),                   # dense: hits half-way roundings
    ])
    want = np.array([_scalar_ramp(stops, v) for v in vals], np.uint8)
    assert np.array_equal(route._ramp(stops, vals), want)


def test_ramp_array_handles_an_empty_track():
    assert route._ramp(route.ELEVATION_RAMP, np.zeros(0)).shape == (0, 3)


# --------------------------------------------------------------------------
# 3. route.elevations -- bulk DEM point sampling
# --------------------------------------------------------------------------

def _dem_path():
    return os.path.join(REGION_DIR, _cfg()["dem_path"])


@pytest.mark.parametrize("where", ["inside", "straddling", "corners", "single"])
def test_bulk_dem_sampling_matches_rasterio_sample(where):
    cfg = _cfg()
    bx = cfg["bounds"]
    rng = np.random.default_rng(3)
    if where == "inside":
        xy = np.column_stack([rng.uniform(bx[0], bx[2], 2000),
                              rng.uniform(bx[1], bx[3], 2000)])
    elif where == "straddling":                  # half the points off the plate
        xy = np.column_stack([rng.uniform(bx[0] - 5e4, bx[2] + 5e4, 1500),
                              rng.uniform(bx[1] - 5e4, bx[3] + 5e4, 1500)])
    elif where == "corners":
        xy = np.array([[bx[0], bx[1]], [bx[2], bx[3]], [bx[0], bx[3]],
                       [bx[2], bx[1]], [bx[0] - 1.0, bx[1] - 1.0]])
    else:
        xy = np.array([[(bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2]])
    with rasterio.open(_dem_path()) as ds:
        want = np.array([v[0] for v in ds.sample(
            [(float(x), float(y)) for x, y in xy])], dtype=float)
        rows, cols = (np.asarray(v) for v in rasterio.transform.rowcol(ds.transform, *xy.T))
        want[(rows < 0) | (rows >= ds.height) | (cols < 0) | (cols >= ds.width)
             | (want == ds.nodata)] = np.nan
        got = route.elevations(ds, xy)
    assert np.array_equal(got, want, equal_nan=True)


def test_bulk_sampling_falls_back_when_the_window_would_be_huge(monkeypatch):
    """A trip scattered across a corridor plate must not pull the whole raster into
    memory to sample a few points -- past the budget it reverts to point reads, and
    the values are the same either way."""
    cfg = _cfg()
    bx = cfg["bounds"]
    xy = np.array([[bx[0] + 10.0, bx[1] + 10.0], [bx[2] - 10.0, bx[3] - 10.0]])
    with rasterio.open(_dem_path()) as ds:
        windowed = route.elevations(ds, xy)
        monkeypatch.setattr(route, "DEM_WINDOW_MAX_PX", 1)
        per_point = route.elevations(ds, xy)
    assert np.array_equal(windowed, per_point, equal_nan=True)


# --------------------------------------------------------------------------
# 4. Canvas.line -- projecting a route to sheet pixels
# --------------------------------------------------------------------------

def test_polyline_projection_matches_the_per_vertex_form():
    rng = np.random.default_rng(11)
    for _ in range(150):
        x0, y0 = rng.uniform(2e5, 8e5), rng.uniform(4e6, 5e6)
        crop = (x0, y0, x0 + rng.uniform(1e3, 1e5), y0 + rng.uniform(1e3, 1e5))
        out_w, out_h = int(rng.integers(10, 6000)), int(rng.integers(10, 6000))
        n = int(rng.integers(0, 50))
        track = (np.column_stack([rng.uniform(crop[0] - 1e4, crop[2] + 1e4, n),
                                  rng.uniform(crop[1] - 1e4, crop[3] + 1e4, n)])
                 if n else np.zeros((0, 2)))
        canvas = Canvas(crop, out_w, out_h, 96)
        assert canvas.line(track) == [canvas.at(x, y) for x, y in track]
        assert canvas.line(track) == [render._crs_to_px(x, y, crop, out_w, out_h)
                                      for x, y in track]


# --------------------------------------------------------------------------
# 5. the font cache -- shared instances must not leak across threads
# --------------------------------------------------------------------------

def test_font_cache_returns_one_instance_per_thread_and_size():
    from app import fonts
    a = fonts.font(24)
    assert fonts.font(24) is a
    assert fonts.font(25) is not a
    out = {}

    def other():
        out["font"] = fonts.font(24)

    import threading
    t = threading.Thread(target=other)
    t.start()
    t.join()
    # Pillow's FreeTypeFont wraps one FT_Face and is not thread-safe; two render
    # threads must never share one (invariant 3 -- determinism).
    assert out["font"] is not a


def test_font_cache_follows_the_env_override(monkeypatch):
    from app import fonts
    plain = fonts.font(30)
    monkeypatch.setenv("TECOPA_FONT", "DejaVuSans.ttf")
    assert fonts.font(30) is not plain


# --------------------------------------------------------------------------
# 6. route.ink -- the blend, over a strand's own pixels only
# --------------------------------------------------------------------------
# A strand keeps the pixels where its ink or its halo is not zero. Anywhere else the blend
# is `sheet * 1.0 + colour * 0.0`, which is `sheet` in float32. The reference below blends
# the whole sheet, and the two must agree to the last bit.

def _dense_ink(base, spec):
    """The same route, blended over every pixel of the sheet."""
    canvas, groups = Canvas.of(spec, _COMP_DPI), route.journeys(spec)
    colours = route.track_colours(spec, REGION_DIR, _cfg())
    field = None if colours is None else route._colour_field(spec, canvas, colours)
    tooth = np.clip(grain(base.shape[:2], max(1.0, spec.grain_cell_in * _COMP_DPI),
                          route.INK_GRAIN, spec.seed), 0, 1).reshape(-1, 1)
    sheet = base.reshape(-1, 3).astype(np.float32) / 255.0
    parts = [[g] for g in route.oldest_first(spec, groups)] if spec.track_weave else [groups]
    for part in parts:
        ink, casing = route._rasters(spec, canvas, part)
        if casing is not None:
            halo = (spec.track_halo * np.clip(casing, 0, 1))[:, None]
            sheet = sheet * (1 - halo) + np.array(route.TRACK_CASING, np.float32) / 255.0 * halo
        op = np.clip(ink, 0.0, spec.track_max_darken)[:, None] * tooth
        colour = np.array(spec.track_rgb, np.float32) / 255.0 if field is None else field
        sheet = sheet * (1 - op) + colour * op
    return (np.clip(sheet, 0, 1) * 255).astype(np.uint8).reshape(base.shape)


_COMP_DPI = 96


def _comp_spec(n_journeys=3, **kw):
    """Three dated journeys that CROSS. One journey makes the weave and the worn-width
    terms inert, so a claim about them would pass vacuously."""
    cfg = _cfg()
    bx = cfg["bounds"]
    cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
    crop = (cx - 13500, cy - 18000, cx + 13500, cy + 18000)
    d = dict(region_id="lassen_ca", crs=cfg["crs"], crop=crop,
             print_w_in=9, print_h_in=12, native_resolution_m=10,
             tracks=[], track_days=[], hotspots=[], seed=7)
    d.update(kw)
    s = CompositionSpec(**d)
    x0, y0, x1, y1 = s.crop
    tracks, days = [], []
    for i in range(n_journeys):
        y = y0 + (y1 - y0) * (i + 1) / (n_journeys + 1)
        tracks.append(np.array([[x0 + 1500, y], [x1 - 1500, y + (y1 - y0) * 0.10]]))
        days.append(f"2026-0{i + 1}-01")
    cxm = (x0 + x1) / 2
    tracks.append(np.array([[cxm - 1000, y0 + 1500], [cxm + 1000, y1 - 1500]]))
    days.append(days[0])
    return dataclasses.replace(s, tracks=tracks, track_days=days)


def _strands(spec):
    return route.strands(spec, Canvas.of(spec, _COMP_DPI), route.journeys(spec),
                         route.track_colours(spec, REGION_DIR, _cfg()))


def _sheet(spec, seed=3):
    """A sheet of noise, so a write to the wrong pixel cannot hide in a flat field."""
    w, h = spec.pixel_size(_COMP_DPI)
    return np.random.default_rng(seed).integers(0, 256, (h, w, 3), dtype=np.uint8)


_COMP_CASES = {
    "plain": {},
    "no_halo": {"track_halo": 0.0},
    "halo_full": {"track_halo": 0.9},        # the STYLE_BOUNDS ceiling, not past it
    "colour_field": {"track_color_by": "elevation"},
    "weave": {"track_weave": True},
    "weave_colour": {"track_weave": True, "track_color_by": "elevation"},
    "low_darken": {"track_max_darken": 0.35},
    "single_journey": {"n_journeys": 1},
}


@pytest.mark.parametrize("case", list(_COMP_CASES))
def test_ink_on_its_own_pixels_is_the_whole_sheet_blend_to_the_last_bit(case):
    spec = _comp_spec(**_COMP_CASES[case])
    base = _sheet(spec)
    before = base.copy()
    got = route.ink(base, spec, _strands(spec))
    assert np.array_equal(got, _dense_ink(base, spec))
    assert not np.array_equal(got, base), "nothing was inked, so the match proves nothing"
    assert np.array_equal(base, before), "a film inks many frames onto one base"


def test_a_sheet_that_is_a_slice_of_a_wider_array_is_inked_too():
    spec = _comp_spec()
    base = _sheet(spec)
    sliced = np.dstack([base, base[..., :1]])[..., :3]
    assert not sliced.flags.c_contiguous
    strands = _strands(spec)
    assert np.array_equal(route.ink(sliced, spec, strands), route.ink(base, spec, strands))


def test_a_poster_with_no_tracks_has_no_strand_and_keeps_its_sheet():
    spec = dataclasses.replace(_comp_spec(), tracks=[], track_days=[])
    base = _sheet(spec)
    assert _strands(spec) == [] and np.array_equal(route.ink(base, spec, []), base)
