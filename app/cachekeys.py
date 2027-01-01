# app/cachekeys.py
"""The keys of the two proof caches (app/basecache.py): the painted ground and the route's ink.

A key is the whole spec MINUS the fields that cannot reach the layer. A field added later is
in the key until someone takes it out, so the worst case is a slow proof and never a stale
one. tests/test_base_cache.py and tests/test_ink_cache.py hold every name below to that."""
from __future__ import annotations

import hashlib
import json
import os

from app import serialize
from app.spec import CompositionSpec
from app.terrain import Plate

# Drawn over the ground and the route, or applied when the ink is laid down.
OFF_THE_ROUTE = (
    "marker_diameter_in", "marker_ring", "hotspots",
    "photo_frame_style", "photo_box_in", "photo_layout", "photo_band_side",
    "labels", "label_place", "title_text", "title_pt", "label_pt", "credit_text", "edition",
    "keyline", "compass", "furniture_scale", "profile", "profile_height_in",
    "panels", "panel_gap_in",
    "track_halo", "track_max_darken",
)
# The ground does not see the route either.
OFF_THE_GROUND = (
    *OFF_THE_ROUTE,
    "tracks", "track_days", "track_width_pt", "track_rgb", "track_color_by", "track_weave",
)


def _digest(*parts: object) -> str:
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _without(spec: CompositionSpec, names: tuple[str, ...]) -> dict[str, object]:
    fields: dict[str, object] = serialize.spec_to_json(spec)
    return {name: value for name, value in fields.items() if name not in names}


def _stamp(path: str) -> tuple[int, int] | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def plate_stamp(plate: Plate) -> list[tuple[int, int] | None]:
    """When each of the plate's files was written, and its size. Hashing the elevation would
    take longer than the render that the cache saves."""
    sidecars = (os.path.join(plate.folder, f"{name}.json") for name in ("hydro", "labels", "playa"))
    return [_stamp(path) for path in (plate.dem, plate.landcover, *sidecars)]


def ground(spec: CompositionSpec, dpi: float, plate: Plate) -> str:
    """`spec` is the one with its bleed. The settings are in the key because a caller can
    pass its own, such as another light."""
    return _digest(_without(spec, OFF_THE_GROUND), os.path.abspath(plate.folder), float(dpi),
                   plate.cfg, plate_stamp(plate))


def ink(spec: CompositionSpec, dpi: float, plate: Plate) -> str:
    """The halo's strength is applied later, but with no halo its layer is never built."""
    return _digest(_without(spec, OFF_THE_ROUTE), ground(spec, dpi, plate), spec.track_halo > 0)
