# app/marks.py
"""Which hotspots are real marks: places a person put on the poster on purpose.

A density spot (app.density.hotspots) sits at the centre of a busy cell: nobody stood
there on purpose, so it is not a mark.
Pure functions over hotspot dicts; nothing here reads a plate.
"""
from __future__ import annotations

# two waypoints this close (metres, in the plate's CRS) are the same waypoint arriving twice:
# a re-export, or two overlapping exports of one phone, carries last year's pins again.
WAYPOINT_SAME_M = 1.0


def is_mark(hs: dict) -> bool:
    """True for a waypoint (`mark: true`), a hotspot with a photo, or one with a
    non-empty label. A manifest from before `mark` existed needs no migration: its
    named and photo spots count, and its unnamed density spots do not."""
    if not isinstance(hs, dict):
        return False
    if hs.get("mark") is True or hs.get("photo"):
        return True
    label = hs.get("label")
    return isinstance(label, str) and bool(label.strip())


def within(a: dict, b: dict, metres: float) -> bool:
    """True when hotspots `a` and `b` are closer than `metres` (their x, y in metres)."""
    return ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5 < metres


def is_same_waypoint(w: dict, spots: list) -> bool:
    """True when some waypoint (`mark: true`) in `spots` is within WAYPOINT_SAME_M of `w`:
    `w` is that waypoint arriving a second time."""
    return any(s.get("mark") is True and within(w, s, WAYPOINT_SAME_M) for s in spots)
