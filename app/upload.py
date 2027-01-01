# app/upload.py
"""Turn dropped track files into a session's tracks, markers and plate choice.

Pure logic over bytes, tracks, markers and plates; nothing here touches FastAPI or sessions.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict, cast

import numpy as np
from numpy.typing import NDArray

import region_prep
from app import density, ingest, provenance, regionbuild, solar
from app.ingest import Track
from app.regions import Region

type Payload = tuple[bytes, str | None]
type Source = dict[str, Any]
type Floats = NDArray[np.floating[Any]]


class Marker(TypedDict):
    x: float
    y: float
    weight: int
    label: NotRequired[str]
    icon: NotRequired[str]
    photo: NotRequired[str]
    mark: NotRequired[bool]


# Matches density.hotspots' min_spacing_m so "nearest" is unambiguous within one spacing.
ANNOTATION_CARRY_M = 6000.0
# A waypoint within this distance of an unnamed density spot replaces it.
WAYPOINT_DEDUP_M = 400.0
# Two waypoints closer than this are the same pin arriving twice from overlapping exports.
WAYPOINT_SAME_M = 1.0

_ANNOTATION_KEYS: tuple[Literal["label", "icon", "photo"], ...] = ("label", "icon", "photo")

@dataclass(frozen=True, slots=True)
class Matched:
    region: Region
    tracks: list[Track]
    dropped_points: int
    recovered: bool = False


@dataclass(frozen=True, slots=True)
class UnreadyPlate:
    region: Region


@dataclass(frozen=True, slots=True)
class NoPlate:
    status: Literal[400, 404, 422]
    detail: str


@dataclass(frozen=True, slots=True)
class Merged:
    region: Region
    tracks: list[Track]
    hotspots: list[Marker]
    sources: list[Source]
    recovered: bool
    changed: bool
    skipped_files: list[str]
    skipped_tracks: int
    dropped_points: int
    waypoints_left_out: int


type PlateChoice = Matched | UnreadyPlate | NoPlate
type UploadOutcome = Merged | UnreadyPlate | NoPlate


# ---- marks and waypoints ----

def is_mark(spot: Mapping[str, Any]) -> bool:
    """True for a waypoint, a photo spot, or a spot with a non-empty label."""
    label = spot.get("label")
    return bool(spot.get("mark") is True or spot.get("photo")
                or (isinstance(label, str) and label.strip()))


def _dist(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    return float(((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5)


def is_same_waypoint(w: Mapping[str, Any], spots: Sequence[Mapping[str, Any]]) -> bool:
    return any(s.get("mark") is True and _dist(w, s) < WAYPOINT_SAME_M for s in spots)


def _drop_density_near(spots: Sequence[Marker], marks: Sequence[Marker]) -> list[Marker]:
    return [s.copy() for s in spots
            if is_mark(s) or not any(_dist(s, m) < WAYPOINT_DEDUP_M for m in marks)]


def _annotated(spot: Marker) -> bool:
    return bool(spot.get("label") or spot.get("icon") or spot.get("photo"))


def carry_annotations(old_spots: Sequence[Marker], new_spots: Sequence[Marker]) -> list[Marker]:
    """Preserve operator annotations and waypoints across a hotspot recompute.

    Waypoints stay pinned verbatim and suppress density peaks within WAYPOINT_DEDUP_M.
    Annotated density spots transfer onto the nearest unannotated recomputed spot within
    ANNOTATION_CARRY_M, or stay verbatim if none qualifies."""
    old_marks: list[Marker] = []
    annotated: list[Marker] = []
    for old in old_spots:
        if old.get("mark") is True:
            old_marks.append(old.copy())
        elif _annotated(old):
            annotated.append(old)
    out = _drop_density_near(new_spots, old_marks)
    for old in annotated:
        best = min(out, key=lambda s, o=old: _dist(s, o)) if out else None  # type: ignore[misc]  # lambda default binds loop var
        if best is not None and _dist(best, old) <= ANNOTATION_CARRY_M and not _annotated(best):
            for key in _ANNOTATION_KEYS:
                if val := old.get(key):
                    best[key] = val
        else:
            out.append(old.copy())
    out.extend(old_marks)
    return out


def merge_waypoints(spots: Sequence[Marker], waypoints: Sequence[Marker]) -> list[Marker]:
    """Add waypoints to the marker layer, dropping duplicates within WAYPOINT_SAME_M
    and replacing unnamed density spots within WAYPOINT_DEDUP_M."""
    marks = [s for s in spots if s.get("mark") is True]
    added: list[Marker] = []
    for w in waypoints:
        if not is_same_waypoint(w, marks):
            added.append(w)
            marks.append(w)
    return _drop_density_near(spots, added) + added


# ---- parsing and bounds ----

def _try_parse[T, **P](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T | None:
    """None for a file that will not parse. One bad file must never sink the others."""
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001  # a stranger's file can fail the parsers in any way
        return None


def _parse_for(payloads: Sequence[Payload], region: Region) -> tuple[list[Track], int]:
    """Parse every payload for one plate, skipping unparseable files."""
    tracks: list[Track] = []
    dropped = 0
    for data, filename in payloads:
        stats: dict[str, int] = {}
        parsed = _try_parse(ingest.load_tracks, data, region.geo, filename=filename, stats=stats)
        if parsed is not None:
            tracks.extend(parsed)
            dropped += stats.get("dropped_points", 0)
    return tracks, dropped


def _scan_waypoints(payloads: Sequence[Payload], region: Region) -> tuple[list[Marker], int]:
    wpts: list[Marker] = []
    left_out = 0
    for data, filename in payloads:
        scan = _try_parse(ingest.scan_waypoints, data, region.geo, filename)
        if scan is not None:
            wpts.extend(cast(list[Marker], scan.spots))
            left_out += scan.over_cap
    return wpts, left_out


def _in_bounds_mask(coords: Floats, bounds: Sequence[float]) -> NDArray[np.bool_]:
    x0, y0, x1, y1 = bounds
    return (coords[:, 0] >= x0) & (coords[:, 0] <= x1) & (coords[:, 1] >= y0) & (coords[:, 1] <= y1)


def count_in_bounds(tracks: Sequence[Track], region: Region) -> int:
    bounds = region.cfg["bounds"]
    return sum(int(_in_bounds_mask(t.coords, bounds).sum()) for t in tracks)


def journeys_outside_plate(tracks: Sequence[Track], region: Region) -> int:
    """Tracks with any vertex outside the plate's bounds render truncated at the edge."""
    bounds = region.cfg["bounds"]
    return sum(int((~_in_bounds_mask(t.coords, bounds)).any()) for t in tracks)


