# app/spec.py
"""The composition spec: every picture decision, in ground metres and print inches, and
the one validator. Each field's annotation is its type rule, and RANGES is its bound."""
from __future__ import annotations

import numbers
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard, get_args, get_origin, get_type_hints

import numpy as np

from app import panels as panel_geo


class SpecError(ValueError):
    """This picture cannot be made. The API answers any SpecError with a 422."""


class ZoomTooTightError(SpecError):
    """The crop asks for finer ground than the plate holds (invariant 6)."""


class OutputTooLargeError(SpecError):
    """The sheet would not fit in memory."""


class OffDemError(SpecError):
    """The crop passes the edge of the elevation data. Raised by the render, which has
    the DEM: terrain is never invented."""


MAX_OUTPUT_PIXELS = 120_000_000     # 24 x 36 in at 300 dpi is 78 MP
FINAL_DPI = 300                     # a print's final; a wallpaper's is its screen's ppi
MAX_UPSAMPLE = 2.0                  # past twice the plate's detail the relief goes soft
SCREEN_PPI_BOUNDS = (72.0, 600.0)
BLEED_MAX_IN = 0.5                  # a US lab asks for 0.125, large format up to 0.25
EDITION_MAX = 999
CREDIT_MAX_CHARS = 200
TITLE_MAX_CHARS = 200
ASPECT_TOLERANCE = 0.02

OutputKind = Literal["print", "wallpaper"]
PhotoFrameStyle = Literal["mat", "keyline", "borderless", "polaroid"]
PhotoLayout = Literal["open", "band"]
PhotoBandSide = Literal["top", "bottom"]
LightMode = Literal["archival", "journey"]
TrackColorMode = Literal["none", "elevation", "grade"]
LabelPlaceMode = Literal["anchor", "smart"]
PHOTO_LAYOUTS = get_args(PhotoLayout)
PHOTO_BAND_SIDES = get_args(PhotoBandSide)
PHOTO_SOURCES = ("gps", "time", "manual")

# The sliders' bounds. A value outside is refused, never clamped.
STYLE_BOUNDS = {
    "track_width_pt": (0.8, 6.0), "track_halo": (0.0, 0.9),
    "marker_diameter_in": (0.1, 0.5), "marker_ring": (0.0, 0.25),
    "furniture_scale": (0.6, 1.6), "terrain_depth": (0.0, 1.5),
    "shadow_strength": (0.0, 1.0),
    "sun_azimuth_deg": (0.0, 360.0),
    "sun_altitude_deg": (8.0, 80.0),    # the floor keeps the cast shadows bounded
    "golden_strength": (0.0, 1.0), "profile_height_in": (0.0, 2.5),
    "soft_light": (0.0, 1.0), "haze_strength": (0.0, 1.0),
    "water_depth": (0.0, 1.0)}
RANGES = {**STYLE_BOUNDS, "bleed_in": (0.0, BLEED_MAX_IN), "edition": (1, EDITION_MAX),
          "top_clear_frac": (0.0, 0.35), "bottom_clear_frac": (0.0, 0.35)}


def year_span(track_days: list[Any] | None) -> str:
    """"2024" or "2024–2026" across the dated days, or "" with no date. The digits must be
    ASCII: a day can come from an uploaded file, and this text goes in an HTTP header."""
    years = sorted({d[:4] for d in track_days or []
                    if isinstance(d, str) and len(d) >= 4 and d[:4].isascii() and d[:4].isdigit()})
    return "–".join(dict.fromkeys((years[0], years[-1]))) if years else ""


