# app/photopaint.py
"""Photos on the map: pinned in open ground beside their spots, or hung in a gallery band.

A hotspot's keys are read once, into a `Photo`. A live session is not bounded at the
manifest door, so a malformed `box` or `crop` counts as absent. Every size is physical."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFilter

from app import fonts, furniture, provenance
from app import panels as panel_geo
from app.canvas import Box, Canvas, Point, Rect
from app.spec import CompositionSpec, number_pair

EDGE = (54, 40, 30)             # the keyline and the line to the spot
BAND_PAD_IN = 0.25              # clear air: keyline to box, box to box, caption to edge
ROUTE_CLEARANCE_IN = 0.15       # open ground keeps a box this far off the drawn route
CAPTION_LINE_EM = 1.6           # a band caption's line, as a multiple of label_pt

type Fractions = tuple[float, float, float]
_MAT: Fractions = (0.05, 0.05, 0.05)
_FRAMES: dict[str, Fractions] = {
    "keyline": (0.012, 0.012, 0.012), "borderless": (0.0, 0.0, 0.0), "polaroid": (0.05, 0.05, 0.16)}


@dataclass(frozen=True, slots=True)
class Photo:
    """`number` counts from 1 in hotspot order. `offset` is the box centre from the spot in
    inches, y down. `focus` is the crop's centre, 0..1 on each axis."""
    hotspot: int
    number: int
    source: str
    x: float
    y: float
    caption: str
    offset: Point | None
    focus: Point | None


@dataclass(frozen=True, slots=True)
class Mat:
    """The frame around a photo and its edge line, in pixels."""
    side: int
    top: int
    bottom: int
    edge: int


@dataclass(frozen=True, slots=True)
class Band:
    """The gallery band in inches from the trim's top left. A slot is (centre x, width)."""
    box_in: float
    strip: Rect
    slots: tuple[Point, ...]


def of(spec: CompositionSpec) -> list[Photo]:
    held = [(i, hs) for i, hs in enumerate(spec.hotspots)
            if isinstance(hs, dict) and hs.get("photo")]
    return [Photo(i, number, hs["photo"], hs["x"], hs["y"], (hs.get("label") or "").strip(),
                  number_pair(hs.get("box"), "dx_in", "dy_in"),
                  number_pair(hs.get("crop"), "cx", "cy"))
            for number, (i, hs) in enumerate(held, start=1)]


def banded(spec: CompositionSpec) -> bool:
    """A band layout with no photo changes nothing."""
    return spec.photo_layout == "band" and bool(of(spec))


def mark_px(spec: CompositionSpec, canvas: Canvas) -> int:
    """The diameter of a marker, and of the number on a banded photo that answers it."""
    return max(5, round(spec.marker_diameter_in * canvas.dpi))


# ---- frames ----

def frame_fractions(style: str) -> Fractions:
    """(side, top, bottom) of a frame as fractions of its photo box."""
    return _FRAMES.get(style, _MAT)


