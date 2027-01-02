# app/placenames.py
"""Named geography: ranges, summits, passes, lakes and rivers, set on the terrain.

The strongest names are placed first, and each is kept only where it is clear of everything
already on the sheet. A range or a valley is set along its own spine, and every other name is
set straight. Sizes are physical, so a proof and its final place the same names."""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from app import fonts, furniture, markers, photopaint, route
from app import panels as panel_geo
from app.canvas import Box, Canvas, Point, Rect
from app.fonts import Role, Tracked
from app.spec import CompositionSpec

type Floats = NDArray[np.floating[Any]]
type Region = Mapping[str, Any]

INK = (46, 38, 30)              # warm dark umber
PAPER = (244, 238, 225)
HALO_PT = 1.4                   # the solid paper around a name
HALO_SOFT_PT = 1.2              # and the feather past it
HALO_SOFT_GAIN = 1.6
HALO_ALPHA = 235
TRACKING_EM = 0.18
NAMES_PER_100IN2 = 6.0
EDGE_IN = 0.32                  # clear air at the sheet's edge and at a seam
SAME_PLACE_IN = 1.0             # a name this near a marker of the same name is that marker's
SMOOTH_M = 1200.0               # how far a spine is smoothed, on the ground
MIN_SPINE_IN = 1.1
MAX_BEND = math.radians(60)     # a spine that turns more than this doubles back on the name
VERTICAL_COS = 0.09             # steeper than this, left and right do not say which way is up
GAP_PT = 2.0
LEADER_PT = 0.5
ON_ROUTE = 0.15                 # coverage that counts as the drawn route
ROUTE_TOLERANCE = 0.06          # how much of a name's box may lie on it


class Kind(NamedTuple):
    pt: float
    area: bool                  # an area is set in tracked capitals
    rank: int
    role: Role
    arcs: bool = False


KINDS = {
    "range": Kind(12.5, True, 100, "area", arcs=True),
    "summit": Kind(7.6, False, 85, "point"),
    "lake": Kind(7.0, False, 66, "water"),
    "gap": Kind(7.0, False, 60, "point"),
    "flat": Kind(10.0, True, 52, "area"),
    "basin": Kind(9.0, True, 50, "area"),
    "valley": Kind(6.8, False, 44, "area", arcs=True),
    "river": Kind(6.8, False, 40, "water"),
}
# Water ranks low, so a busy sheet would spend its whole budget before it reached a creek.
# These are considered first, but never for more than a third of the budget.
RESERVED = ("lake", "river", "lake", "river")
RESERVED_SHARE = 1.0 / 3.0
# Where a straight name may sit, in steps from its feature: on it, beside it, then pushed out
# with a leader (Imhof's order).
SLOTS = ((0.0, 0.0), (1.0, -1.0), (-1.0, -1.0), (1.0, 1.0), (-1.0, 1.0),
         (2.2, -2.0), (-2.2, -2.0), (2.2, 2.0), (-2.2, 2.0), (0.0, -2.6), (0.0, 2.6))


@dataclass(frozen=True, slots=True)
class Name:
    """A name with its feature on the canvas. `spine` is empty unless the name follows it."""
    kind: str
    text: str
    at: Point
    spine: Sequence[Point] = ()


