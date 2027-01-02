# app/furniture.py
"""Finished-sheet furniture: keyline, title cartouche, compass rose, elevation strip
and panel marks.

Every piece is laid out once into a frozen value (`Stack`, `Box`, `PanelMark`) from the
spec, the canvas and the trim box, and then painted from that layout. Keep-out rects and
painters read the same boxes so they cannot drift. Physical furniture sizes scale as one
engraving with the sheet via `canvas.scaled(scale(spec))`; only the scale bar's ground
length uses the true canvas dpi."""
from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw

from app import fonts
from app import panels as panel_geo
from app.canvas import Box, Canvas, Point
from app.fonts import Font, Tracked
from app.route import TERMINUS_INK, TERMINUS_RING, TRACK_CASING, TRACK_INK
from app.spec import CompositionSpec, year_span

type Floats = NDArray[np.floating[Any]]

KEYLINE_INSET_IN = 0.25         # thin frame inset from the trim edge
KEYLINE_PT = 0.6
TITLE_INSET_IN = 0.35           # corner stack inset from the trim corner
PROFILE_INSET_IN = 0.35         # aligns the profile strip's left edge with the cartouche
PROFILE_GAP_IN = 0.16           # clear air between the corner stack and the strip
FURNITURE_BASE_IN2 = 17.0 * 22.0
FURNITURE_SCALE_MIN = 0.80      # 11 x 17 floor: keeps the credit line at 6 pt
FURNITURE_SCALE_MAX = 2.0
TITLE_TRACKING_EM = 0.14
STATS_TRACKING_EM = 0.08
SCALE_BAR_TARGET_IN = 1.9
SCALE_BAR_H_IN = 0.05
NICE_MILES = (0.5, 1, 2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 40, 50, 75, 100, 150, 200)
COMPASS_DIAMETER_IN = 0.85

PLATE = (243, 237, 223)
INK = (38, 33, 26)
PROFILE_INK = (46, 38, 30)

_COMPASS_POINTS = (
    (45, 0.40, 0.09, 200, 235), (135, 0.40, 0.09, 200, 235),
    (225, 0.40, 0.09, 200, 235), (315, 0.40, 0.09, 200, 235),
    (90, 0.62, 0.16, 235, 245), (180, 0.62, 0.16, 235, 245),
    (270, 0.62, 0.16, 235, 245), (0, 0.95, 0.16, 235, 245),
)


def scale(spec: CompositionSpec) -> float:
    """Linear furniture scale relative to a 17 x 22 in sheet, times the slider."""
    w, h = panel_geo.panel_size_in(spec)
    s = float((w * h / FURNITURE_BASE_IN2) ** 0.5)
    return min(max(s, FURNITURE_SCALE_MIN), FURNITURE_SCALE_MAX) * spec.furniture_scale


def on_top(spec: CompositionSpec) -> bool:
    """A bottom gallery band moves the corner stack and profile strip to the upper left."""
    return (spec.photo_layout == "band" and spec.photo_band_side == "bottom"
            and any(isinstance(hs, dict) and hs.get("photo") for hs in spec.hotspots))


def _unique_distance_m(spec: CompositionSpec) -> float:
    """Total track metres, deduplicating identical (day, geometry) re-uploads."""
    days = itertools.chain(spec.track_days or (), itertools.repeat(None))
    seen: set[tuple[Any, bytes]] = set()
    dist_m = 0.0
    for track, day in zip(spec.tracks, days, strict=False):
        arr = np.asarray(track)
        key = (day, arr.tobytes())
        if len(arr) >= 2 and key not in seen:
            seen.add(key)
            dist_m += float(np.hypot(np.diff(arr[:, 0]), np.diff(arr[:, 1])).sum())
    return dist_m


