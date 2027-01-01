# app/fonts.py
"""Typographic roles, per-thread font caching and letterspaced text.

A role is a name, never a file: licensed faces stay out of this public repo, and the
operator binds them via TECOPA_FONT_<ROLE> (or sheet-wide TECOPA_FONT). Unbound roles
share the free Georgia/DejaVu fallback chain. The cache is thread-local because Pillow's
FreeTypeFont wraps one FT_Face whose glyph state is not thread-safe."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Literal, get_args

from PIL import ImageDraw, ImageFont

Role = Literal["body", "point", "area", "water", "title"]
Case = Literal["upper", "mixed"]
ROLES: tuple[Role, ...] = get_args(Role)

type Font = ImageFont.FreeTypeFont
type Fill = int | tuple[int, int, int, int]

DEFAULT_CHAIN = ("Georgia.ttf", "DejaVuSerif.ttf", "DejaVuSans.ttf")
_CASES: dict[str, Case] = {"upper": "upper", "mixed": "mixed"}
_CACHE_MAX = 256
_NORM_PROBE_PX = 100


class _ThreadCache(threading.local):
    def __init__(self) -> None:
        self.fonts: dict[tuple[str, int], Font] = {}


_local = _ThreadCache()


def clear_cache() -> None:
    _local.fonts.clear()


def role_face(role: str) -> str:
    """The operator's binding for `role`, else sheet-wide TECOPA_FONT, else the free chain."""
    if role not in ROLES:
        raise ValueError(f"unknown type role {role!r}; expected one of {ROLES}")
    return os.environ.get(f"TECOPA_FONT_{role.upper()}") or os.environ.get("TECOPA_FONT") or ""


def role_case(role: Role) -> Case:
    """Casing for the caps register: 'upper' for the free chain, 'mixed' for small-caps faces."""
    value = (os.environ.get(f"TECOPA_FONT_{role.upper()}_CASE") or "upper").lower()
    if value not in _CASES:
        raise ValueError(
            f"TECOPA_FONT_{role.upper()}_CASE must be 'upper' or 'mixed', got {value!r}")
    return _CASES[value]


def _load(override: str, size: int) -> Font:
    for name in filter(None, (override, *DEFAULT_CHAIN)):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    default = ImageFont.load_default(size)
    assert isinstance(default, ImageFont.FreeTypeFont), "Pillow was built without FreeType"
    return default


def font_at(face: str, size: int) -> Font:
    """A font for `(face, size)` from this thread's cache."""
    cache = _local.fonts
    key = (face, size)
    loaded = cache.get(key)
    if loaded is None:
        if len(cache) >= _CACHE_MAX:
            cache.clear()
        loaded = cache[key] = _load(face, size)
    return loaded


def font(size: int, role: Role = "body") -> Font:
    """The face for `role` at `size` px, reading env bindings on every call."""
    return font_at(role_face(role), size)


def size_scale(role: Role, *, caps: bool) -> float:
    """Perceived-size correction for a bound face against the default chain's cap- or x-height."""
    bound = role_face(role)
    if not bound:
        return 1.0
    probe = "H" if caps else "x"

    def metric(face: str) -> float:
        _, top, _, bottom = font_at(face, _NORM_PROBE_PX).getbbox(probe)
        return max(1.0, bottom - top)

    return min(1.4, max(0.7, metric("") / metric(bound)))


@dataclass(frozen=True, slots=True)
class Tracked:
    """A font with fixed per-glyph letterspacing and optional halo stroke, in pixels."""
    face: Font
    tracking: float = 0.0
    stroke: int = 0

    def width(self, text: str) -> int:
        if not text:
            return 0
        return round(sum(map(self.face.getlength, text)) + self.tracking * (len(text) - 1))

    def draw(self, target: ImageDraw.ImageDraw, xy: tuple[float, float],
             text: str, fill: Fill) -> None:
        x, y = xy
        for ch in text:
            target.text((x, y), ch, fill=fill, font=self.face,
                        stroke_width=self.stroke, stroke_fill=fill)
            x += self.face.getlength(ch) + self.tracking