def candidates(labels: Region | None, hydro: Region | None, canvas: Canvas) -> list[Name]:
    """Every name with a feature in the frame, strongest first. A river is named once, in the
    middle of its longest stretch."""
    water = hydro or {}

    def read(feature: Region) -> tuple[str, list[Point]]:
        points = [canvas.at(x, y) for x, y, *_ in feature.get("coords") or ()]
        return (feature.get("name") or "").strip(), [p for p in points if canvas.holds(p)]

    found = [(land.get("kind"), *read(land)) for land in (labels or {}).get("features", ())]
    found += [("lake", *read(lake)) for lake in water.get("lakes", ())]
    names: list[Name] = []
    for kind, text, seen in found:
        if kind in KINDS and text and seen:
            centre = (sum(x for x, _ in seen) / len(seen), sum(y for _, y in seen) / len(seen))
            follows = KINDS[kind].arcs and len(seen) > 1
            names.append(Name(kind, text, centre, seen if follows else ()))
    longest: dict[str, list[Point]] = {}
    for text, seen in map(read, water.get("rivers", ())):
        if text and len(seen) > len(longest.get(text, ())):
            longest[text] = seen
    names += [Name("river", text, seen[len(seen) // 2]) for text, seen in longest.items()]
    return sorted(names, key=lambda name: -KINDS[name.kind].rank)


def in_turn(names: Iterable[Name], budget: int) -> list[Name]:
    """The names in the order they are tried: the reserved water, then the rest by rank."""
    room = Counter(RESERVED[:int(budget * RESERVED_SHARE)])
    first: list[Name] = []
    rest: list[Name] = []
    for name in names:
        (first if room[name.kind] > 0 else rest).append(name)
        room[name.kind] -= 1
    return first + rest


# ---- a name in place ----

@dataclass(frozen=True, slots=True)
class Leader:
    """A hairline from a feature to its pushed-out name, with a dot on the feature."""
    start: tuple[int, int]
    end: Point
    ink: int
    paper: int                  # the haloed width, and the dot's radius

    @classmethod
    def to(cls, feature: Point, box: Rect, canvas: Canvas) -> Leader:
        x, y = round(feature[0]), round(feature[1])
        ink = canvas.stroke(LEADER_PT)
        return cls((x, y), (min(max(x, box[0]), box[2]), min(max(y, box[1]), box[3])), ink,
                   ink + 2 * canvas.stroke(HALO_PT))

    @property
    def box(self) -> Rect:
        (x0, y0), (x1, y1), r = self.start, self.end, self.paper
        return min(x0, x1) - r, min(y0, y1) - r, max(x0, x1) + r + 1, max(y0, y1) + r + 1

    def draw(self, d: ImageDraw.ImageDraw) -> None:
        (x, y), r = self.start, self.paper
        d.line([self.start, self.end], fill=(*PAPER, 235), width=self.paper)
        d.line([self.start, self.end], fill=(*INK, 255), width=self.ink)
        d.ellipse([x - r, y - r, x + r, y + r], fill=(*INK, 255), outline=(*PAPER, 235),
                  width=self.ink)


@dataclass(frozen=True, slots=True)
class Straight:
    text: str
    face: Tracked
    at: Point
    box: Rect
    leader: Leader | None

    def draw_halo(self, mask: Image.Image) -> None:
        self.face.draw(ImageDraw.Draw(mask), self.at, self.text, 255)

    def draw_ink(self, img: Image.Image) -> None:
        replace(self.face, stroke=0).draw(ImageDraw.Draw(img, "RGBA"), self.at, self.text,
                                          (*INK, 255))


class Glyph(NamedTuple):
    char: str
    x: float
    y: float
    angle: float                # radians, y down


@dataclass(frozen=True, slots=True)
class Arc:
    """A name along its feature's spine, each glyph turned to the spine and centred on it."""
    face: Tracked
    glyphs: tuple[Glyph, ...]
    box: Rect
    leader: None = None

    def _tiles(self, mode: str, fill: fonts.Fill,
               stroke: int) -> Iterable[tuple[Image.Image, tuple[int, int]]]:
        """Each glyph turned on a tile of its own, and the tile's top-left corner."""
        font, pad = self.face.face, self.face.stroke + 2
        for glyph in self.glyphs:
            left, top, right, bottom = map(int, font.getbbox(glyph.char))
            if right <= left or bottom <= top:
                continue
            flat = Image.new(mode, (right - left + 2 * pad, bottom - top + 2 * pad), 0)
            ImageDraw.Draw(flat).text((pad - left, pad - top), glyph.char, font=font, fill=fill,
                                      stroke_width=stroke, stroke_fill=fill)
            tile = flat.rotate(-math.degrees(glyph.angle), expand=True,
                               resample=Image.Resampling.BILINEAR)
            yield tile, (round(glyph.x - tile.width / 2), round(glyph.y - tile.height / 2))

    def draw_halo(self, mask: Image.Image) -> None:
        for tile, (x, y) in self._tiles("L", 255, self.face.stroke):
            box = (x, y, x + tile.width, y + tile.height)
            mask.paste(ImageChops.lighter(mask.crop(box), tile), box)

    def draw_ink(self, img: Image.Image) -> None:
        for tile, at in self._tiles("RGBA", (*INK, 255), 0):
            img.alpha_composite(tile, at)


def _lay_halo(img: Image.Image, mask: Image.Image, canvas: Canvas) -> None:
    """Paper where the mask is, solid and then feathered. Only the names' own area is worked."""
    used = mask.getbbox()
    if used is None:
        return
    soft = canvas.pt(HALO_SOFT_PT)
    grow = math.ceil(3 * soft) + 1
    box = (max(0, used[0] - grow), max(0, used[1] - grow),
           min(img.width, used[2] + grow), min(img.height, used[3] + grow))
    solid = mask.crop(box)
    feather = solid.filter(ImageFilter.GaussianBlur(soft)).point(
        [min(255, round(v * HALO_SOFT_GAIN)) for v in range(256)])
    paper = Image.new("RGBA", solid.size, (*PAPER, 0))
    paper.putalpha(ImageChops.lighter(solid, feather).point(
        [round(v * HALO_ALPHA / 255) for v in range(256)]))
    img.alpha_composite(paper, box[:2])


# ---- along a spine ----

def smoothed(spine: Sequence[Point], window: float) -> Floats:
    """The spine in even steps, averaged over `window` pixels, so that a name does not
    jitter on a jagged ridge."""
    step = max(1.0, window / 6.0)
    points = np.asarray(spine, float)
    dense: Floats = np.array([a + (b - a) * (k / n)
                              for a, b in zip(points, points[1:], strict=False)
                              for n in [max(1, int(math.dist(a, b) / step))]
                              for k in range(n)] + [points[-1]])
    w = round(window / step)
    if w <= 1 or len(dense) <= 2:
        return dense
    return np.array([dense[max(0, i - w):i + w + 1].mean(axis=0) for i in range(len(dense))])


def _along(spine: Floats, lengths: Floats, at: Floats) -> tuple[Floats, Floats, Floats]:
    """(x, y, angle) at each distance along the spine."""
    segment = np.clip(np.searchsorted(lengths, at) - 1, 0, len(spine) - 2)
    run = np.diff(spine, axis=0)[segment]
    return (np.interp(at, lengths, spine[:, 0]), np.interp(at, lengths, spine[:, 1]),
            np.arctan2(run[:, 1], run[:, 0]))


def arc(text: str, face: Tracked, spine: Floats, shortest: float) -> Arc | None:
    """`text` centred along `spine`. None when the spine is too short for it, or doubles back
    under it: then the name is set straight."""
    lengths = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(spine, axis=0).T))])
    widths = np.array([face.face.getlength(char) for char in text])
    ends = np.cumsum(widths + face.tracking)
    total = ends[-1] - face.tracking
    if lengths[-1] < max(shortest, total):
        return None
    centres = (lengths[-1] - total) / 2 + ends - face.tracking - widths / 2
    x, y, angle = _along(spine, lengths, centres)
    # the way it reads is the way its own glyphs run: the ends of a long spine can turn back
    cos, sin = float(np.cos(angle).mean()), float(np.sin(angle).mean())
    bend = (angle - math.atan2(sin, cos) + math.pi) % (2 * math.pi) - math.pi
    if np.abs(bend).max() > MAX_BEND:
        return None
    if (sin if abs(cos) < VERTICAL_COS else cos) < 0:       # upright, or top to bottom
        x, y, angle = _along(spine[::-1], lengths[-1] - lengths[::-1], centres)
    r = sum(face.face.getmetrics()) / 2 + widths / 2 + face.stroke
    box = (round((x - r).min()), round((y - r).min()), round((x + r).max()), round((y + r).max()))
    glyphs = map(Glyph, text, x.tolist(), y.tolist(), angle.tolist(), strict=True)
    return Arc(face, tuple(glyphs), box)


