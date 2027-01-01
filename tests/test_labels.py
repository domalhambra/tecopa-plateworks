# tests/test_labels.py
"""Named-geography labels: off is a strict no-op, candidates only surface in-crop,
priority + collision keep the sheet legible, and placement is DPI-stable (proof==final)."""
import json
import os
import numpy as np
from PIL import Image, ImageDraw

from app import render
from app.spec import CompositionSpec
from conftest import synthetic_region

REGION_DIR = synthetic_region("lassen_ca")   # never the ambient plate: see conftest


def _cfg():
    return json.load(open(os.path.join(REGION_DIR, "region.json")))

def _spec(labels=False, print_w=9, print_h=12, **kw):
    cfg = _cfg(); bx = cfg["bounds"]
    cx = (bx[0] + bx[2]) / 2; cy = (bx[1] + bx[3]) / 2
    half = 18000.0
    crop = (cx - half, cy - half * print_h / print_w, cx + half, cy + half * print_h / print_w)
    return CompositionSpec(region_id="lassen_ca", crs=cfg["crs"], crop=crop,
                           print_w_in=print_w, print_h_in=print_h, native_resolution_m=10,
                           tracks=[], hotspots=[], seed=7, title_text="-", compass=False,
                           labels=labels, **kw)

# a couple of synthetic labels guaranteed to land in the test crop, plus one far away
def _labels_for(spec):
    cfg = _cfg()
    cx = (spec.crop[0] + spec.crop[2]) / 2; cy = (spec.crop[1] + spec.crop[3]) / 2
    return {"crs": cfg["crs"], "features": [
        {"name": "Test Range", "kind": "range", "rank": 100,
         "coords": [[cx - 4000, cy], [cx, cy], [cx + 4000, cy]]},
        {"name": "Test Peak", "kind": "summit", "rank": 85, "coords": [[cx + 3000, cy - 4000]]},
        {"name": "Faraway Peak", "kind": "summit", "rank": 85,
         "coords": [[cfg["bounds"][0] - 50000, cfg["bounds"][1] - 50000]]},  # off-crop
    ]}


def test_labels_off_is_a_strict_noop():
    nw = {"lakes": [], "rivers": []}
    off = np.asarray(render.rasterize(_spec(labels=False), dpi=96, region_dir=REGION_DIR,
                                      hydro=nw, labels=_labels_for(_spec())))
    base = np.asarray(render.rasterize(_spec(labels=False), dpi=96, region_dir=REGION_DIR,
                                       hydro=nw, labels=None))
    assert np.array_equal(off, base), "labels=False must not touch the render"

def test_labels_on_changes_the_render():
    nw = {"lakes": [], "rivers": []}
    spec = _spec(labels=True)
    off = np.asarray(render.rasterize(_spec(labels=False), dpi=96, region_dir=REGION_DIR, hydro=nw))
    on = np.asarray(render.rasterize(spec, dpi=96, region_dir=REGION_DIR, hydro=nw,
                                     labels=_labels_for(spec)))
    assert not np.array_equal(off, on), "labels=True drew nothing"

def test_only_in_crop_features_become_candidates():
    spec = _spec(labels=True)
    out_w, out_h = spec.pixel_size(96)
    cands = render._label_candidates(_labels_for(spec), {"lakes": [], "rivers": []},
                                     spec, out_w, out_h)
    names = {c[2] for c in cands}
    assert "Test Range" in names and "Test Peak" in names
    assert "Faraway Peak" not in names, "an off-crop feature must not be a candidate"

def test_candidates_are_ranked_high_first():
    spec = _spec(labels=True)
    out_w, out_h = spec.pixel_size(96)
    cands = render._label_candidates(_labels_for(spec), {"lakes": [], "rivers": []},
                                     spec, out_w, out_h)
    ranks = [c[0] for c in cands]
    assert ranks == sorted(ranks, reverse=True)

