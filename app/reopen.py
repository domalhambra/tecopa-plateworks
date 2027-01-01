# app/reopen.py
"""Reopen a self-describing Tecopa Plateworks poster: inspect its manifest, check its
plate against this server, and turn it back into a spec or a live session. No FastAPI."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, Literal

import numpy as np

from app import panels as panel_geo
from app import provenance, session, wallpaper
from app.geo import RegionGeo, crs_to_overview_px
from app.ingest import Track
from app.regions import Region
from app.spec import EDITION_MAX, FINAL_DPI, TITLE_MAX_CHARS, CompositionSpec, SpecError, year_span

log = logging.getLogger("tecopa.api")

REPRINT_MAX_BYTES = 96 * 1024 * 1024    # a 300-dpi PNG is tens of MB; cap the upload
INSPECT_ENGINE_MAX_CHARS = 64           # the longest engine name so far has 17
INSPECT_REGION_ID_MAX_CHARS = 255       # a region id is a folder name
INSPECT_VERSION_MAX = 999_999
INSPECT_SIZE_MAX_IN = 1e6
INSPECT_MAX_DEPTH = 8                   # a source, an ancestor, a pacing block: flat records

_PACK_RE = re.compile(r"[0-9a-f]{12}")
_NO_MANIFEST_MSG = (
    "This file carries no Tecopa Plateworks manifest — it can't be reprinted. "
    "Only PNG finals exported with reprint data embedded are self-describing."
)
_NOT_IN_THE_REPLY = ("pack_version", "labels", "biome", "dry_lakes")
# /api/proof form restore: spec fields grouped by form scalar type, plus the 7 that rename.
_FORM_GROUPS: tuple[tuple[Callable[[Any], Any], tuple[str, ...]], ...] = (
    (float, ("print_w_in", "print_h_in", "track_width_pt", "track_halo", "marker_diameter_in",
             "marker_ring", "furniture_scale", "terrain_depth", "shadow_strength", "soft_light",
             "haze_strength", "water_depth", "golden_strength", "profile_height_in", "bleed_in",
             "panel_gap_in")),
    (bool, ("contours", "compass", "biome", "labels", "dry_lakes", "profile", "track_weave")),
    (str, ("photo_frame_style", "light_mode", "track_color_by", "label_place", "output_kind")),
    (int, ("panels",)),
)
_FORM_RENAME = {
    "print_w_in": "print_w", "print_h_in": "print_h", "marker_diameter_in": "marker_size_in",
    "photo_frame_style": "photo_style", "output_kind": "output", "bleed_in": "bleed",
    "panel_gap_in": "panel_gap",
}
_PREFILL_TOP = (
    "print_w_in", "print_h_in", "panels", "panel_gap_in", "contours", "compass", "biome", "labels",
)
_PREFILL_STYLE = {
    "track_width_pt": "width", "track_halo": "halo", "marker_diameter_in": "marker",
    "marker_ring": "ring", "photo_frame_style": "photoStyle", "furniture_scale": "furniture",
    "terrain_depth": "terrain", "shadow_strength": "shadow", "soft_light": "softLight",
    "haze_strength": "haze", "water_depth": "waterDepth", "dry_lakes": "dryLakes",
    "light_mode": "lightMode", "sun_azimuth_deg": "sunAzimuth", "sun_altitude_deg": "sunAltitude",
    "golden_strength": "golden", "profile": "profile", "profile_height_in": "profileHeight",
    "bleed_in": "bleed", "track_color_by": "trackColorBy", "label_place": "labelPlace",
    "track_weave": "trackWeave",
}

PlateVerdict = Literal["verified", "unverifiable", "mismatch"]


class PlateNotReadyError(Exception):
    """The named plate's DEM is missing or drifts from region.json (HTTP 503)."""

    def __init__(self, region: Region, report: dict[str, Any]) -> None:
        super().__init__(region.id)
        self.region, self.report = region, report


@dataclass(frozen=True, slots=True)
class NoPlate:
    """This server has no plate of that name."""