def waypoints_off_plate(spots: Sequence[Marker], region: Region) -> int:
    """Waypoints outside the plate's bounds; kept on the session and counted."""
    x0, y0, x1, y1 = region.cfg["bounds"]
    return sum(1 for s in spots
               if s.get("mark") is True and not (x0 <= s["x"] <= x1 and y0 <= s["y"] <= y1))


# ---- plate choice ----

def _pick_best(payloads: Sequence[Payload], regions: Mapping[str, Region],
               *, recovered: bool = False) -> PlateChoice:
    best: tuple[Region, list[Track], int] | None = None
    best_n = 0
    for region in regions.values():
        tracks, dropped = _parse_for(payloads, region)
        n = count_in_bounds(tracks, region)
        if n > best_n:
            best, best_n = (region, tracks, dropped), n
    if best is None:
        return NoPlate(422, "Tracks don't fall within any available region")
    region, tracks, dropped = best
    if not region.readiness().get("ready"):
        return UnreadyPlate(region)
    return Matched(region, tracks, dropped, recovered=recovered)


def choose_plate(payloads: Sequence[Payload], regions: Mapping[str, Region],
                 *, session_region_id: str | None = None,
                 region_id: str | None = None) -> PlateChoice:
    """Resolve which plate an upload belongs to and parse its tracks for that plate."""
    target = session_region_id or region_id or (next(iter(regions)) if len(regions) == 1 else None)
    if target is None:
        return _pick_best(payloads, regions)
    region = regions.get(target)
    if region is None or not region.readiness().get("ready"):
        return (NoPlate(404, f"Unknown region {target!r}") if region is None
                else UnreadyPlate(region))
    tracks, dropped = _parse_for(payloads, region)
    recovering = session_region_id is None and bool(region_id)
    if count_in_bounds(tracks, region) > 0 or (not tracks and not recovering):
        return Matched(region, tracks, dropped)
    if recovering:
        return _pick_best(payloads, regions, recovered=True)
    msg = (f"Tracks don't fall within this session's region ({region.name})"
           if session_region_id is not None else "Tracks don't fall within any available region")
    return NoPlate(422, msg)