def stats_line(spec: CompositionSpec) -> str:
    """Deterministic cartographic caption from the spec alone: edition, scale, days, miles."""
    parts: list[str] = []
    if spec.edition >= 2:
        parts.append(f"EDITION {spec.edition}")
        span = year_span(spec.track_days)
        if span:
            parts.append(span)
    ratio = (spec.crop[2] - spec.crop[0]) / (spec.print_w_in * 0.0254)
    if ratio > 0:
        mag = 10 ** max(0, int(math.floor(math.log10(ratio))) - 1)
        parts.append(f"~1:{round(ratio / mag) * mag:,.0f}")
    days = {day for day in spec.track_days or () if day}
    if days:
        parts.append(f"{len(days)} DAY" + ("S" if len(days) != 1 else ""))
    dist_m = _unique_distance_m(spec)
    if dist_m > 0:
        parts.append(f"{dist_m / 1609.344:.0f} MI")
    return " · ".join(parts)


def scale_bar_miles(spec: CompositionSpec, dpi: float, factor: float = 1.0) -> tuple[float, float]:
    """(miles, px) for the graphic scale bar. `factor` scales the target length only;
    the returned pixels are always the true ground length at `dpi`."""
    gpp = (spec.crop[2] - spec.crop[0]) / (spec.print_w_in * dpi)
    target_px = SCALE_BAR_TARGET_IN * factor * dpi
    best = min(NICE_MILES, key=lambda mi: abs(mi * 1609.344 / gpp - target_px))
    return best, best * 1609.344 / gpp


@dataclass(frozen=True, slots=True)
class Line:
    text: str
    tracked: Tracked
    width: int
    height: int
    top: int


@dataclass(frozen=True, slots=True)
class Cartouche:
    box: Box
    keepout: Box
    title: Line
    sublines: tuple[tuple[Line, int], ...]
    rule_w: float
    bar_font: Font
    miles: float
    bar_px: int
    bar_h: int
    gap: int
    pad: int


@dataclass(frozen=True, slots=True)
class Compass:
    cx: float
    cy: float
    radius: float
    keepout: Box
    n_font: Font
    n_xy: tuple[float, float]
    n_plate: tuple[float, float, float, float]
    n_pad: int


@dataclass(frozen=True, slots=True)
class Stack:
    cartouche: Cartouche | None
    compass: Compass | None
    boxes: tuple[Box, ...]
    top: int
    bottom: int
    on_top: bool
    fcanvas: Canvas


def _measure_line(text: str, face: Font, tracking: int) -> Line:
    _, top, _, bottom = map(int, face.getbbox(text))
    tracked = Tracked(face, tracking)
    return Line(text, tracked, tracked.width(text), bottom - top, top)


def _layout_cartouche(spec: CompositionSpec, canvas: Canvas, fcanvas: Canvas,
                      trim: Box, *, upper: bool) -> Cartouche | None:
    title = spec.title_text.strip().upper()
    if not title:
        return None
    t_size = max(12, round(fcanvas.pt(spec.title_pt) * fonts.size_scale("title", caps=True)))
    s_size = max(8, round(fcanvas.pt(spec.label_pt * 0.85)))
    c_size = max(7, round(fcanvas.pt(spec.label_pt * 0.62)))
    bar_font = fonts.font(max(7, round(fcanvas.pt(spec.label_pt * 0.7))))
    t_line = _measure_line(title, fonts.font(t_size, "title"), round(t_size * TITLE_TRACKING_EM))
    stats, credit = stats_line(spec), spec.credit_text.strip().upper()
    sublines: list[tuple[Line, int]] = []
    if stats:
        sub = _measure_line(stats, fonts.font(s_size), round(s_size * STATS_TRACKING_EM))
        sublines.append((sub, 205))
    if credit:
        sub = _measure_line(credit, fonts.font(c_size), round(c_size * STATS_TRACKING_EM))
        sublines.append((sub, 170))
    miles, bar_px_f = scale_bar_miles(spec, canvas.dpi, scale(spec))
    bar_px, bar_h = round(bar_px_f), max(3, round(SCALE_BAR_H_IN * fcanvas.dpi))
    _, lt, _, lb = map(int, bar_font.getbbox(f"{miles:g} MI"))
    first_h = sublines[0][0].height if stats else t_line.height
    gap, pad = max(3, round(0.35 * first_h)), max(6, round(0.16 * fcanvas.dpi))
    bw = max(t_line.width, bar_px, *(ln.width for ln, _ in sublines)) + 2 * pad
    sub_h = sum(ln.height + gap for ln, _ in sublines)
    bh = pad + t_line.height + gap * 2 + sub_h + bar_h + 2 + (lb - lt) + pad
    inset = round(TITLE_INSET_IN * fcanvas.dpi)
    x = trim.x0 + inset
    if upper:
        y = trim.y0 + inset
        keepout = Box(trim.x0, trim.y0, x + bw + 1, y + bh + 1)
    else:
        y = trim.y1 - inset - bh
        keepout = Box(trim.x0, y, x + bw + 1, trim.y1)
    rule_w = max(t_line.width, sublines[0][0].width if stats else 0) * 0.8
    return Cartouche(Box(x, y, x + bw, y + bh), keepout, t_line, tuple(sublines), rule_w,
                     bar_font, miles, bar_px, bar_h, gap, pad)