def test_collision_avoidance_drops_overlapping_labels():
    # two identical-anchor summits: only one can be placed (their boxes coincide).
    spec = _spec(labels=True)
    cx = (spec.crop[0] + spec.crop[2]) / 2; cy = (spec.crop[1] + spec.crop[3]) / 2
    labels = {"crs": _cfg()["crs"], "features": [
        {"name": "Alpha Peak", "kind": "summit", "rank": 85, "coords": [[cx, cy]]},
        {"name": "Beta Peak", "kind": "summit", "rank": 84, "coords": [[cx, cy]]},
    ]}
    nw = {"lakes": [], "rivers": []}
    a = np.asarray(render.rasterize(spec, dpi=96, region_dir=REGION_DIR, hydro=nw, labels=labels))
    one = {"crs": labels["crs"], "features": labels["features"][:1]}
    b = np.asarray(render.rasterize(spec, dpi=96, region_dir=REGION_DIR, hydro=nw, labels=one))
    # the second (colliding) label is dropped, so both renders are identical
    assert np.array_equal(a, b), "an overlapping lower-rank label should have been dropped"

def test_label_placement_is_a_faithful_scale_across_dpi():
    # invariant 1: physical sizes -> the 96-dpi proof downscaled from the 300-dpi final
    # is near-identical. Labels only (no tracks) so the text treatment is what's measured.
    spec = _spec(labels=True)
    nw = {"lakes": [], "rivers": []}
    labels = _labels_for(spec)
    proof = render.rasterize(spec, dpi=96, region_dir=REGION_DIR, hydro=nw, labels=labels)
    final = render.rasterize(spec, dpi=300, region_dir=REGION_DIR, hydro=nw, labels=labels)
    final_ds = final.resize(proof.size, Image.LANCZOS)
    mad = np.abs(np.asarray(proof, np.float32) - np.asarray(final_ds, np.float32)).mean()
    assert mad < 3.0, f"labels shift with DPI: MAD {mad:.2f}/255"

def test_curved_plan_follows_a_diagonal_spine():
    import math
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGBA", (400, 400)))
    from app import fonts
    font = fonts.font(22)
    poly = [(40, 360), (200, 200), (360, 40)]           # up-right diagonal
    plan = render._curved_plan(d, poly, "RANGE", font, 3, 2, 10)
    assert plan is not None
    glyphs, box = plan
    xs = [cx for _, cx, _, _ in glyphs]
    assert xs[-1] > xs[0], "text must advance along the path (+x here)"
    angs = [math.degrees(a) for _, _, _, a in glyphs]
    assert all(abs(a - (-45)) < 20 for a in angs), f"glyph tangents should track ~-45deg: {angs}"

def test_curved_plan_falls_back_when_path_too_short():
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGBA", (200, 200)))
    from app import fonts
    font = fonts.font(22)
    assert render._curved_plan(d, [(0, 0), (6, 0)], "LONGRANGENAME", font, 3, 2, 5) is None

def test_reading_direction_flips_leftward_spines():
    # a spine pointing left is reversed so glyphs stay upright and read left-to-right
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGBA", (400, 200)))
    from app import fonts
    font = fonts.font(22)
    glyphs, _ = render._curved_plan(d, [(360, 100), (40, 100)], "ABCD", font, 2, 2, 5)
    xs = [cx for _, cx, _, _ in glyphs]
    assert xs[-1] > xs[0], "leftward spine should have been flipped to read +x"

def test_reading_direction_reads_the_glyph_span_not_the_whole_spine():
    # The real DIAMOND MOUNTAINS failure. The text occupies only the middle of a long
    # spine; sampling the whole spine at 25%/75% lands on the backward-splayed arms and
    # flips a label whose own stretch already reads left-to-right. Decide on the glyphs.
    import math
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGBA", (600, 200)))
    from app import fonts
    font = fonts.font(22)
    # a zigzag: long leftward arm, rightward middle (where the text lands), long leftward arm
    poly = [(500, 0), (100, 0), (100, 40), (500, 40), (500, 80), (100, 80)]
    glyphs, _ = render._curved_plan(d, poly, "RANGE", font, 3, 2, 10)
    xs = [cx for _, cx, _, _ in glyphs]
    mean_cos = sum(math.cos(a) for _, _, _, a in glyphs) / len(glyphs)
    assert mean_cos > 0, f"glyphs render upside down: mean cos {mean_cos:+.3f}"
    assert xs[-1] > xs[0], "text must advance left-to-right along its own stretch"

