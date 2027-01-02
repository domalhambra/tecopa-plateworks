# app/compose.py
"""The studio's form and a session's tracks, made into a spec."""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import fields
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app import solar, wallpaper
from app.credit import credit_line
from app.geo import crop_px_to_crs_window
from app.ingest import Track
from app.regions import Region
from app.session import NewSession
from app.spec import CompositionSpec, SpecError

_SPEC_FIELDS = {field.name for field in fields(CompositionSpec)}
_SUN = {"sun_azimuth_deg", "sun_altitude_deg"}


class ProofForm(BaseModel):
    """What /api/proof takes. A field that has a spec field's name goes straight into the
    spec, and an alias is the name the studio sends. The checks are in spec.validate."""
    session_id: str
    x0: float
    y0: float
    x1: float
    y1: float
    print_w_in: float = Field(17.0, alias="print_w")
    print_h_in: float = Field(22.0, alias="print_h")
    title: str = ""
    contours: bool = False
    compass: bool = True
    biome: bool = False
    labels: bool = False
    track_width_pt: float = 2.6
    track_halo: float = 0.7
    track_color: str = ""
    marker_diameter_in: float = Field(0.24, alias="marker_size_in")
    marker_ring: float = 0.09
    photo_frame_style: str = Field("mat", alias="photo_style")
    furniture_scale: float = 1.0
    terrain_depth: float = 1.0
    shadow_strength: float = 0.5
    soft_light: float = 0.0
    haze_strength: float = 0.0
    water_depth: float = 0.0
    dry_lakes: bool = False
    light_mode: str = "archival"
    sun_hour: float | None = None
    sun_azimuth_deg: float | None = None
    sun_altitude_deg: float | None = None
    golden_strength: float = 0.7
    profile: bool = False
    profile_height_in: float = 0.9
    track_color_by: str = "none"
    label_place: str = "smart"
    track_weave: bool = True
    output: str = "print"
    wallpaper_preset: str = ""
    custom_px_w: int = 0
    custom_px_h: int = 0
    custom_ppi: float = 0.0
    bleed_in: float = Field(0.0, alias="bleed")
    panels: int = 1
    panel_gap_in: float = Field(0.0, alias="panel_gap")

    @model_validator(mode="before")
    @classmethod
    def _blank_is_default(cls, sent: dict[str, Any]) -> dict[str, Any]:
        """A form sends an empty field as "", and that means it was not filled in."""
        return {name: value for name, value in sent.items() if value != ""}

    @classmethod
    def names(cls) -> list[str]:
        """The names on the wire, in order."""
        return [field.alias or name for name, field in cls.model_fields.items()]


def form_of(spec: CompositionSpec) -> dict[str, Any]:
    """The form fields that go straight into a spec, as `spec` has them: what the studio sends
    to paint it again. Each value is the plain type the form takes."""
    return {field.alias or name: field.annotation(getattr(spec, name))
            for name, field in ProofForm.model_fields.items()
            if name in _SPEC_FIELDS - _SUN and field.annotation}


def _rgb(colour: str) -> tuple[int, ...]:
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}", colour):
        raise SpecError("track_color must be #rrggbb")
    return tuple(bytes.fromhex(colour.removeprefix("#")))


def _sun(form: ProofForm, tracks: Sequence[Track]) -> dict[str, float]:
    """The journey's sun: the angles a reopened file brought, or worked out from the times in
    the tracks. Only the angles go into the spec."""
    if form.sun_azimuth_deg is not None and form.sun_altitude_deg is not None:
        return {"sun_azimuth_deg": form.sun_azimuth_deg, "sun_altitude_deg": form.sun_altitude_deg}
    anchor = solar.track_anchor(tracks)
    if anchor is None:
        raise SpecError("Journey light needs timestamped tracks (a GPX with <time>). Upload a "
                        "recorded track, or switch the light back to Archival.")
    sun = solar.journey_sun(anchor, form.sun_hour)
    return {"sun_azimuth_deg": sun["azimuth_deg"], "sun_altitude_deg": sun["altitude_deg"]}


def spec_from(form: ProofForm, session: NewSession, region: Region) -> CompositionSpec:
    """The spec the form asks for, checked at the size its final will be. A print with no
    title takes the plate's name, and "-" asks for none. A wallpaper's sheet is its screen. An
    order's photo layout is the order's, whatever the form says."""
    if form.light_mode not in ("archival", "journey"):
        raise SpecError("light_mode must be 'archival' or 'journey'")
    if form.output not in ("print", "wallpaper"):
        raise SpecError("output must be 'print' or 'wallpaper'")
    title = form.title.strip() or region.name
    asked: dict[str, Any] = form.model_dump(include=_SPEC_FIELDS - _SUN)
    asked["title_text"] = "" if title == "-" else title
    if form.track_color.strip():
        asked["track_rgb"] = _rgb(form.track_color.strip())
    if form.light_mode == "journey":
        asked |= _sun(form, session["tracks"])
    if form.output == "wallpaper":
        asked |= wallpaper.find(form.wallpaper_preset, form.custom_px_w, form.custom_px_h,
                                form.custom_ppi).spec_fields()
    else:
        asked |= session.get("order_photo", {})
    tracks = session["tracks"]
    spec = CompositionSpec(
        region_id=region.id, crs=region.cfg["crs"],
        native_resolution_m=region.cfg["native_resolution_m"],
        crop=crop_px_to_crs_window(region.geo, form.x0, form.y0, form.x1, form.y1),
        tracks=[track.coords for track in tracks], track_days=[track.day for track in tracks],
        hotspots=session["hotspots"], seed=7, edition=session.get("edition", 1),
        credit_text=credit_line(region), **asked)
    spec.validate(spec.final_dpi())
    return spec
