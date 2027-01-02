# app/canvas.py
"""The pixel grid one render paints: which ground it shows, how many pixels, and how many
pixels make a printed inch. Ground and physical units become pixels here and nowhere else
(invariants 2 and 4)."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, NamedTuple, Self

import numpy as np
from numpy.typing import NDArray

from app.spec import CompositionSpec

type Point = tuple[float, float]
type Rect = tuple[float, float, float, float]


class Box(NamedTuple):
    """A pixel rectangle on a canvas, right and bottom exclusive."""
    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0


@dataclass(frozen=True, slots=True)
class Canvas:
    crop: tuple[float, float, float, float]     # (west, south, east, north), CRS metres
    width: int
    height: int
    dpi: float

    @classmethod
    def of(cls, spec: CompositionSpec, dpi: float) -> Self:
        width, height = spec.pixel_size(dpi)
        return cls(spec.crop, width, height, dpi)

    def at[T: (float, NDArray[np.float64])](self, x: T, y: T) -> tuple[T, T]:
        """The pixel of a ground point, or of a column of them. Row 0 is the north edge."""
        west, south, east, north = self.crop
        return (x - west) / (east - west) * self.width, (north - y) / (north - south) * self.height

    def line(self, track: NDArray[Any]) -> list[Point]:
        """`at` for every vertex of an (N, 2) track, to the same last bit."""
        if not len(track):
            return []
        xy: NDArray[np.float64] = np.asarray(track, float)
        px, py = self.at(xy[:, 0], xy[:, 1])
        return list(zip(px.tolist(), py.tolist(), strict=True))

    def holds(self, point: Point) -> bool:
        return 0 <= point[0] <= self.width and 0 <= point[1] <= self.height

    def pt(self, points: float) -> float:
        """Pixels in a length given in printer's points."""
        return points * self.dpi / 72.0

    def stroke(self, points: float) -> int:
        """A line width in whole pixels, never thinner than one."""
        return max(1, round(self.pt(points)))

    @property
    def box(self) -> Box:
        return Box(0, 0, self.width, self.height)

    def scaled(self, factor: float) -> Canvas:
        """The same pixel grid at `dpi * factor` for furniture sizing."""
        return Canvas(self.crop, self.width, self.height, self.dpi * factor)


@dataclass(frozen=True, slots=True)
class Sheet:
    """A spec laid out at one dpi. `paint` is the spec grown by its bleed: the ground, the
    names and the route fill that. The furniture, the markers and the photos read `spec` and
    measure from `trim`, where the sheet is cut. With no bleed the two are one."""
    spec: CompositionSpec
    paint: CompositionSpec
    canvas: Canvas
    trim: Box

    @classmethod
    def of(cls, spec: CompositionSpec, dpi: float) -> Sheet:
        bleed = spec.bleed_in
        if not bleed:
            canvas = Canvas.of(spec, dpi)
            return cls(spec, spec, canvas, canvas.box)
        west, south, east, north = spec.crop
        ground = bleed * ((east - west) / spec.print_w_in)
        paint = replace(spec, crop=(west - ground, south - ground, east + ground, north + ground),
                        print_w_in=spec.print_w_in + 2 * bleed,
                        print_h_in=spec.print_h_in + 2 * bleed, bleed_in=0.0)
        canvas, cut = Canvas.of(paint, dpi), round(bleed * dpi)
        return cls(spec, paint, canvas, Box(cut, cut, canvas.width - cut, canvas.height - cut))