def test_near_vertical_spine_reads_top_to_bottom():
    # BALD HILLS: a near-vertical spine leaves cos ~ 0, so the leftward test can't decide.
    # Convention for a rotated map label is top-to-bottom (head tilted right), never
    # bottom-to-top, whichever way the digitised spine happens to run.
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGBA", (200, 500)))
    from app import fonts
    font = fonts.font(22)
    glyphs, _ = render._curved_plan(d, [(100, 440), (100, 40)], "RANGE", font, 3, 2, 10)
    ys = [cy for _, _, cy, _ in glyphs]
    assert ys[-1] > ys[0], f"upward spine should read top-to-bottom: {ys}"

def test_hairpin_spine_falls_back_to_a_straight_label():
    # BALD HILLS: the spine doubles back inside the glyph span, so half the name runs
    # one way and half the other -- unreadable however it's flipped. No reading direction
    # rescues a hairpin; the caller's straight centered label is the only right answer.
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGBA", (600, 300)))
    from app import fonts
    font = fonts.font(22)
    poly = [(100, 100), (400, 100), (400, 140), (100, 140)]      # out and back
    assert render._curved_plan(d, poly, "RANGE", font, 3, 2, 10) is None

def test_diagonal_range_is_dpi_stable():
    # the gating risk: rotated-glyph curved labels must still downscale faithfully.
    cfg = _cfg(); bx = cfg["bounds"]
    cx = (bx[0] + bx[2]) / 2; cy = (bx[1] + bx[3]) / 2
    half = 18000.0
    crop = (cx - half, cy - half * 12 / 9, cx + half, cy + half * 12 / 9)
    spec = CompositionSpec(region_id="lassen_ca", crs=cfg["crs"], crop=crop,
                           print_w_in=9, print_h_in=12, native_resolution_m=10,
                           tracks=[], hotspots=[], seed=7, title_text="-", compass=False, labels=True)
    # a long diagonal range spanning the crop -> exercises glyph rotation
    diag = {"crs": cfg["crs"], "features": [{"name": "Diagonal Range", "kind": "range", "rank": 100,
            "coords": [[cx - 14000, cy - 20000], [cx, cy], [cx + 14000, cy + 20000]]}]}
    nw = {"lakes": [], "rivers": []}
    proof = render.rasterize(spec, dpi=96, region_dir=REGION_DIR, hydro=nw, labels=diag)
    final = render.rasterize(spec, dpi=300, region_dir=REGION_DIR, hydro=nw, labels=diag)
    final_ds = final.resize(proof.size, Image.LANCZOS)
    mad = np.abs(np.asarray(proof, np.float32) - np.asarray(final_ds, np.float32)).mean()
    assert mad < 3.0, f"curved labels shift with DPI: MAD {mad:.2f}/255"

def test_shipped_region_labels_files_are_wellformed():
    # every built region ships a labels.json in its CRS with ranked terrain features.
    for rid in os.listdir("regions"):
        p = os.path.join("regions", rid, "labels.json")
        if not os.path.exists(p):
            continue
        d = json.load(open(p))
        assert d["crs"] == json.load(open(f"regions/{rid}/region.json"))["crs"]
        feats = d["features"]
        assert feats and all({"name", "kind", "coords"} <= set(f) for f in feats)
        assert all(f["kind"] in render.GEO_KINDS for f in feats)


# ---- the halo is a solid, heavier outline with a soft edge (sample-kit finding #6) ----

GROUND = (30, 60, 200)      # a blue far from both the umber ink and the paper halo


def _halo_sheet(dpi):
    """One straight summit name and one curved range name on a flat blue sheet, so a
    pixel shows ground exactly when it has blue to spare (ink and paper are both
    warm: red over blue)."""
    spec = _spec(labels=True)            # title "-", compass off: a clear sheet
    w, h = spec.pixel_size(dpi)
    img = Image.new("RGBA", (w, h), GROUND + (255,))
    img = render._draw_labels(img, _labels_for(spec), {"lakes": [], "rivers": []},
                              spec, w, h, dpi)
    rgb = np.asarray(img.convert("RGB")).astype(int)
    ink = np.abs(rgb - np.array(render.GEO_LABEL_INK)).sum(axis=2) < 90
    blue = rgb[..., 2] - rgb[..., 0]     # 170 on bare ground, <= 0 on ink or paper
    return ink, blue