def _layout_compass(spec: CompositionSpec, fcanvas: Canvas, trim: Box,
                    cartouche: Cartouche | None, *, upper: bool) -> Compass | None:
    if not spec.compass:
        return None
    r = COMPASS_DIAMETER_IN * fcanvas.dpi / 2.0
    inset = round(TITLE_INSET_IN * fcanvas.dpi)
    n_font = fonts.font(max(10, round(fcanvas.pt(11.5))))
    nl, nt, nr, nb = map(int, n_font.getbbox("N"))
    nw, nh = nr - nl, nb - nt
    n_pad = max(2, round(nh * 0.22))
    offset = (cartouche.box.height + round(0.16 * fcanvas.dpi)) if cartouche else 0
    cx, ring = trim.x0 + inset + r, fcanvas.stroke(0.35)
    right = math.ceil(cx + r * 1.16) + ring + 1
    if upper:
        cy = trim.y0 + inset + offset + n_pad + nh + round(0.05 * fcanvas.dpi) + r
        keepout = Box(trim.x0, trim.y0, right, math.ceil(cy + r * 1.16) + ring + 1)
    else:
        cy = trim.y1 - inset - offset - r
        top = round(cy - r - nh - round(0.05 * fcanvas.dpi)) - n_pad
        keepout = Box(trim.x0, top, right, trim.y1)
    nx, ny = cx - nw / 2, cy - r - nh - round(0.05 * fcanvas.dpi)
    n_plate = (nx - n_pad, ny - n_pad, nx + nw + n_pad, ny + nh + n_pad)
    return Compass(cx, cy, r, keepout, n_font, (nx - nl, ny - nt), n_plate, n_pad)


def stack(spec: CompositionSpec, canvas: Canvas, trim: Box) -> Stack:
    """Measure the corner stack (cartouche and compass) once for painters and keep-out."""
    upper = on_top(spec)
    fcanvas = canvas.scaled(scale(spec))
    cartouche = _layout_cartouche(spec, canvas, fcanvas, trim, upper=upper)
    compass = _layout_compass(spec, fcanvas, trim, cartouche, upper=upper)
    boxes = tuple(piece.keepout for piece in (cartouche, compass) if piece)
    return Stack(cartouche, compass, boxes,
                 top=min((b.y0 for b in boxes), default=trim.y1),
                 bottom=max((b.y1 for b in boxes), default=trim.y0),
                 on_top=upper, fcanvas=fcanvas)


