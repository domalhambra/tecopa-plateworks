# app/photospot.py
"""Find a customer photo's ground spot on the order's plate: GPS first (even off-plate),
else its UTC time on the nearest track within PHOTO_TIME_TOLERANCE_S, else None."""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from app.geo import RegionGeo, lonlat_to_crs
from app.ingest import Track
from app.photos import PhotoMeta

PHOTO_TIME_TOLERANCE_S = 600


@dataclass(frozen=True, slots=True)
class Spot:
    x: float
    y: float
    source: Literal["gps", "time"]


def _time_on_track(track: Track, t: float) -> tuple[float, float, float] | None:
    if track.coords_t is None or len(track.coords_t) != len(track.coords):
        return None
    ts = np.asarray(track.coords_t, dtype=float)
    keep = np.isfinite(ts)
    if not keep.any():
        return None
    order = np.argsort(ts[keep], kind="stable")
    ts, xy = ts[keep][order], np.asarray(track.coords, dtype=float)[keep][order]
    gap = max(0.0, float(ts[0] - t), float(t - ts[-1]))
    return (gap, float(np.interp(t, ts, xy[:, 0])), float(np.interp(t, ts, xy[:, 1])))


def spot_for(meta: PhotoMeta, tracks: Sequence[Track], region: RegionGeo) -> Spot | None:
    if meta.lonlat is not None:
        x, y = lonlat_to_crs(region, *meta.lonlat)
        if math.isfinite(x) and math.isfinite(y):
            return Spot(float(x), float(y), "gps")
    if meta.taken_utc is None or not math.isfinite(meta.taken_utc):
        return None
    hits = [h for tr in tracks if (h := _time_on_track(tr, float(meta.taken_utc))) is not None]
    best = min(hits, key=lambda h: h[0], default=None)
    return Spot(best[1], best[2], "time") if best and best[0] <= PHOTO_TIME_TOLERANCE_S else None


def in_frame(spot: Spot, frame: tuple[float, float, float, float]) -> bool:
    x0, y0, x1, y1 = frame
    return x0 <= spot.x <= x1 and y0 <= spot.y <= y1