# ---- where a name may go ----

def sheet_keepout(spec: CompositionSpec, canvas: Canvas, trim: Box) -> list[Rect]:
    """What a name, or a photo in open ground, must stay off: the furniture, the clear
    bands, a set's seams and the gallery band."""
    first = Box(*panel_geo.furniture_trim_px(spec, canvas.dpi, trim))
    corner = furniture.stack(spec, canvas, first)
    out: list[Rect] = list(corner.boxes)
    w, h = canvas.width, canvas.height
    if spec.top_clear_frac > 0:
        out.append((0, 0, w, round(spec.top_clear_frac * h)))
    if spec.bottom_clear_frac > 0:
        out.append((0, h - round(spec.bottom_clear_frac * h), w, h))
    if spec.profile:
        out.append(furniture.profile_rect(spec, canvas, first, corner))
    if panel_geo.is_set(spec):
        out += seams(spec, canvas)
        frames = [Box(*r) for r in panel_geo.panel_rects_px(spec, canvas.dpi)]
        out += [mark.box for mark in furniture.panel_marks(spec, canvas, frames)]
    if photopaint.banded(spec):
        out.append(photopaint.band_strip(spec, canvas, trim))
    return out


def seams(spec: CompositionSpec, canvas: Canvas) -> list[Rect]:
    """Each seam of a set with its clear air. A single sheet has none."""
    return [Box(*band) for band in
            panel_geo.seam_bands_px(spec, canvas.dpi, round(EDGE_IN * canvas.dpi))]