@dataclass(frozen=True, slots=True)
class Plate:
    """The plate is here. `version` is this server's, None for a hand-built one."""
    region: Region
    version: str | None
    verdict: PlateVerdict


@dataclass(frozen=True, slots=True)
class EditionRecord:
    sources: tuple[dict[str, Any], ...] = ()
    edition: int = 1
    lineage: tuple[dict[str, Any], ...] = ()


def finite_number(v: object, limit: float = sys.float_info.max) -> bool:
    """True for a finite int or float within [-limit, limit] (rejects bool, NaN, inf, huge int)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) <= limit


def _int_in(v: object, lo: int, hi: int) -> int | None:
    return v if type(v) is int and lo <= v <= hi else None


def _text(v: object, max_chars: int) -> str | None:
    """UTF-8-encodable string of at most max_chars, else None. JSON can hold lone surrogates."""
    if type(v) is not str or len(v) > max_chars:
        return None
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return v


def _depth_ok(v: object, depth: int = INSPECT_MAX_DEPTH) -> bool:
    items = v.values() if type(v) is dict else v if type(v) is list else None
    return items is None or (depth > 0 and all(_depth_ok(x, depth - 1) for x in items))


def _plain_of[T](v: object, kind: type[T], default: T) -> T:
    """v when it is a `kind` of plain UTF-8 JSON within INSPECT_MAX_DEPTH, else `default`."""
    if type(v) is not kind or not _depth_ok(v):
        return default
    try:
        json.dumps(v, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError, RecursionError, OverflowError):
        return default
    return v


def _pack_version(manifest: Mapping[str, Any]) -> str | None:
    """12-lowercase-hex pack_version from manifest.region_pack, else None."""
    rp = manifest.get("region_pack")
    pv = rp.get("pack_version") if isinstance(rp, dict) else None
    return pv if isinstance(pv, str) and _PACK_RE.fullmatch(pv) else None


def _parse_panel(raw: object, panels: int) -> dict[str, int] | None:
    if panels > 1 and isinstance(raw, dict) and _int_in(raw.get("of"), panels, panels):
        index = _int_in(raw.get("index"), 1, panels)
        return {"index": index, "of": panels} if index is not None else None
    return None


def _list_len(v: object) -> int:
    return len(v) if type(v) is list else 0


@dataclass(frozen=True, slots=True)
class InspectedManifest:
    """An untrusted manifest parsed once into bounded, JSON-safe fields (builds no spec)."""
    manifest_version: int | None
    engine: str | None
    region_id: str | None
    sources: list[Any]
    print_size_in: list[int | float | None]
    panels: int
    panel_gap_in: float
    panel: dict[str, int] | None
    title: str
    tracks: int
    hotspots: int
    edition: int
    lineage: list[Any]
    animation: dict[str, Any] | None
    pack_version: str | None
    labels: bool
    biome: bool
    dry_lakes: bool

    @classmethod
    def parse(cls, manifest: Mapping[str, Any]) -> InspectedManifest:
        sd: Mapping[str, Any] = manifest["spec"] if isinstance(manifest.get("spec"), dict) else {}
        w, h = sd.get("print_w_in"), sd.get("print_h_in")
        size: list[int | float | None] = (
            [w, h] if finite_number(w, INSPECT_SIZE_MAX_IN)
            and finite_number(h, INSPECT_SIZE_MAX_IN) else [None, None])
        panels = _int_in(sd.get("panels"), 2, 3) or 1
        raw_gap = sd.get("panel_gap_in")
        gap = (float(raw_gap) if panels > 1 and finite_number(raw_gap, INSPECT_SIZE_MAX_IN)
               and raw_gap in panel_geo.GAPS_IN else 0.0)
        raw_title = sd.get("title_text")
        title = (_text(raw_title[:TITLE_MAX_CHARS], TITLE_MAX_CHARS)
                 if type(raw_title) is str else None) or ""
        return cls(
            manifest_version=_int_in(manifest.get("manifest_version"), 0, INSPECT_VERSION_MAX),
            engine=_text(manifest.get("engine"), INSPECT_ENGINE_MAX_CHARS),
            region_id=_text(sd.get("region_id") or manifest.get("region_id"),
                            INSPECT_REGION_ID_MAX_CHARS),
            sources=_plain_of(manifest.get("sources"), list, []),
            print_size_in=size, panels=panels, panel_gap_in=gap,
            panel=_parse_panel(manifest.get("panel"), panels), title=title,
            tracks=_list_len(sd.get("tracks")), hotspots=_list_len(sd.get("hotspots")),
            edition=_int_in(manifest.get("edition", sd.get("edition")), 1, EDITION_MAX) or 1,
            lineage=_plain_of(manifest.get("lineage"), list, []),
            animation=_plain_of(manifest.get("animation"), dict, None),
            pack_version=_pack_version(manifest),
            labels=bool(sd.get("labels", False)), biome=bool(sd.get("biome", False)),
            dry_lakes=bool(sd.get("dry_lakes", False)),
        )

    def reply(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)
                if f.name not in _NOT_IN_THE_REPLY}


def extract_manifest(data: bytes) -> dict[str, Any]:
    """Read the embedded manifest from uploaded poster bytes, enforcing the size cap."""
    if len(data) > REPRINT_MAX_BYTES:
        raise SpecError("File exceeds the size limit")
    manifest: dict[str, Any] | None = provenance.extract(data)
    if manifest is None:
        raise SpecError(_NO_MANIFEST_MSG)
    return manifest


def load_spec(data: bytes) -> tuple[dict[str, Any], CompositionSpec]:
    """Extract and validate an untrusted poster's spec through provenance.spec_from_manifest."""
    manifest = extract_manifest(data)
    spec: CompositionSpec = provenance.spec_from_manifest(manifest)
    return manifest, spec


