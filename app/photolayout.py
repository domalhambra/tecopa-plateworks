# app/photolayout.py
"""Lay order photos out in open ground on an render.Occupancy, or send all to the band.
Spots are sheet inches (x, y), y down; box offsets (dx_in, dy_in) are the photo centre's
offset from its spot. Frame (side, top, bottom) are fractions of box_in for the mat."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app import render

OPEN_MAX = 8
BAND_MAX = 12
RING_DIRECTIONS = 8
RING_STEPS_IN = (0.6, 1.0, 1.5)

_DIRECTIONS = ((0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1))
_EPS = 1e-6

type Pt = tuple[float, float]
type Rect = tuple[float, float, float, float]
type Seg = tuple[Pt, Pt]
type Frame = tuple[float, float, float]


def _centre_offset(direction: tuple[int, int], step: float, box_in: float, frame: Frame) -> Pt:
    sx, sy = direction
    norm = math.hypot(sx, sy)
    fs, ft, fb = frame
    hx = box_in * (0.5 + fs)
    hy = box_in * (0.5 + (fb if sy < 0 else ft))
    return (round(sx / norm * step + sx * hx, 9), round(sy / norm * step + sy * hy, 9))


def _box_rect(spot: Pt, off: Pt, box_in: float, dpi: float, frame: Frame) -> Rect:
    fs, ft, fb = frame
    cx, cy = (spot[0] + off[0]) * dpi, (spot[1] + off[1]) * dpi
    h = box_in * dpi / 2.0
    s, t, b = box_in * dpi * fs, box_in * dpi * ft, box_in * dpi * fb
    return (cx - h - s, cy - h - t, cx + h + s, cy + h + b)


def _leader(spot: Pt, rect: Rect, dpi: float) -> Seg | None:
    ax, ay = spot[0] * dpi, spot[1] * dpi
    end = render._leader_end(ax, ay, rect)  # type: ignore[no-untyped-call]  # render.py is legacy
    return None if end is None else ((ax, ay), (float(end[0]), float(end[1])))


def _rects_overlap(a: Rect, b: Rect, pad: float = 0.0) -> bool:
    return (a[0] < b[2] + pad - _EPS and b[0] < a[2] + pad - _EPS
            and a[1] < b[3] + pad - _EPS and b[1] < a[3] + pad - _EPS)


def _cross(a: Pt, b: Pt, c: Pt) -> float:
    v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return 0.0 if abs(v) < _EPS else v


def _leaders_clash(s: Seg, t: Seg, dpi: float) -> bool:
    """True when two leaders cross or share a ray (same-spot contact at the start is ok)."""
    (p1, p2), (p3, p4) = s, t
    if abs(p1[0] - p3[0]) <= 1e-9 * dpi and abs(p1[1] - p3[1]) <= 1e-9 * dpi:
        ux, uy, vx, vy = p2[0] - p1[0], p2[1] - p1[1], p4[0] - p3[0], p4[1] - p3[1]
        scale = max(1.0, math.hypot(ux, uy) * math.hypot(vx, vy))
        return abs(ux * vy - uy * vx) <= _EPS * scale and ux * vx + uy * vy > 0
    b1 = (min(p1[0], p2[0]), min(p1[1], p2[1]), max(p1[0], p2[0]), max(p1[1], p2[1]))
    b2 = (min(p3[0], p4[0]), min(p3[1], p4[1]), max(p3[0], p4[0]), max(p3[1], p4[1]))
    if not _rects_overlap(b1, b2, 2 * _EPS):
        return False
    return (_cross(p1, p2, p3) * _cross(p1, p2, p4) <= 0
            and _cross(p3, p4, p1) * _cross(p3, p4, p2) <= 0)


def _segment_hits_rect(seg: Seg, rect: Rect) -> bool:
    """Liang-Barsky test for segment touching rect (edges included)."""
    (x0, y0), (x1, y1) = seg
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - rect[0]), (dx, rect[2] - x0),
                 (-dy, y0 - rect[1]), (dy, rect[3] - y0)):
        if abs(p) < 1e-12:
            if q < -_EPS:
                return False
        elif p < 0:
            t0 = max(t0, q / p)
        else:
            t1 = min(t1, q / p)
    return t0 <= t1 + _EPS


def _holds(rect: Rect, spot: Pt, dpi: float) -> bool:
    x, y = spot[0] * dpi, spot[1] * dpi
    return rect[0] - _EPS <= x <= rect[2] + _EPS and rect[1] - _EPS <= y <= rect[3] + _EPS


def _covers(rect: Rect, other_spot: Pt, own_spot: Pt, dpi: float) -> bool:
    same = abs(other_spot[0] - own_spot[0]) <= 1e-9 and abs(other_spot[1] - own_spot[1]) <= 1e-9
    return not same and _holds(rect, other_spot, dpi)


def _ground_ok(rect: Rect, occ: render.Occupancy) -> bool:
    w, h = occ.size_px
    tx0, ty0, tx1, ty1 = occ.trim_px or (0, 0, w, h)
    if (rect[0] < tx0 - _EPS or rect[1] < ty0 - _EPS
            or rect[2] > tx1 + _EPS or rect[3] > ty1 + _EPS):
        return False
    if any(_rects_overlap(rect, r) for r in occ.rects):
        return False
    x0, y0 = max(0, math.floor(rect[0] + _EPS)), max(0, math.floor(rect[1] + _EPS))
    x1, y1 = min(w, math.ceil(rect[2] - _EPS)), min(h, math.ceil(rect[3] - _EPS))
    return not bool(occ.route[y0:y1, x0:x1].any())


@dataclass(slots=True)
class _Board:
    spots: list[Pt]
    box_in: float
    frame: Frame
    occ: render.Occupancy
    dpi: float
    pad: float
    boxes: dict[int, Pt] = field(default_factory=dict)
    rects: dict[int, Rect] = field(default_factory=dict)
    leaders: list[Seg] = field(default_factory=list)

    def add_fixed(self, i: int, off: Pt) -> None:
        rect = _box_rect(self.spots[i], off, self.box_in, self.dpi, self.frame)
        self.boxes[i], self.rects[i] = off, rect
        seg = _leader(self.spots[i], rect, self.dpi)
        if seg is not None:
            self.leaders.append(seg)

    def _clear(self, i: int, rect: Rect, seg: Seg) -> bool:
        spot = self.spots[i]
        return (
            not any(_covers(rect, s, spot, self.dpi) for j, s in enumerate(self.spots) if j != i)
            and not any(_rects_overlap(rect, r, self.pad) for r in self.rects.values())
            and not any(_leaders_clash(seg, other, self.dpi) for other in self.leaders)
            and not any(_segment_hits_rect(seg, r) for r in self.rects.values()
                        if not _holds(r, spot, self.dpi))
            and not any(_segment_hits_rect(other, rect) for other in self.leaders)
        )

    def place_best(self, i: int) -> bool:
        best: tuple[tuple[float, int], Pt, Rect, Seg] | None = None
        for step in RING_STEPS_IN:
            for rank, direction in enumerate(_DIRECTIONS):
                off = _centre_offset(direction, step, self.box_in, self.frame)
                rect = _box_rect(self.spots[i], off, self.box_in, self.dpi, self.frame)
                seg = _leader(self.spots[i], rect, self.dpi) if _ground_ok(rect, self.occ) else None
                if seg is None or not self._clear(i, rect, seg):
                    continue
                key = (round(math.hypot(seg[1][0] - seg[0][0], seg[1][1] - seg[0][1]), 6), rank)
                if best is None or key < best[0]:
                    best = (key, off, rect, seg)
        if best is None:
            return False
        _, off, rect, seg = best
        self.boxes[i], self.rects[i] = off, rect
        self.leaders.append(seg)
        return True


def layout(spots_in: Sequence[Pt], box_in: float, occ: render.Occupancy,
           fixed: Mapping[int, Pt] | None = None,
           frame: Frame = (0.0, 0.0, 0.0)) -> dict[str, Any]:
    """Place a framed photo box for each spot, or send every photo to the band."""
    band: dict[str, Any] = {"layout": "band", "boxes": {}, "unplaced": []}
    n = len(spots_in)
    if n > OPEN_MAX:
        return band
    dpi = float(occ.dpi)
    board = _Board(
        spots=[(float(x), float(y)) for x, y in spots_in],
        box_in=float(box_in),
        frame=(float(frame[0]), float(frame[1]), float(frame[2])),
        occ=occ, dpi=dpi, pad=render.BAND_PAD_IN * dpi,
    )
    fixed_map = {int(i): (float(o[0]), float(o[1]))
                 for i, o in (fixed or {}).items() if 0 <= int(i) < n}
    for i in sorted(fixed_map):
        board.add_fixed(i, fixed_map[i])
    rest = sorted((i for i in range(n) if i not in fixed_map),
                  key=lambda i: (spots_in[i][1], spots_in[i][0], i))
    for i in rest:
        if not board.place_best(i):
            return band
    return {"layout": "open", "boxes": {i: board.boxes[i] for i in sorted(board.boxes)},
            "unplaced": []}