def _touch(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


@dataclass(frozen=True, slots=True)
class Ground:
    """What is free. A feature on `closed` ground is not named, and no leader crosses it. The
    default placement has one slot, no route and no closed ground."""
    canvas: Canvas
    taken: list[Rect]
    slots: Sequence[Point] = SLOTS[:1]
    closed: Sequence[Rect] = ()
    route: NDArray[np.bool_] | None = None

    def free(self, box: Rect) -> bool:
        edge = round(EDGE_IN * self.canvas.dpi)
        return (box[0] >= edge and box[1] >= edge and box[2] <= self.canvas.width - edge
                and box[3] <= self.canvas.height - edge
                and not any(_touch(box, other) for other in self.taken))

    def on_route(self, box: Box) -> float:
        """The share of a free box that the drawn route covers."""
        if self.route is None:
            return 0.0
        return float(self.route[box.y0:box.y1, box.x0:box.x1].mean())


def _ground(spec: CompositionSpec, canvas: Canvas, trim: Box) -> Ground:
    frames = photopaint.open_frames(spec, canvas, trim)
    taken = [*sheet_keepout(spec, canvas, trim), *frames, *markers.rects(spec, canvas)]
    if spec.label_place != "smart":
        return Ground(canvas, taken)
    drawn = route.coverage(canvas, spec.tracks, route.journeys(spec),
                           route.ribbon_px(spec, canvas)) > ON_ROUTE if spec.tracks else None
    return Ground(canvas, taken, SLOTS, [*seams(spec, canvas), *frames], drawn)


def straight(text: str, face: Tracked, feature: Point, ground: Ground) -> Straight | None:
    """The first free slot, off the route. Failing that, the first free slot on it, with a
    wider halo: a name across the line is better than no name."""
    ax, ay = feature
    if any(x0 <= ax < x1 and y0 <= ay < y1 for x0, y0, x1, y1 in ground.closed):
        return None
    _, top, _, bottom = map(int, face.face.getbbox(text))
    w, h = face.width(text), bottom - top
    gap = max(2.0, ground.canvas.pt(GAP_PT))
    for halo, tolerance in ((face.stroke, ROUTE_TOLERANCE), (face.stroke * 2, 1.0)):
        for across, down in ground.slots:
            x = round(ax - w / 2 + across * (w / 2 + gap))
            y = round(ay - h / 2 + down * (h / 2 + gap))
            box = Box(x - halo, y - halo, x + w + halo, y + h + halo)
            if not ground.free(box) or ground.on_route(box) > tolerance:
                continue
            leader = (Leader.to(feature, (x, y, x + w, y + h), ground.canvas)
                      if abs(down) > 1 else None)
            if leader and any(_touch(leader.box, other) for other in ground.closed):
                continue
            return Straight(text, replace(face, stroke=halo), (x, y - top), box, leader)
    return None


def _place(name: Name, ground: Ground) -> Arc | Straight | None:
    kind, canvas = KINDS[name.kind], ground.canvas
    px = canvas.pt(kind.pt) * fonts.size_scale(kind.role, caps=kind.area)
    face = Tracked(fonts.font(max(9, round(px)), kind.role), px * TRACKING_EM if kind.area else 0,
                   canvas.stroke(HALO_PT))
    upper = kind.area and fonts.role_case(kind.role) == "upper"
    text = name.text.upper() if upper else name.text
    if name.spine:
        window = SMOOTH_M / ((canvas.crop[2] - canvas.crop[0]) / canvas.width)
        along = arc(text, face, smoothed(name.spine, window), round(MIN_SPINE_IN * canvas.dpi))
        if along:
            return along if ground.free(along.box) else None
    return straight(text, face, name.at, ground)


def _unmarked(names: Iterable[Name], spec: CompositionSpec, canvas: Canvas) -> list[Name]:
    """The names no marker already prints. A namesake farther off is another place."""
    near = round(SAME_PLACE_IN * canvas.dpi)
    marked = [(marker.label.casefold(), *marker.spot) for marker in markers.on(spec, canvas)]
    return [name for name in names
            if not any(label == name.text.casefold()
                       and (name.at[0] - x) ** 2 + (name.at[1] - y) ** 2 <= near ** 2
                       for label, x, y in marked)]


def draw(img: Image.Image, names: Iterable[Name], spec: CompositionSpec, canvas: Canvas,
         trim: Box) -> Image.Image:
    """Paint the names that fit onto an RGBA sheet: leaders, then every halo, then every name,
    so no name's paper covers another's ink."""
    budget = max(6, round(spec.print_w_in * spec.print_h_in / 100.0 * NAMES_PER_100IN2))
    ground = _ground(spec, canvas, trim)
    placed: list[Arc | Straight] = []
    for name in in_turn(_unmarked(names, spec, canvas), budget):
        if len(placed) < budget and (found := _place(name, ground)):
            ground.taken.append(found.box)
            placed.append(found)
    d, mask = ImageDraw.Draw(img, "RGBA"), Image.new("L", img.size, 0)
    for found in placed:
        if found.leader:
            found.leader.draw(d)
        found.draw_halo(mask)
    _lay_halo(img, mask, canvas)
    for found in placed:
        found.draw_ink(img)
    return img
