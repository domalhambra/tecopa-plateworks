# app/markers.py
"""The marker layer: a gold disc on each spot, with its icon, its label or its photo's number."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw, ImageFilter

from app import furniture, photopaint
from app import panels as panel_geo
from app.canvas import Canvas, Point, Rect
from app.furniture import INK, PLATE, Tag
from app.spec import CompositionSpec

FILL = (190, 158, 92)           # muted rabbitbrush gold


@dataclass(frozen=True, slots=True)
class Marker:
    """A marker whose spot is on the canvas. `number` is its photo's in the gallery band."""
    spot: Point
    label: str
    icon: str
    number: int | None


def on(spec: CompositionSpec, canvas: Canvas) -> list[Marker]:
    numbers = {p.hotspot: p.number for p in photopaint.of(spec)} if photopaint.banded(spec) else {}
    found = [Marker(canvas.at(hs["x"], hs["y"]), (hs.get("label") or "").strip(),
                    (hs.get("icon") or "").strip(), numbers.get(i))
             for i, hs in enumerate(spec.hotspots)]
    return [marker for marker in found if canvas.holds(marker.spot)]


def _tag(marker: Marker, spec: CompositionSpec, canvas: Canvas) -> tuple[Tag, Point] | None:
    """The marker's label and its place: to the right, inside the panel that holds the spot.
    On a set, a label with no room there goes to the left: pulled back from the seam it would
    cover its own marker. A numbered marker has none: its caption hangs in the band."""
    if not marker.label or marker.number is not None:
        return None
    (x, y), reach = marker.spot, photopaint.mark_px(spec, canvas) * 0.75
    lo, hi = panel_geo.span_px_at(spec, x, canvas.dpi, canvas.width)
    tag = Tag.of(marker.label, furniture.tag_font(spec, canvas))
    left = x - reach - tag.width
    goes_left = panel_geo.is_set(spec) and x + reach + tag.width > hi - 1 and left >= lo
    return tag, tag.fit((left if goes_left else x + reach, y - tag.height / 2), canvas, (lo, hi))


def rects(spec: CompositionSpec, canvas: Canvas) -> list[Rect]:
    """What the markers cover: each disc and each label."""
    r = photopaint.mark_px(spec, canvas) / 2
    out: list[Rect] = []
    for marker in on(spec, canvas):
        x, y = marker.spot
        out.append((x - r, y - r, x + r, y + r))
        if placed := _tag(marker, spec, canvas):
            tag, (tx, ty) = placed
            out.append((tx, ty, tx + tag.width, ty + tag.height))
    return out


def _star(x: float, y: float, r: float) -> list[Point]:
    return [(x + reach * math.cos(turn), y + reach * math.sin(turn))
            for k in range(10)
            for reach, turn in [(r * (0.42 if k % 2 else 1.0), -math.pi / 2 + k * math.pi / 5)]]


def _draw_icon(d: ImageDraw.ImageDraw, icon: str, spot: Point, r: float) -> None:
    """Vector shapes only, so an icon needs no font. An unknown name is a bare disc."""
    (x, y), ink, paper = spot, (*INK, 255), (*PLATE, 255)
    match icon:
        case "peak" | "camp":
            d.polygon([(x, y - r), (x + r, y + r * 0.7), (x - r, y + r * 0.7)], fill=ink)
            if icon == "camp":                          # the tent's door
                d.line([(x, y - r), (x, y + r * 0.7)], fill=paper, width=max(1, round(r * 0.18)))
        case "water":
            d.ellipse([x - r * 0.8, y - r * 0.2, x + r * 0.8, y + r * 0.9], fill=ink)
            d.polygon([(x, y - r), (x + r * 0.62, y + r * 0.2), (x - r * 0.62, y + r * 0.2)],
                      fill=ink)
        case "flag":
            d.line([(x - r * 0.5, y - r), (x - r * 0.5, y + r)], fill=ink,
                   width=max(1, round(r * 0.22)))
            d.polygon([(x - r * 0.5, y - r), (x + r * 0.8, y - r * 0.55),
                       (x - r * 0.5, y - r * 0.1)], fill=ink)
        case "camera":
            d.rounded_rectangle([x - r * 0.85, y - r * 0.5, x + r * 0.85, y + r * 0.6],
                                radius=max(1, round(r * 0.2)), fill=ink)
            d.ellipse([x - r * 0.35, y - r * 0.2, x + r * 0.35, y + r * 0.5], fill=paper)
        case "star":
            d.polygon(_star(x, y, r), fill=ink)
        case _:
            pass


def draw(img: Image.Image, spec: CompositionSpec, canvas: Canvas,
         lum: NDArray[np.floating]) -> Image.Image:
    """Paint every marker. `lum` is the painted ground's lightness, 0..1: it picks the ring."""
    mark = photopaint.mark_px(spec, canvas)
    r, drop, ring = mark / 2, max(1, round(mark * 0.07)), round(mark * spec.marker_ring)
    markers = on(spec, canvas)
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    under = ImageDraw.Draw(shadow)
    for x, y in (marker.spot for marker in markers):
        under.ellipse([x - r, y - r + drop, x + r, y + r + drop], fill=(22, 19, 16, 105))
    img = Image.alpha_composite(img.convert("RGBA"),
                                shadow.filter(ImageFilter.GaussianBlur(max(1.0, mark * 0.11))))
    d = ImageDraw.Draw(img, "RGBA")
    for marker in markers:
        x, y = marker.spot
        dark = lum[min(int(y), canvas.height - 1), min(int(x), canvas.width - 1)] < 0.5
        d.ellipse([x - r, y - r, x + r, y + r], fill=(*FILL, 255), width=max(1, ring),
                  outline=((*PLATE, 235) if dark else (43, 42, 40, 230)) if ring else None)
        if marker.number is not None:
            furniture.draw_number(d, marker.number, marker.spot, mark, INK)
            continue
        _draw_icon(d, marker.icon, marker.spot, r * 0.62)
        if placed := _tag(marker, spec, canvas):
            tag, at = placed
            tag.draw(d, at)
    return img