def test_label_halo_is_a_solid_outline_at_least_1_35_pt_wide():
    # The halo was eight copies of the name shifted 1.1 pt, which left gaps and
    # streaks between the copies and read poorly over busy relief ("Kingston Range"
    # on tecopa_ca). No ground may show within 1.35 pt of the ink.
    from scipy.ndimage import distance_transform_edt
    for dpi in (150, 300):
        ink, blue = _halo_sheet(dpi)
        assert ink.sum() > 200
        dist = distance_transform_edt(~ink)
        ring = (dist >= 1.0) & (dist <= render._pt_to_px(1.35, dpi))
        covered = blue < 25
        assert covered[ring].mean() > 0.99, (dpi, float(covered[ring].mean()))


def test_label_halo_feathers_into_the_ground():
    # softer: past the solid halo the paper fades into the ground rather than
    # stopping at a hard cut-out edge
    from scipy.ndimage import distance_transform_edt
    dpi = 300
    ink, blue = _halo_sheet(dpi)
    dist = distance_transform_edt(~ink)
    solid = render._pt_to_px(render.GEO_HALO_PT, dpi)
    band = (dist > solid + 1.5) & (dist <= solid + render._pt_to_px(1.0, dpi))
    b = blue[band]
    assert 20 < b.mean() < 150, float(b.mean())
    # a feather, not a hard edge with a little antialiasing: most of the band is a
    # partial blend of paper over ground
    assert ((b > 20) & (b < 150)).mean() > 0.6


# ---- a place name and a marker: the marker's plate is the name's obstacle --------------
def _marked(label_place="smart"):
    spec = _spec(labels=True, label_place=label_place)
    cx = (spec.crop[0] + spec.crop[2]) / 2; cy = (spec.crop[1] + spec.crop[3]) / 2
    spec.hotspots = [{"x": cx, "y": cy, "label": "Test Peak", "icon": "summit"}]
    return spec, cx, cy

def _render_with(spec, features):
    labels = {"crs": _cfg()["crs"], "features": features}
    return np.asarray(render.rasterize(spec, dpi=96, region_dir=REGION_DIR,
                                       hydro={"lakes": [], "rivers": []}, labels=labels))

def _summit(name, x, y):
    return {"name": name, "kind": "summit", "rank": 85, "coords": [[x, y]]}

def test_a_marker_drops_the_place_name_it_repeats():
    spec, cx, cy = _marked()
    bare = _render_with(spec, [])
    # beside the pin it is the same place: printed twice, half of it under the pin
    assert np.array_equal(_render_with(spec, [_summit("Test Peak", cx + 200, cy)]), bare)
    assert np.array_equal(_render_with(spec, [_summit("test peak", cx + 200, cy)]), bare)

def test_a_marker_keeps_a_far_namesake():
    # two Bald Mountains on one plate are two mountains
    spec, cx, cy = _marked()
    far = _render_with(spec, [_summit("Test Peak", cx + 8000, cy - 8000)])
    assert not np.array_equal(far, _render_with(spec, []))

def test_a_place_name_moves_off_a_marker_and_its_plate():
    # a name under the whole plate with no slot clear is dropped, as any collision is
    spec, cx, cy = _marked()
    bare = _render_with(spec, [])
    # anchored just off the plate, so a centred name would touch it and a pushed one clears
    beside = _render_with(spec, [_summit("Other Peak", cx + 1500, cy + 700)])
    assert not np.array_equal(beside, bare), "the name should still print, elsewhere"
    out_w, out_h = spec.pixel_size(96)
    d = ImageDraw.Draw(Image.new("RGBA", (out_w, out_h)))
    rects = render._marker_rects(spec, d, out_w, out_h, 96)
    assert len(rects) == 2, "the pin and its plate"
    for x0, y0, x1, y1 in rects:
        x0, y0, x1, y1 = (int(v) for v in (x0, y0, x1, y1))
        assert np.array_equal(beside[y0:y1, x0:x1], bare[y0:y1, x0:x1])

def test_an_anchored_name_under_a_marker_is_dropped():
    spec, cx, cy = _marked("anchor")
    bare = _render_with(spec, [])
    assert np.array_equal(_render_with(spec, [_summit("Other Peak", cx + 1500, cy)]), bare)

def test_a_sheet_with_no_markers_places_its_names_as_before():
    # the keep-out only grows by what a marker adds
    spec = _spec(labels=True, label_place="smart")
    out_w, out_h = spec.pixel_size(96)
    d = ImageDraw.Draw(Image.new("RGBA", (out_w, out_h)))
    assert render._marker_rects(spec, d, out_w, out_h, 96) == []
