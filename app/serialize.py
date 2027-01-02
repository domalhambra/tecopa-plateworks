# app/serialize.py
"""The spec and a track as plain JSON data, and the spec back again. float64 survives the
round trip exactly, so a reprint registers where the original did (invariant 5)."""
from __future__ import annotations

from dataclasses import fields
from typing import Any

import numpy as np

from app.ingest import Track
from app.spec import CompositionSpec

SPEC_FIELDS = frozenset(f.name for f in fields(CompositionSpec))


def track_to_json(t: Track) -> dict[str, Any]:
    """Every field the track has. A vertex with no time is null: JSON has no NaN."""
    given = {f.name: getattr(t, f.name) for f in fields(t) if getattr(t, f.name) is not None}
    if t.coords_t is not None:
        given["coords_t"] = [float(v) if np.isfinite(v) else None for v in t.coords_t]
    if t.lonlat is not None:
        given["lonlat"] = list(t.lonlat)
    return {**given, "coords": t.coords.tolist(), "day": t.day}


def spec_to_json(s: CompositionSpec) -> dict[str, Any]:
    return {**{name: getattr(s, name) for name in (f.name for f in fields(s))},
            "crop": list(s.crop), "tracks": [np.asarray(a, float).tolist() for a in s.tracks]}


def spec_from_json(d: dict[str, Any]) -> CompositionSpec:
    """Read-tolerant, for a file of any age (invariant 7): an unknown field is dropped and
    a missing one takes its default. An uploaded file is untrusted, so a `hotspots` or
    `track_days` that is not a list becomes empty here; validate() refuses the rest."""
    known = {k: v for k, v in d.items() if k in SPEC_FIELDS}
    known["crop"] = tuple(d["crop"])
    known["tracks"] = [np.asarray(a, float) for a in d["tracks"]]
    if "track_rgb" in d:
        known["track_rgb"] = tuple(d["track_rgb"])
    if not isinstance(d.get("hotspots"), list):
        known["hotspots"] = []
    if not isinstance(d.get("track_days"), list):
        known["track_days"] = None
    return CompositionSpec(**known)