# ---- deduplication, merge and region planning ----

def track_key(track: Track) -> str:
    """Content hash of one recording: ISO day plus contiguous float64 coordinates."""
    coords = np.ascontiguousarray(track.coords, dtype=np.float64)
    return hashlib.sha256(str(track.day or "").encode() + b"|" + coords.tobytes()).hexdigest()


def _dedup[T](items: Sequence[T], seen: set[str],
              key: Callable[[T], str]) -> tuple[list[T], list[T]]:
    kept: list[T] = []
    skipped: list[T] = []
    for item in items:
        k = key(item)
        if k in seen:
            skipped.append(item)
        else:
            seen.add(k)
            kept.append(item)
    return kept, skipped


def ingest_upload(existing: Mapping[str, Any] | None, payloads: Sequence[Payload],
                  regions: Mapping[str, Region], *, region_id: str | None = None) -> UploadOutcome:
    """Deduplicate files, resolve the plate, and merge tracks and waypoints into one result."""
    prior = existing or {}
    prior_sources: Sequence[Source] = prior.get("sources", ())
    kept, dup_files = _dedup(payloads, {str(s.get("sha256", "")) for s in prior_sources},
                             lambda p: hashlib.sha256(p[0]).hexdigest())
    choice = choose_plate(kept, regions, session_region_id=prior.get("region_id"),
                          region_id=region_id)
    if not isinstance(choice, Matched):
        return choice
    old_tracks: list[Track] = list(prior.get("tracks", ()))
    new_tracks, dup_tracks = _dedup(choice.tracks, {track_key(t) for t in old_tracks}, track_key)
    tracks = old_tracks + new_tracks
    if not tracks:
        return NoPlate(400, "No usable tracks in file(s)")
    sources = list(prior_sources) + [provenance.source_entry(d, fn) for d, fn in kept]
    fresh: list[Marker] = density.hotspots(tracks, region_bounds=choice.region.cfg["bounds"])  # type: ignore[no-untyped-call]  # app.density is untyped legacy
    wpts, left_out = _scan_waypoints(kept, choice.region)
    spots = merge_waypoints(carry_annotations(prior.get("hotspots", ()), fresh), wpts)
    return Merged(choice.region, tracks, spots, sources, choice.recovered, bool(new_tracks),
                  [fn or "track.gpx" for _, fn in dup_files], len(dup_tracks),
                  choice.dropped_points, left_out)


def journey_light_meta(tracks: Sequence[Track]) -> dict[str, Any]:
    """Upload/continue response's journey_light block."""
    anchor = solar.track_anchor(tracks)
    if anchor is None:
        return {"available": False}
    return {"available": True, "date": anchor["days"][-1], "sun": solar.journey_sun(anchor)}


def plan_region(payloads: Sequence[Payload], existing_ids: Iterable[str],
                *, prep_ready: bool) -> dict[str, Any] | None:
    """Derive a padded bbox, UTM zone and build estimate from raw tracks, or None if empty."""
    ext = ingest.lonlat_extent(payloads)
    if ext["bbox"] is None:
        return None
    bbox = regionbuild.derive_bbox(*ext["bbox"])
    covered = regionbuild.bbox_covered(bbox)
    epsg = regionbuild.utm_epsg(bbox)
    resp: dict[str, Any] = {
        "us_covered": covered, "bbox": list(bbox), "epsg": epsg, "name_prefill": ext["name"],
        "id": regionbuild.unique_id(regionbuild.slugify(ext["name"]), existing_ids),
        "prep_ready": prep_ready,
    }
    if covered:
        plan = region_prep.plan_build(bbox, f"EPSG:{epsg}")  # type: ignore[no-untyped-call]  # region_prep is untyped legacy
        resp.update(resolution_m=plan["resolution_m"], grid=list(plan["grid"]),
                    grid_mpx=round(plan["grid_mpx"], 1), est_dem_mb=round(plan["est_dem_mb"], 1),
                    n_slices=plan["n_slices"], over_budget=plan["over_budget"])
    return resp