def find_plate(target: CompositionSpec | InspectedManifest, file_version: str | None,
               regions: Mapping[str, Region]) -> NoPlate | Plate:
    """The plate a poster names, and whether it is the one the poster was painted on."""
    region = regions.get(target.region_id or "")
    if region is None:
        return NoPlate()
    block = provenance.region_pack_block(
        region.dir, labels=target.labels, biome=target.biome, dry_lakes=target.dry_lakes)
    version: str | None = block["pack_version"] if block else None
    if not (file_version and version):
        return Plate(region, version, "unverifiable")
    return Plate(region, version, "verified" if file_version == version else "mismatch")


def resolve_plate(spec: CompositionSpec, verb: Literal["reprint", "continue"],
                  manifest: Mapping[str, Any], regions: Mapping[str, Region],
                  *, allow_plate_mismatch: bool = False) -> Region:
    """The ready plate for `spec`, or SpecError or PlateNotReadyError. A rebuilt plate
    paints different terrain, so the person has to ask for it."""
    file_version = _pack_version(manifest)
    match find_plate(spec, file_version, regions):
        case NoPlate():
            done = {"reprint": "reprinted", "continue": "continued"}[verb]
            painted = f" It was painted on plate {file_version}." if file_version else ""
            raise SpecError(f"Region {spec.region_id!r} isn't built on this server, "
                            f"so this poster can't be {done} here.{painted}")
        case Plate(region, version, verdict):
            report = region.readiness()
            if not report.get("ready"):
                raise PlateNotReadyError(region, report)
            if verdict == "mismatch" and not allow_plate_mismatch:
                raise SpecError(
                    f"this poster was painted on the {spec.region_id} plate {file_version}; "
                    f"this server has {version}. The terrain has changed, so the {verb} "
                    f"will not match the original exactly. Resubmit with "
                    f"allow_plate_mismatch=true to {verb} it on the current plate, "
                    f"or install the original plate for an exact one.")
            if verdict == "mismatch":
                log.warning("event=plate.mismatch.overridden region=%s file=%s server=%s",
                            spec.region_id, file_version, version)
            return region


