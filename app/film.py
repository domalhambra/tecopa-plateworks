# app/film.py
"""A poster as a film: its pacing, its size limit, and its bytes (app/timelapse.py paints)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

from app import timelapse
from app.delivery import SRGB_PROFILE, Record, with_record
from app.spec import CompositionSpec, SpecError, finite_number

MAX_PIXELS = 600_000_000        # over all the frames: a 40-frame 4K film is about 330 MP
MAX_DPI = 600                   # the sharpest screen

type Twin = Literal["webp", "mp4"]
TWINS: dict[str, Twin] = {"webp": "webp", "mp4": "mp4"}
type Motion = Literal["diurnal", "seasonal", "auto"]
MOTIONS: dict[str, Motion] = {"diurnal": "diurnal", "seasonal": "seasonal", "auto": "auto"}


@dataclass(frozen=True, slots=True)
class Pacing:
    max_frames: int = timelapse.DEFAULT_MAX_FRAMES
    step_ms: int = timelapse.DEFAULT_STEP_MS
    hold_ms: int = timelapse.DEFAULT_HOLD_MS
    leader_ms: int = timelapse.DEFAULT_LEADER_MS

    def check(self) -> None:
        for name, value in asdict(self).items():
            lo, hi = _bounds(name)
            if not lo <= value <= hi:
                unit = "" if name == "max_frames" else " ms"
                raise SpecError(f"{name} must be between {lo} and {hi}{unit}")


def _bounds(name: str) -> tuple[int, int]:
    return timelapse.FRAMES_BOUNDS if name == "max_frames" else timelapse.DURATION_MS_BOUNDS


@dataclass(frozen=True, slots=True)
class MovingSun:
    """The light follows the hike, so the ground is painted again for each frame."""
    motion: Motion
    track_times: list[Any]
    anchor: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Archive:
    """An animated PNG with the poster's record. `default_image` puts the finished poster
    first, for a place that shows only one frame. A film made before v1.11 does not."""
    record: Record | None
    default_image: bool = True
    ext: Literal["png"] = "png"


@dataclass(frozen=True, slots=True)
class Share:
    """A small film to post. It never carries a record."""
    ext: Twin
    sun: MovingSun | None = None


def frame_count(spec: CompositionSpec, dpi: float, pacing: Pacing) -> int:
    """How many frames the film has. SpecError when they are too much to paint."""
    frames = len(timelapse.frame_plan(spec, pacing.max_frames))
    w, h = spec.pixel_size(dpi)
    if frames * w * h > MAX_PIXELS:
        raise SpecError(f"this film is {frames * w * h / 1e6:.0f} MP across {frames} "
                        f"frames, over the {MAX_PIXELS // 1_000_000} MP "
                        f"ceiling — choose fewer frames or a smaller target")
    return frames


def from_record(block: Mapping[str, Any], spec: CompositionSpec) -> tuple[Pacing, float, bool]:
    """(pacing, dpi, default image) from a file's own animation block. Anyone can write that
    block, so a value out of bounds is brought inside them, and a wrong one is the default."""
    def bounded(name: str, default: int) -> int:
        lo, hi = _bounds(name)
        value = block.get(name)
        return min(max(int(value) if finite_number(value) else default, lo), hi)

    dpi = block.get("dpi")
    return (Pacing(**{name: bounded(name, value) for name, value in asdict(Pacing()).items()}),
            float(dpi) if finite_number(dpi) and 0 < dpi <= MAX_DPI else spec.final_dpi(),
            block.get("default_image") is True)


def animation(dpi: float, pacing: Pacing, *, default_image: bool) -> dict[str, Any]:
    """The block that `from_record` reads."""
    block: dict[str, Any] = timelapse.animation_meta(
        dpi=dpi, default_image=default_image, **asdict(pacing))
    return block


def make(spec: CompositionSpec, dpi: float, pacing: Pacing, out: Archive | Share,
         region_dir: str) -> bytes:
    spec, _ = with_record(spec, dpi, None)
    pace = asdict(pacing)
    frames = pace.pop("max_frames")
    match out:
        case Share(_, MovingSun(motion, track_times, anchor)):
            film = timelapse.journey_light_frames(spec, track_times, anchor, dpi=dpi,
                                                  region_dir=region_dir, motion=motion,
                                                  n_frames=frames)
        case _:
            film = timelapse.render_frames(spec, dpi=dpi, region_dir=region_dir,
                                           plan=timelapse.frame_plan(spec, frames))
    match out:
        case Share("webp"):
            made: bytes = timelapse.encode_webp(film, icc_profile=SRGB_PROFILE, **pace)
        case Share():
            made = timelapse.encode_mp4(film, **pace)
        case Archive(record, default_image):
            block = animation(dpi, pacing, default_image=default_image)
            made = timelapse.encode_apng(
                film, manifest=record.manifest(spec, block) if record else None,
                icc_profile=SRGB_PROFILE, default_image=default_image, **pace)
    return made