def draw_keyline(img: Image.Image, canvas: Canvas, trim: Box) -> Image.Image:
    """Paint the thin dark frame just inside `trim`."""
    d = ImageDraw.Draw(img, "RGBA")
    inset = round(KEYLINE_INSET_IN * canvas.dpi)
    d.rectangle([trim.x0 + inset, trim.y0 + inset, trim.x1 - 1 - inset, trim.y1 - 1 - inset],
                outline=(*TERMINUS_INK, 200), width=canvas.stroke(KEYLINE_PT))
    return img


def _draw_scale_bar(d: ImageDraw.ImageDraw, c: Cartouche, fcanvas: Canvas,
                    cx: float, cy: int) -> None:
    bx, seg = cx - c.bar_px / 2, c.bar_px / 4
    for i, fill in enumerate(((*TERMINUS_INK, 230), (*PLATE, 255)) * 2):
        d.rectangle([bx + i * seg, cy, bx + (i + 1) * seg, cy + c.bar_h], fill=fill)
    d.rectangle([bx, cy, bx + c.bar_px, cy + c.bar_h],
                outline=(*TERMINUS_INK, 220), width=fcanvas.stroke(0.35))
    ly = cy + c.bar_h + 2
    d.text((bx, ly), "0", fill=(*INK, 190), font=c.bar_font)
    lbl = f"{c.miles:g} MI"
    d.text((bx + c.bar_px - c.bar_font.getlength(lbl), ly), lbl, fill=(*INK, 190), font=c.bar_font)


def draw_title_block(img: Image.Image, corner: Stack) -> Image.Image:
    """Paint the cartouche plate, tracked lines, hairline rule and graphic scale bar."""
    c = corner.cartouche
    if c is None:
        return img
    d = ImageDraw.Draw(img, "RGBA")
    x, y, x1, y1 = c.box
    cx, kl = x + c.box.width / 2, corner.fcanvas.stroke(0.5)
    d.rectangle([x, y, x1, y1], fill=(*PLATE, 235))
    d.rectangle([x + kl + 1, y + kl + 1, x1 - kl - 1, y1 - kl - 1],
                outline=(*TERMINUS_INK, 170), width=kl)
    cy = y + c.pad
    c.title.tracked.draw(d, (cx - c.title.width / 2, cy - c.title.top), c.title.text, (*INK, 255))
    cy += c.title.height
    ry = cy + c.gap
    d.line([(cx - c.rule_w / 2, ry), (cx + c.rule_w / 2, ry)],
           fill=(*TERMINUS_INK, 110), width=corner.fcanvas.stroke(0.4))
    cy += c.gap * 2
    for line, alpha in c.sublines:
        line.tracked.draw(d, (cx - line.width / 2, cy - line.top), line.text, (*INK, alpha))
        cy += line.height + c.gap
    _draw_scale_bar(d, c, corner.fcanvas, cx, cy)
    return img


def draw_compass(img: Image.Image, corner: Stack) -> Image.Image:
    """Paint the eight-point split-shaded compass rose and its N badge."""
    rose = corner.compass
    if rose is None:
        return img
    d = ImageDraw.Draw(img, "RGBA")
    cx, cy, r = rose.cx, rose.cy, rose.radius
    d.ellipse([cx - r * 1.16, cy - r * 1.16, cx + r * 1.16, cy + r * 1.16],
              fill=(*PLATE, 160), outline=(*TERMINUS_INK, 110), width=corner.fcanvas.stroke(0.35))
    d.ellipse([cx - r, cy - r, cx + r, cy + r],
              outline=(*TERMINUS_INK, 210), width=corner.fcanvas.stroke(0.6))
    r2 = r * 0.78
    d.ellipse([cx - r2, cy - r2, cx + r2, cy + r2],
              outline=(*TERMINUS_INK, 130), width=corner.fcanvas.stroke(0.35))
    for deg, length_f, half_f, dark_a, light_a in _COMPASS_POINTS:
        a = math.radians(deg - 90)
        length, half_w = r * length_f, r * half_f
        tip = (cx + length * math.cos(a), cy + length * math.sin(a))
        left = (cx + half_w * math.cos(a - math.pi / 2), cy + half_w * math.sin(a - math.pi / 2))
        right = (cx + half_w * math.cos(a + math.pi / 2), cy + half_w * math.sin(a + math.pi / 2))
        d.polygon([tip, left, (cx, cy)], fill=(*TERMINUS_INK, dark_a))
        d.polygon([tip, right, (cx, cy)], fill=(*TERMINUS_RING, light_a))
    hub, hub2 = r * 0.075, r * 0.032
    d.ellipse([cx - hub, cy - hub, cx + hub, cy + hub], fill=(*TERMINUS_INK, 255))
    d.ellipse([cx - hub2, cy - hub2, cx + hub2, cy + hub2], fill=(*TERMINUS_RING, 255))
    d.rounded_rectangle(rose.n_plate, radius=rose.n_pad, fill=(*PLATE, 220))
    d.text(rose.n_xy, "N", fill=(*TERMINUS_INK, 240), font=rose.n_font)
    return img


