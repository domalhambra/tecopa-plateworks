# app/photocaption.py
"""A photo's default caption from the plate's labels.json. Kind ranks copy
placenames.KINDS[kind].rank so this module stays free of the painters."""
from __future__ import annotations

import math
from typing import Any

CAPTION_RADIUS_M = 2000.0

_KIND_RANK: dict[str, int] = {
    "range": 100, "summit": 85, "lake": 66, "gap": 60, "flat": 52,
    "basin": 50, "valley": 44, "river": 40,
}


def nearest_name(x: float, y: float, labels: dict[str, Any] | None,
                 radius_m: float = CAPTION_RADIUS_M) -> str:
    """Nearest labels.json feature vertex within radius_m (inclusive), or ''."""
    hits: list[tuple[float, int, str]] = []
    for feat in (labels or {}).get("features") or ():
        name = str(feat.get("name") or "").strip()
        coords = feat.get("coords")
        if name and coords:
            d = min(math.hypot(px - x, py - y) for px, py in coords)
            if d <= radius_m:
                hits.append((d, -_KIND_RANK.get(str(feat.get("kind") or ""), 0), name))
    return min(hits, default=(0.0, 0, ""))[2]