def finite_number(v: object, limit: float = sys.float_info.max) -> TypeGuard[float]:
    """A finite int or float within [-limit, limit]. Not a bool, and not an int too big
    to be a float."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) <= limit


def number_pair(value: object, first: str, second: str) -> tuple[float, float] | None:
    """The two finite numbers a dict holds under these keys, or None."""
    a, b = (value.get(first), value.get(second)) if isinstance(value, dict) else (None, None)
    return (a, b) if finite_number(a) and finite_number(b) else None


def _require(ok: object, why: str, error: type[SpecError] = SpecError) -> None:
    if not ok:
        raise error(why)


# annotation -> the classes it accepts, and the words for them. numpy's scalars count: the
# render path and the wallpaper presets put them on a spec.
_ACCEPTS: dict[Any, tuple[tuple[type, ...], str]] = {
    float: ((numbers.Real,), "a number"), int: ((numbers.Integral,), "a whole number"),
    str: ((str,), "text"), bool: ((bool, np.bool_), "true or false"),
    list[Any]: ((list, tuple), "a list"), tuple: ((list, tuple), "a list"),
    list[Any] | None: ((list, tuple, type(None)), "a list")}


def _all_numbers(values: Iterable[object], kind: type = numbers.Real) -> bool:
    """A file can hold anything here. True is not the number 1."""
    return all(isinstance(v, kind) and not isinstance(v, bool) for v in values)


def _measurable(*values: float) -> bool:
    """Real sizes only: not NaN, not infinite, and not an integer too long for a float."""
    return all(abs(v) < 1e12 for v in values)


def _check_type(name: str, value: object, hint: Any) -> None:
    """A file can put any JSON value in any field."""
    if get_origin(hint) is Literal:
        choices = get_args(hint)
        _require(isinstance(value, str) and value in choices, f"{name} must be one of {choices}")
        return
    classes, words = _ACCEPTS[tuple if get_origin(hint) is tuple else hint]
    _require(isinstance(value, classes) and (hint is bool or not isinstance(value, bool)),
             f"{name} must be {words}")


@dataclass
class CompositionSpec:
    region_id: str
    crs: str
    crop: tuple[float, float, float, float]     # min_x, min_y, max_x, max_y in CRS metres
    print_w_in: float
    print_h_in: float
    native_resolution_m: float
    tracks: list[Any]           # (N, 2) arrays in CRS metres
    hotspots: list[Any]         # {"x", "y", "weight"} and optional "label", "icon", "mark",
                                # "photo"; a photo adds "box", "crop" and "source"
    seed: int = 7
    track_days: list[Any] | None = None     # parallel to tracks: one day is one journey

    # The route and its marks, in points and inches (invariant 2)
    track_width_pt: float = 2.6
    track_max_darken: float = 0.9
    marker_diameter_in: float = 0.24
    grain_cell_in: float = 0.014
    grain_strength: float = 0.05
    title_pt: float = 22.0
    title_text: str = ""
    label_pt: float = 13.0
    photo_box_in: float = 1.5               # a pinned photo's long edge
    contours: bool = False
    compass: bool = True
    biome: bool = False                     # tint by land cover
    labels: bool = False                    # place names
    track_rgb: tuple[int, int, int] = (214, 158, 58)
    track_halo: float = 0.7
    marker_ring: float = 0.09               # fraction of the marker's diameter
    photo_frame_style: PhotoFrameStyle = "mat"
    photo_layout: PhotoLayout = "open"      # on open ground, or a band across one end
    photo_band_side: PhotoBandSide = "top"
    furniture_scale: float = 1.0            # on top of the automatic sheet-size scale

    # Terrain. 0 turns each of these off.
    terrain_depth: float = 1.0
    shadow_strength: float = 0.5

    # The sheet. A wallpaper's print size is its pixels over its ppi.
    output_kind: OutputKind = "print"
    screen_ppi: float = 0.0
    keyline: bool = True
    top_clear_frac: float = 0.0             # automatic place names stay out of these bands
    bottom_clear_frac: float = 0.0
    bleed_in: float = 0.0                   # real terrain past the trim, on every side

    edition: int = 1
    credit_text: str = ""                   # derived from the plate's sources, never typed

    # The journey's own sun. The angles ride the spec; the GPX times never do.
    light_mode: LightMode = "archival"
    sun_azimuth_deg: float = 315.0
    sun_altitude_deg: float = 45.0
    golden_strength: float = 0.7

    profile: bool = False                   # the elevation strip
    profile_height_in: float = 0.9
    track_color_by: TrackColorMode = "none"
    label_place: LabelPlaceMode = "anchor"
    track_weave: bool = False               # a newer journey crosses over an older one

    soft_light: float = 0.0
    haze_strength: float = 0.0
    water_depth: float = 0.0                # from distance to shore: the DEM has no soundings
    dry_lakes: bool = False

    # A set is one sheet, gaps included, cut into panels (app/panels.py)
    panels: int = 1
    panel_gap_in: float = 0.0

    def pixel_size(self, dpi: float) -> tuple[int, int]:
        """The delivered canvas: the trim and its bleed."""
        return (round((self.print_w_in + 2 * self.bleed_in) * dpi),
                round((self.print_h_in + 2 * self.bleed_in) * dpi))

    def final_dpi(self) -> float:
        return self.screen_ppi if self.output_kind == "wallpaper" else float(FINAL_DPI)

    def ground_per_pixel(self, dpi: float) -> float:
        """Metres of ground in one pixel, on the finer axis. Measured on the trim: bleed
        adds ground and pixels in the same ratio."""
        x0, y0, x1, y1 = self.crop
        return min((x1 - x0) / max(1, round(self.print_w_in * dpi)),
                   (y1 - y0) / max(1, round(self.print_h_in * dpi)))

    def validate(self, dpi: float = 300) -> CompositionSpec:
        """Self, or a SpecError that names what is wrong. Order matters: a value's type
        comes before its range, and its range before any arithmetic on it."""
        self._check_fields()
        self._check_output()
        self._check_sheet(dpi)
        self._check_crop(dpi)
        return self

    def _check_fields(self) -> None:
        for name, hint in _HINTS.items():
            _check_type(name, getattr(self, name), hint)
        for name, (lo, hi) in RANGES.items():
            _require(lo <= getattr(self, name) <= hi, f"{name} must be between {lo} and {hi}")
        crop: Sequence[float] = self.crop           # an uploaded file can hold any length
        ink: Sequence[int] = self.track_rgb
        _require(len(crop) == 4 and _all_numbers(crop), "crop must be four numbers")
        _require(_measurable(*self.crop), "crop bounds are not finite")
        _require(_measurable(self.print_w_in, self.print_h_in), "print size is not finite")
        _require(_measurable(self.native_resolution_m), "native_resolution_m is not finite")
        _require(len(ink) == 3 and _all_numbers(ink, int) and all(0 <= c <= 255 for c in ink),
                 "track_rgb must be three 0-255 integers")
        _require(len(self.title_text) <= TITLE_MAX_CHARS,
                 f"title_text must be at most {TITLE_MAX_CHARS} characters")
        _require(len(self.credit_text) <= CREDIT_MAX_CHARS,
                 f"credit_text must be at most {CREDIT_MAX_CHARS} characters")
        _require(all(" " <= c <= "~" for c in self.credit_text),
                 "credit_text must be printable ASCII")

    def _check_output(self) -> None:
        """What a wallpaper, a single sheet and a set of panels may each carry."""
        _require(self.panels in panel_geo.PANEL_COUNTS, "panels must be 1, 2 or 3")
        _require(self.panel_gap_in in panel_geo.GAPS_IN, "panel_gap_in must be 0, 2 or 4")
        if self.output_kind == "wallpaper":
            lo, hi = SCREEN_PPI_BOUNDS
            _require(lo <= self.screen_ppi <= hi,
                     f"screen_ppi must be between {lo:.0f} and {hi:.0f} for a wallpaper")
            _require(not self.bleed_in,
                     "bleed is a print-trim concept -- this output has no trimmer")
            _require(self.panels == 1, "a set is a print -- a wallpaper has no panels")
        if self.panels == 1:
            _require(not self.panel_gap_in,
                     "panel_gap_in is for a set -- a single sheet has no gap")
            return
        _require(not self.bleed_in, "a set takes no bleed")
        sizes = panel_geo.sheet_sizes(self.panels, self.panel_gap_in)
        _require(any(abs(self.print_w_in - w) < 1e-6 and abs(self.print_h_in - h) < 1e-6
                     for w, h in sizes),
                 f"a set of {self.panels} panels with a {self.panel_gap_in:g} in gap is "
                 f"{' or '.join(f'{w:g}x{h:g}' for w, h in sizes)} in, "
                 f"not {self.print_w_in:g}x{self.print_h_in:g}")

    def _check_sheet(self, dpi: float) -> None:
        w, h = self.pixel_size(dpi)
        _require(w >= 1 and h >= 1,
                 f"print size {self.print_w_in}x{self.print_h_in} in is not renderable")
        _require(w * h <= MAX_OUTPUT_PIXELS,
                 f"{w}x{h}px ({w * h / 1e6:.0f} MP) exceeds the {MAX_OUTPUT_PIXELS // 1_000_000} "
                 f"MP output ceiling; choose a smaller print size", OutputTooLargeError)

    def _check_crop(self, dpi: float) -> None:
        x0, y0, x1, y1 = self.crop
        _require(x1 > x0 and y1 > y0, "crop is empty or inverted")
        crop_ar, print_ar = (x1 - x0) / (y1 - y0), self.print_w_in / self.print_h_in
        _require(abs(crop_ar - print_ar) / print_ar <= ASPECT_TOLERANCE,
                 f"crop aspect {crop_ar:.3f} doesn't match print aspect {print_ar:.3f}; "
                 f"the picture would be stretched -- re-frame the crop")
        ground, floor = self.ground_per_pixel(dpi), self.native_resolution_m / MAX_UPSAMPLE
        _require(ground >= floor,
                 f"{ground:.3g} m/px requested, data floor is {floor:g} m/px "
                 f"({self.native_resolution_m:g} m plate, at most {MAX_UPSAMPLE:g}x upsampled)",
                 ZoomTooTightError)


_HINTS = get_type_hints(CompositionSpec)