def profile_rect(spec: CompositionSpec, canvas: Canvas, trim: Box, corner: Stack) -> Box:
    """The elevation-profile strip box, stacked clear of the corner stack."""
    fs = scale(spec)
    fcanvas = corner.fcanvas
    ph = max(1, round(spec.profile_height_in * canvas.dpi * fs))
    inset, gap = round(PROFILE_INSET_IN * fcanvas.dpi), round(PROFILE_GAP_IN * fcanvas.dpi)
    edge_pad = round(KEYLINE_INSET_IN * canvas.dpi) + max(1, round(0.05 * fcanvas.dpi))
    x0 = trim.x0 + inset
    if corner.on_top:
        y0 = max(trim.y0 + inset, corner.bottom + gap)
        ph = max(1, min(ph, trim.y1 - edge_pad - y0))
        y1 = y0 + ph
    else:
        y1 = min(trim.y1 - inset, corner.top - gap)
        ph = max(1, min(ph, y1 - (trim.y0 + edge_pad)))
        y0 = y1 - ph
    pw = min(trim.width - 2 * inset, round(ph * 3.4))
    return Box(x0, y0, x0 + pw, y1)


def draw_profile(img: Image.Image, canvas: Canvas, box: Box,
                 profile: tuple[Floats, Floats] | None) -> Image.Image:
    """Paint the elevation-profile strip inside `box` (no-op when `profile` is None)."""
    if profile is None:
        return img
    dist, elev = profile
    ok = np.isfinite(elev)
    if ok.sum() < 2:
        return img
    dist, elev = dist[ok], elev[ok]
    x0, y0, x1, y1 = box
    ph, pad = box.height, max(2, round(box.height * 0.12))
    over = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    d.rounded_rectangle([x0, y0, x1, y1], radius=max(2, round(ph * 0.08)),
                        fill=(*TRACK_CASING, 232), outline=(*PROFILE_INK, 150),
                        width=max(1, round(canvas.dpi / 300)))
    ax0, ay1, ax1, ay0 = x0 + pad, y1 - pad, x1 - pad, y0 + pad
    emin, emax = float(elev.min()), float(elev.max())
    px = ax0 + (dist / max(1.0, float(dist[-1]))) * (ax1 - ax0)
    py = ay1 - (elev - emin) / max(1.0, emax - emin) * (ay1 - ay0)
    pts = list(zip(px.tolist(), py.tolist(), strict=True))
    d.polygon([(ax0, ay1), *pts, (ax1, ay1)], fill=(*TRACK_INK, 190))
    d.line(pts, fill=(*PROFILE_INK, 255), width=max(1, round(canvas.dpi / 200)), joint="curve")
    si = int(np.argmax(elev))
    d.line([(px[si], py[si]), (px[si], ay0)],
           fill=(*PROFILE_INK, 140), width=max(1, round(canvas.dpi / 300)))
    fnt = fonts.font(max(8, round(ph * 0.16)))
    d.text((ax0, ay0 - round(ph * 0.02)), f"{round(emax * 3.28084):,} ft",
           font=fnt, fill=(*PROFILE_INK, 255))
    d.text((ax0, ay1 - round(ph * 0.20)), f"{round(emin * 3.28084):,} ft",
           font=fnt, fill=(*PROFILE_INK, 200))
    img.alpha_composite(over)
    return img


