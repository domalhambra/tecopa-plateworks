# app/delivery.py
"""Finished files: what a final is called, what its record holds, and its bytes.

A PNG carries a record of its own spec, so the file can be opened and printed again. A share
copy and a PDF carry none."""
from __future__ import annotations

import io
import os
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image

from app import icc, provenance, render, terrain
from app import panels as panel_geo
from app.spec import FINAL_DPI, CompositionSpec, SpecError, year_span

type Manifest = dict[str, Any]
type Format = Literal["png", "pdf"]

FORMATS: dict[str, Format] = {"png": "png", "pdf": "pdf"}
MEDIA_TYPES = {".png": "image/png", ".pdf": "application/pdf", ".zip": "application/zip",
               ".webp": "image/webp", ".mp4": "video/mp4"}
SRGB_PROFILE = icc.srgb_profile()
ZIP_DATE = (1980, 1, 1, 0, 0, 0)            # one date, so the same set is the same bytes


@dataclass(frozen=True, slots=True)
class Record:
    """What a file's record holds beside its spec. No record is a share copy."""
    sources: list[dict[str, Any]]
    lineage: list[dict[str, Any]]
    plate: Manifest | None                  # which build of the terrain painted it

    def manifest(self, spec: CompositionSpec, animation: Manifest | None = None) -> Manifest:
        built: Manifest = provenance.build_manifest(
            spec, self.sources, self.lineage, animation=animation, region_pack=self.plate)
        return built


# ---- names ----

def stem(region_id: str) -> str:
    """tecopa_<plate>. The Tecopa plate's own id already says it."""
    return region_id if (region_id + "_").startswith("tecopa_") else f"tecopa_{region_id}"


def name(spec: CompositionSpec, kind: str = "", ext: str = "png") -> str:
    """A file's name, from the spec alone: the plate, the edition from the second on, and the
    years of its tracks."""
    edition = f"_edition-{spec.edition}" if spec.edition >= 2 else ""
    span = year_span(spec.track_days).replace("–", "-")
    return f"{stem(spec.region_id)}{edition}{span and '_' + span}{kind}.{ext}"


def final_name(spec: CompositionSpec, fmt: Format) -> str:
    """A set is a zip in both formats, so its format is in the name: a PDF must not replace
    the PNG of the same session."""
    if panel_geo.is_set(spec):
        return name(spec, "_panels" if fmt == "png" else f"_panels_{fmt}", "zip")
    return name(spec, ext=fmt)


def media_type(filename: str) -> str:
    return MEDIA_TYPES[os.path.splitext(filename)[1]]


def format_for(spec: CompositionSpec | None, asked: str) -> Format:
    """The format asked for. With no spec yet, only that there is such a format."""
    fmt = FORMATS.get((asked or "png").lower())
    if fmt is None:
        raise SpecError(f"format must be one of {sorted(FORMATS)}")
    if spec and spec.output_kind == "wallpaper" and fmt != "png":
        raise SpecError("wallpapers are PNG-only — PDF is a print deliverable")
    return fmt


def refuse_set(spec: CompositionSpec, what: str) -> None:
    if panel_geo.is_set(spec):
        raise SpecError(f"A set of panels has no {what}. Choose one sheet first.")


# ---- the record ----

def _panel_manifest(manifest: Manifest, index: int, count: int) -> Manifest:
    """The set's record and which panel this is, so any one panel can reprint the set."""
    return {**manifest, "panel": {"index": index, "of": count}}


def _opens(spec: CompositionSpec, manifest: Manifest) -> bool:
    """A plain reader can take the record back out of the file."""
    if panel_geo.is_set(spec):
        manifest = _panel_manifest(manifest, spec.panels, spec.panels)
    return bool(provenance.manifest_fits(manifest) and provenance.manifest_reads_back(manifest))