def _mat(style: str, box: int, canvas: Canvas) -> Mat:
    if style == "borderless":
        return Mat(0, 0, 0, 0)
    if style == "keyline":
        k = max(1, round(box * 0.012))
        return Mat(k, k, k, canvas.stroke(0.8))
    m = max(2, round(box * 0.05))
    if style == "polaroid":
        return Mat(m, m, max(4, round(box * 0.16)), max(1, m // 3))
    return Mat(m, m, m, max(1, m // 2))


def _load(photo: Photo) -> Image.Image | None:
    """None for a photo that will not open: one bad file must not fail the poster."""
    try:
        return provenance.load_photo(photo.source)
    except Exception:  # noqa: BLE001  # a stranger's file can fail the decoder in any way
        return None


def _square(image: Image.Image, box: int, focus: Point | None) -> Image.Image:
    """The largest square of the photo, as near `focus` as the photo allows."""
    w, h = image.size
    side = min(w, h)
    fx, fy = focus or (0.5, 0.5)
    x0 = round(_within(fx * w - side / 2, 0, w - side))
    y0 = round(_within(fy * h - side / 2, 0, h - side))
    return image.crop((x0, y0, x0 + side, y0 + side)).resize((box, box), Image.Resampling.LANCZOS)


def _within(value: float, lo: float, hi: float) -> float:
    return min(max(value, lo), hi)


def _paste_framed(img: Image.Image, image: Image.Image, at: tuple[int, int], mat: Mat,
                  box: int) -> None:
    """Shadow, mat, photo and edge line, with the frame's top-left corner at `at`."""
    x, y = at
    frame = (x, y, x + image.width + 2 * mat.side, y + image.height + mat.top + mat.bottom)
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle(frame, fill=(20, 16, 12, 110))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(max(1.0, box * 0.04))))
    d = ImageDraw.Draw(img, "RGBA")
    if mat.side:
        d.rectangle(frame, fill=(*furniture.PLATE, 255))
    img.paste(image, (x + mat.side, y + mat.top))
    if mat.edge:
        d.rectangle(frame, outline=(*EDGE, 255), width=mat.edge)


# ---- open ground ----

def leader_end(spot: Point, rect: Rect) -> Point | None:
    """Where the line from `spot` to the centre of `rect` meets its edge. None from inside."""
    x0, y0, x1, y1 = rect
    (ax, ay), cx, cy = spot, (x0 + x1) / 2, (y0 + y1) / 2
    if x0 <= ax <= x1 and y0 <= ay <= y1:
        return None
    t = max((_within(a, lo, hi) - a) / (c - a) if c != a else 0.0
            for a, c, lo, hi in ((ax, cx, x0, x1), (ay, cy, y0, y1)))
    return ax + t * (cx - ax), ay + t * (cy - ay)


def _open_box(spec: CompositionSpec, canvas: Canvas) -> tuple[int, Mat]:
    box = max(24, round(spec.photo_box_in * canvas.dpi))
    return box, _mat(spec.photo_frame_style, box, canvas)


def _frame(photo: Photo, size: tuple[int, int], spec: CompositionSpec, canvas: Canvas,
           trim: Box) -> Box:
    """The frame around a `size` photo, edge line included. It never crosses a seam."""
    box, mat = _open_box(spec, canvas)
    w, h = size[0] + 2 * mat.side + 1, size[1] + mat.top + mat.bottom + 1
    ax, ay = canvas.at(photo.x, photo.y)
    if photo.offset is None:                # up and to the right of its spot
        lo, hi = panel_geo.span_px_at(spec, ax, canvas.dpi, canvas.width)
        x = int(_within(ax + box * 0.35, lo, hi - w))
        y = int(_within(ay - (h - 1) - box * 0.35, 0, canvas.height - h))
        return Box(x, y, x + w, y + h)
    cx, cy = ax + photo.offset[0] * canvas.dpi, ay + photo.offset[1] * canvas.dpi
    lo, hi = panel_geo.span_px_at(spec, cx, canvas.dpi, canvas.width)
    lo, hi = max(lo, trim.x0), min(hi, trim.x1)
    x = round(_within(cx - size[0] / 2 - mat.side, lo, max(lo, hi - w)))
    y = round(_within(cy - size[1] / 2 - mat.top, trim.y0, max(trim.y0, trim.y1 - h)))
    return Box(x, y, x + w, y + h)


def open_frames(spec: CompositionSpec, canvas: Canvas, trim: Box) -> list[Box]:
    """The open-ground frames a place name must avoid: every photo cut to its box. A fitted
    photo is as big as its pixels make it, so it is left out."""
    if banded(spec):
        return []
    box, _ = _open_box(spec, canvas)
    return [_frame(photo, (box, box), spec, canvas, trim)
            for photo in of(spec) if photo.offset or photo.focus]


def _draw_open(img: Image.Image, spec: CompositionSpec, canvas: Canvas, trim: Box) -> None:
    box, mat = _open_box(spec, canvas)
    for photo in of(spec):
        image = _load(photo)
        if image is None:
            continue
        if photo.offset or photo.focus:
            image = _square(image, box, photo.focus)
        else:
            image.thumbnail((box, box))
        x0, y0, x1, y1 = _frame(photo, image.size, spec, canvas, trim)
        spot = canvas.at(photo.x, photo.y)
        end = (leader_end(spot, (x0, y0, x1 - 1, y1 - 1)) if photo.offset
               else (x0 + max(mat.side, 1), y1 - 1 - max(mat.bottom, 1)))
        if end is not None:
            ImageDraw.Draw(img, "RGBA").line([spot, end], fill=(*EDGE, 255),
                                             width=max(1, round(box * 0.02)))
        _paste_framed(img, image, (x0, y0), mat, box)


# ---- the gallery band ----

def _framed_height_in(style: str, box_in: float) -> float:
    _, top, bottom = frame_fractions(style)
    return box_in * (1 + top + bottom)


def band_height_in(style: str, box_in: float, label_pt: float) -> float:
    """The band's height: the framed box, a pad on each side and the caption's line. It does
    not depend on the photos, so Prepare can grow the frame before it has a layout."""
    return (_framed_height_in(style, box_in) + 2 * BAND_PAD_IN
            + label_pt * CAPTION_LINE_EM / 72.0)


def band_strip_in(spec: CompositionSpec, sheet: Point) -> Rect:
    """The band inside the keyline, at its end of a `sheet` of (width, height) inches."""
    inset = furniture.KEYLINE_INSET_IN
    height = band_height_in(spec.photo_frame_style, spec.photo_box_in, spec.label_pt)
    y0 = sheet[1] - inset - height if spec.photo_band_side == "bottom" else inset
    return inset, y0, sheet[0] - inset, y0 + height


def _shares(count: int, rooms: Sequence[int], widths: Sequence[float]) -> list[int]:
    """`count` boxes dealt to the panels evenly by width, left first, none over its room."""
    shares = [0] * len(rooms)
    for _ in range(count):
        k = min((k for k, room in enumerate(rooms) if shares[k] < room),
                key=lambda k: ((shares[k] + 1) / widths[k], k))
        shares[k] += 1
    return shares


def _band(spec: CompositionSpec, sheet: Point) -> Band:
    """One row of every photo. A crowded band shrinks its boxes until the row fits, and a
    set deals them to its panels, so that none crosses a seam."""
    count = len(of(spec))
    side = frame_fractions(spec.photo_frame_style)[0]
    inset = furniture.KEYLINE_INSET_IN + BAND_PAD_IN
    spans = panel_geo.panel_spans_in(spec) if panel_geo.is_set(spec) else [(0.0, sheet[0])]
    widths = [max(0.0, x1 - x0 - 2 * inset) for x0, x1 in spans]

    def rooms(box: float) -> list[int]:
        return [int((w + BAND_PAD_IN) // (box * (1 + 2 * side) + BAND_PAD_IN)) for w in widths]

    box = float(spec.photo_box_in)
    if sum(rooms(box)) < count:
        lo, hi = 0.0, box
        for _ in range(48):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if sum(rooms(mid)) >= count else (lo, mid)
        box = lo
    shares = _shares(count, rooms(box), widths) if box else []
    slots = tuple((x0 + inset + (j + 0.5) * (w / n), w / n)
                  for (x0, _), w, n in zip(spans, widths, shares, strict=False) for j in range(n))
    return Band(box, band_strip_in(spec, sheet), slots)


def _sheet_in(spec: CompositionSpec, canvas: Canvas, trim: Box) -> Point:
    """The trimmed sheet in inches. The place names see a spec already grown by the bleed,
    so there the trim is measured."""
    if trim == canvas.box or spec.bleed_in > 0:
        return float(spec.print_w_in), float(spec.print_h_in)
    return trim.width / canvas.dpi, trim.height / canvas.dpi


def band_strip(spec: CompositionSpec, canvas: Canvas, trim: Box) -> Box:
    x0, y0, x1, y1 = (round(v * canvas.dpi)
                      for v in band_strip_in(spec, _sheet_in(spec, canvas, trim)))
    return Box(trim.x0 + x0, trim.y0 + y0, trim.x0 + x1, trim.y0 + y1)


def _caption(text: str, font: fonts.Font, room: float) -> furniture.Tag:
    """The caption, cut short when it would run into its neighbour's."""
    tag = furniture.Tag.of(text, font)
    while len(text) > 1 and font.getlength(text) > room - 2 * tag.pad:
        text = text[:-2].rstrip() + "\u2026"
    return furniture.Tag.of(text, font)


def _draw_band(img: Image.Image, spec: CompositionSpec, canvas: Canvas, trim: Box) -> None:
    """The row of numbered photos. Their spots carry the same numbers (app/markers.py)."""
    dpi, style = canvas.dpi, spec.photo_frame_style
    band = _band(spec, _sheet_in(spec, canvas, trim))
    box, mark = max(4, round(band.box_in * dpi)), mark_px(spec, canvas)
    mat = _mat(style, box, canvas)
    font = furniture.tag_font(spec, canvas)
    top_in = band.strip[1] + BAND_PAD_IN
    centre_in = top_in + band.box_in * (frame_fractions(style)[1] + 0.5)
    y = trim.y0 + round(centre_in * dpi - box / 2) - mat.top
    captions_y = (trim.y0 + max(1, round(0.04 * dpi))
                  + (top_in + _framed_height_in(style, spec.photo_box_in)) * dpi)
    for photo, (centre, width) in zip(of(spec), band.slots, strict=False):
        image = _load(photo)
        if image is None:
            continue
        x = trim.x0 + round(centre * dpi - box / 2) - mat.side
        _paste_framed(img, _square(image, box, photo.focus), (x, y), mat, box)
        d, r = ImageDraw.Draw(img, "RGBA"), mark / 2
        d.ellipse([x - r, y - r, x + r, y + r], fill=(*EDGE, 255),
                  outline=(*furniture.PLATE, 255), width=max(1, round(mark * 0.08)))
        furniture.draw_number(d, photo.number, (x, y), mark, furniture.PLATE)
        if photo.caption:
            tag = _caption(photo.caption, font, (width - BAND_PAD_IN) * dpi)
            span = panel_geo.span_px_at(spec, x + mat.side, dpi, canvas.width)
            tag.draw(d, tag.fit((trim.x0 + centre * dpi - tag.width / 2, captions_y), canvas, span))


def draw(img: Image.Image, spec: CompositionSpec, canvas: Canvas, trim: Box) -> Image.Image:
    """Paint the photos onto an RGBA sheet."""
    (_draw_band if banded(spec) else _draw_open)(img, spec, canvas, trim)
    return img