def inspect_manifest(manifest: Mapping[str, Any], regions: Mapping[str, Region]) -> dict[str, Any]:
    """Build the /api/reprint/inspect reply dict from an untrusted manifest (no spec built)."""
    parsed = InspectedManifest.parse(manifest)
    found = find_plate(parsed, parsed.pack_version, regions)
    here = found if isinstance(found, Plate) else None
    first = dict.fromkeys(("manifest_version", "engine", "region_id", "region_available"))
    return {**first, **parsed.reply(), "region_available": here is not None,
            "plate": here.verdict if here else "region_missing",
            "plate_file": parsed.pack_version, "plate_server": here.version if here else None}


def encode_inspect(reply: dict[str, Any]) -> bytes:
    """Encode an inspect reply to UTF-8 JSON, dropping free-form fields if encoding fails."""
    try:
        return json.dumps(reply, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError, OverflowError):
        log.warning("event=inspect.unencodable")
        safe: dict[str, Any] = {**reply, "sources": [], "lineage": [], "animation": None}
        return json.dumps(safe, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")


def crop_to_overview_px(geo: RegionGeo, crop: Sequence[float]) -> list[float]:
    """A CRS crop window -> ordered overview-px rect [x0, y0, x1, y1] (y flips north-up)."""
    px0, py0 = crs_to_overview_px(geo, crop[0], crop[3])
    px1, py1 = crs_to_overview_px(geo, crop[2], crop[1])
    return [min(px0, px1), min(py0, py1), max(px0, px1), max(py0, py1)]


def _track_hex(spec: CompositionSpec) -> str:
    r, g, b = (int(c) for c in spec.track_rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _wallpaper_device(spec: CompositionSpec) -> tuple[str | None, dict[str, Any] | None]:
    """(preset_id, custom_device) for a wallpaper spec, or (None, None) for a print."""
    if spec.output_kind != "wallpaper":
        return None, None
    pw = round(spec.print_w_in * spec.screen_ppi)
    ph = round(spec.print_h_in * spec.screen_ppi)
    match = next((p.id for p in wallpaper.PRESETS.values()
                  if spec.screen_ppi > 0 and p.px_w == pw and p.px_h == ph
                  and abs(p.ppi - spec.screen_ppi) < 1.0), None)
    return (str(match), None) if match else ("custom", {"px": [pw, ph], "ppi": spec.screen_ppi})


def proof_form(spec: CompositionSpec) -> dict[str, Any]:
    """The /api/proof form fields that rebuild `spec`, with every value a form scalar."""
    raw_title: object = spec.title_text
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    form: dict[str, Any] = {
        _FORM_RENAME.get(attr, attr): coerce(getattr(spec, attr))
        for coerce, attrs in _FORM_GROUPS for attr in attrs}
    form.update(title=title or "-", track_color=_track_hex(spec))
    if spec.light_mode == "journey":
        for key in ("sun_azimuth_deg", "sun_altitude_deg"):
            if (angle := getattr(spec, key)) is not None:
                form[key] = float(angle)
    preset, custom = _wallpaper_device(spec)
    if preset is not None:
        form["wallpaper_preset"] = preset
        if custom is not None:
            px_w, px_h = custom["px"]
            form.update(custom_px_w=px_w, custom_px_h=px_h, custom_ppi=float(custom["ppi"]))
    return form


def hotspots_px(region: Region, spots: Sequence[Mapping[str, Any]],
                *, is_order_photo: Callable[[Mapping[str, Any]], bool] | None = None,
                ) -> list[dict[str, Any]]:
    """The studio's overview-px view of a session's hotspots."""
    out: list[dict[str, Any]] = []
    for s in spots:
        h: dict[str, Any] = {
            "px": crs_to_overview_px(region.geo, s["x"], s["y"]),
            "weight": s.get("weight", 1), "label": s.get("label", ""),
            "icon": s.get("icon", ""), "photo": bool(s.get("photo"))}
        if is_order_photo and is_order_photo(s):
            h["order_photo"] = True
        out.append(h)
    return out


def _prefill(spec: CompositionSpec, record: EditionRecord) -> dict[str, Any]:
    preset, custom = _wallpaper_device(spec)
    style: dict[str, Any] = {key: getattr(spec, attr) for attr, key in _PREFILL_STYLE.items()}
    style["color"] = _track_hex(spec)
    return {
        "title": spec.title_text or "-",
        **{k: getattr(spec, k) for k in _PREFILL_TOP},
        "output": spec.output_kind, "wallpaper_preset": preset, "custom_device": custom,
        "edition": record.edition, "lineage": list(record.lineage), "style": style,
    }


def open_spec_session(spec: CompositionSpec, region: Region,
                      *, record: EditionRecord = EditionRecord(),
                      extra: session.SessionPatch | None = None) -> dict[str, Any]:
    """Create a live session from `spec` on `region` and return the studio restore payload."""
    raw_days = list(spec.track_days or ())
    days = (raw_days + [None] * len(spec.tracks))[:len(spec.tracks)]
    tracks = [Track(track_id=f"edition-{i}", coords=np.asarray(c, dtype=float), day=d)
              for i, (c, d) in enumerate(zip(spec.tracks, days, strict=True))]
    spots = [dict(s) for s in spec.hotspots
             if isinstance(s, dict) and finite_number(s.get("x")) and finite_number(s.get("y"))]
    data: session.NewSession = {
        "tracks": tracks, "hotspots": spots, "region_id": region.id,
        "sources": list(record.sources), "edition": record.edition, "lineage": list(record.lineage),
    }
    if extra:
        data.update(extra)
    sid = session.create(data)
    return {
        "session": sid, "region": region.id, "name": region.name,
        "overview": f"/regions/{region.id}/overview.png",
        "overview_size": region.cfg["overview_size"],
        "tracks": [[crs_to_overview_px(region.geo, x, y) for x, y in t.coords] for t in tracks],
        "track_days": raw_days, "hotspots": hotspots_px(region, spots),
        "starter_crop": crop_to_overview_px(region.geo, spec.crop),
        "recovered": False, "skipped_duplicates": [], "edition": record.edition,
        "files": [s.get("filename", "track.gpx") for s in record.sources],
        "year_span": year_span(spec.track_days),
        # Rebuilt tracks carry no timestamps, so live sun derivation is unavailable.
        "journey_light": {"available": False}, "final_dpi": FINAL_DPI,
        "prefill": _prefill(spec, record), "proof_form": proof_form(spec),
    }


def _dict_tuple(v: object) -> tuple[dict[str, Any], ...]:
    return tuple(item for item in v if isinstance(item, dict)) if isinstance(v, list) else ()


def continue_poster(data: bytes, regions: Mapping[str, Region],
                    *, allow_plate_mismatch: bool = False) -> dict[str, Any]:
    """Open a poster PNG for its next edition: validate, bump edition, extend lineage."""
    manifest, spec = load_spec(data)
    region = resolve_plate(spec, "continue", manifest, regions,
                           allow_plate_mismatch=allow_plate_mismatch)
    try:
        parent_edition = int(manifest.get("edition", 1))
    except (TypeError, ValueError):
        parent_edition = 1
    parent_edition = min(max(parent_edition, 1), EDITION_MAX)
    lineage = (*_dict_tuple(manifest.get("lineage")),
               {"sha256": hashlib.sha256(data).hexdigest(),
                "edition": parent_edition})[-provenance.LINEAGE_MAX:]
    record = EditionRecord(sources=_dict_tuple(manifest.get("sources")),
                           edition=min(parent_edition + 1, EDITION_MAX), lineage=lineage)
    resp = open_spec_session(spec, region, record=record)
    log.info("event=continue session=%s region=%s edition=%d tracks=%d hotspots=%d",
             resp["session"], region.id, record.edition, len(resp["tracks"]), len(resp["hotspots"]))
    return resp