def with_record(spec: CompositionSpec, dpi: float, record: Record | None, *,
                animation: Manifest | None = None,
                what: str = "final") -> tuple[CompositionSpec, Manifest | None]:
    """The spec with its photos inside it, and its manifest. When the photos are too much for
    a record, each gets a share of the room, and the render paints those same photos, so the
    file and its reprint stay one picture. `what` is the word a refusal uses."""
    box = max(24, round(spec.photo_box_in * dpi))
    final: CompositionSpec = provenance.build_final_spec(spec, box)
    if record is None:
        return final, None
    manifest = record.manifest(final, animation)
    has_photo = any(isinstance(spot, dict) and spot.get("photo") for spot in final.hotspots)
    if not has_photo or _opens(final, manifest):
        return final, manifest
    parts: dict[str, Any] = {"region_pack": record.plate, "sources": record.sources,
                             "lineage": record.lineage, "animation": animation}
    if provenance.base_manifest_bytes(spec, **parts) > provenance.MAX_RECORD_MANIFEST_BYTES:
        raise SpecError(
            "This poster's tracks alone fill its 1 MB record, so its photos cannot ride in it: "
            f"make the {what} as a share copy (no record), or without the photos.")
    try:
        final, manifest, _ = provenance.build_record_manifest(spec, box, **parts)
    except provenance.RecordBudgetError:
        raise SpecError(
            "This poster's record cannot hold its photos within its 1 MB limit: remove some "
            f"photos, proof again, then make the {what}.") from None
    if not _opens(final, manifest):
        raise SpecError(
            "This poster's record would not reopen with plain PIL, so the "
            f"{what} was not made: remove some photos, proof again, then make it.")
    return final, manifest


# ---- bytes ----

def encode(img: Image.Image, fmt: Format, manifest: Manifest | None, dpi: float) -> bytes:
    out = io.BytesIO()
    if fmt == "pdf":        # Pillow's JPEG defaults fringe a gold line on pale paper
        img.save(out, "PDF", resolution=FINAL_DPI, quality=95, subsampling=0)
    else:
        img.save(out, "PNG", dpi=(dpi, dpi), icc_profile=SRGB_PROFILE,
                 pnginfo=provenance.manifest_pnginfo(manifest) if manifest else None)
    return out.getvalue()


def package(img: Image.Image, spec: CompositionSpec, fmt: Format, manifest: Manifest | None,
            dpi: float) -> bytes:
    """One file, or for a set a zip of one file for each panel."""
    if not panel_geo.is_set(spec):
        return encode(img, fmt, manifest, dpi)
    out, panels = io.BytesIO(), panel_geo.cut(img, spec, dpi)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for k, panel in enumerate(panels, 1):
            info = zipfile.ZipInfo(name(spec, f"_{k}of{len(panels)}", fmt), date_time=ZIP_DATE)
            info.create_system, info.external_attr = 3, 0o644 << 16
            own = _panel_manifest(manifest, k, len(panels)) if manifest else None
            z.writestr(info, encode(panel, fmt, own, dpi))
    return out.getvalue()


def final(spec: CompositionSpec, region_dir: str, fmt: Format, manifest: Manifest | None) -> bytes:
    dpi = spec.final_dpi()
    img = render.rasterize(spec, dpi=dpi, region_dir=region_dir)
    return package(img, spec, fmt, manifest, dpi)


def bundle(items: Sequence[tuple[CompositionSpec, str]], plate: terrain.Plate,
           record: Record | None) -> bytes:
    """A zip of one wallpaper for each (spec, file name). A device that cannot be painted is
    named in SKIPPED.txt, so it does not cost the others."""
    out, skipped = io.BytesIO(), []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for asked, filename in items:
            dpi = asked.final_dpi()
            spec, _ = with_record(asked, dpi, None)
            try:
                img = render.rasterize(spec, dpi=dpi, region_dir=plate.folder, cfg=plate.cfg,
                                       hydro=plate.hydro, labels=plate.labels)
            except SpecError as e:
                skipped.append(f"{filename}: {e}")
                continue
            z.writestr(filename, encode(img, "png", record.manifest(spec) if record else None, dpi))
        if skipped:
            z.writestr("SKIPPED.txt", "These devices could not be rendered for this region:\n"
                                      + "\n".join(skipped) + "\n")
    if len(skipped) == len(items):
        raise RuntimeError("no requested device could be rendered: " + "; ".join(skipped))
    return out.getvalue()