@dataclass(frozen=True, slots=True)
class Tag:
    """Words on a soft cream plate, measured: a marker's label or a photo's caption."""
    text: str
    font: Font
    ink: tuple[float, float]        # where the glyphs start, from the text's own origin
    width: float
    height: float
    pad: int

    @classmethod
    def of(cls, text: str, font: Font) -> Self:
        left, top, right, bottom = font.getbbox(text)
        pad = max(2, round((bottom - top) * 0.3))
        return cls(text, font, (left, top), right - left + 2 * pad, bottom - top + 2 * pad, pad)

    def fit(self, at: Point, canvas: Canvas, span: tuple[int, int]) -> Point:
        """`at`, the top-left corner, moved to keep the plate on the sheet and in `span`."""
        x = min(at[0], span[1] - self.width - 1)
        return (max(x, span[0]) if span[0] else x,
                min(max(at[1], 0), canvas.height - self.height - 1))

    def draw(self, d: ImageDraw.ImageDraw, at: Point) -> None:
        x, y = at
        d.rounded_rectangle([x, y, x + self.width, y + self.height], radius=self.pad,
                            fill=(*PLATE, 220))
        d.text((x + self.pad - self.ink[0], y + self.pad - self.ink[1]), self.text,
               fill=(*INK, 255), font=self.font)


def tag_font(spec: CompositionSpec, canvas: Canvas) -> Font:
    return fonts.font(max(8, round(canvas.pt(spec.label_pt))))


def draw_number(d: ImageDraw.ImageDraw, number: int, at: Point, mark: int,
                ink: tuple[int, int, int]) -> None:
    """A photo's number, centred in a mark of that diameter."""
    font = fonts.font(max(6, round(mark * 0.62)))
    left, top, right, bottom = font.getbbox(str(number))
    d.text((at[0] - (right - left) / 2 - left, at[1] - (bottom - top) / 2 - top), str(number),
           fill=(*ink, 255), font=font)


@dataclass(frozen=True, slots=True)
class PanelMark:
    text: str
    box: Box
    font: Font
    xy: tuple[int, int]


def panel_marks(spec: CompositionSpec, canvas: Canvas, frames: Sequence[Box]) -> list[PanelMark]:
    """Measure each panel's `k / N` mark in the lower right of its frame."""
    fcanvas = canvas.scaled(scale(spec))
    face = fonts.font(max(7, round(fcanvas.pt(spec.label_pt * 0.62))))
    inset = round(TITLE_INSET_IN * fcanvas.dpi)
    marks: list[PanelMark] = []
    for k, (_, _, x1, y1) in enumerate(frames):
        text = f"{k + 1} / {len(frames)}"
        left, top, right, bottom = map(int, face.getbbox(text))
        pad = max(2, round((bottom - top) * 0.3))
        box = Box(x1 - inset - (right - left) - 2 * pad, y1 - inset - (bottom - top) - 2 * pad,
                  x1 - inset, y1 - inset)
        marks.append(PanelMark(text, box, face, (box.x0 + pad - left, box.y0 + pad - top)))
    return marks


def draw_panel_marks(img: Image.Image, marks: Sequence[PanelMark]) -> Image.Image:
    """Paint each panel's `k / N` mark from its measured layout."""
    d = ImageDraw.Draw(img, "RGBA")
    for m in marks:
        d.rectangle([m.box.x0, m.box.y0, m.box.x1 - 1, m.box.y1 - 1], fill=(*PLATE, 235))
        d.text(m.xy, m.text, fill=(*INK, 255), font=m.font)
    return img
