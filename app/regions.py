# app/regions.py
"""The region registry: discover every built region under regions/ and expose it
to the app. region_prep.py already writes a self-describing region.json per region
(id, name, crs, bounds, overview); this turns that directory into a lookup so the
app is no longer pinned to one hardcoded region.

A Region bundles the three things the rest of the app needs together: the parsed
config, a RegionGeo for coordinate math, and the on-disk directory render reads
DEM/hydro from. Nothing here loads the DEM -- that stays a lazy read in render."""
from __future__ import annotations
import json, logging, os
from pyproj import Transformer
from app.geo import RegionGeo
from app.spec import MAX_UPSAMPLE

REGIONS_ROOT = "regions"
log = logging.getLogger("tecopa.api")

def _lonlat_bbox(crs: str, bounds: tuple) -> tuple:
    """Approximate lon/lat bounding box of a region from its CRS-metre bounds, by
    projecting the four corners back to EPSG:4326. Used to route an upload to the
    region whose ground it actually falls on (auto-detect)."""
    inv = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    xs = [bounds[0], bounds[2], bounds[2], bounds[0]]
    ys = [bounds[1], bounds[1], bounds[3], bounds[3]]
    lons, lats = inv.transform(xs, ys)
    return (min(lons), min(lats), max(lons), max(lats))

class Region:
    def __init__(self, rid: str, root: str = REGIONS_ROOT):
        self.id = rid
        self.dir = os.path.join(root, rid)
        with open(os.path.join(self.dir, "region.json")) as f:
            self.cfg = json.load(f)
        self.geo = RegionGeo(crs=self.cfg["crs"], bounds=tuple(self.cfg["bounds"]),
                             overview_size=tuple(self.cfg["overview_size"]))
        self.lonlat_bbox = _lonlat_bbox(self.cfg["crs"], self.cfg["bounds"])

    @property
    def name(self) -> str:
        return self.cfg.get("name", self.id)

    def meta(self) -> dict:
        """Lightweight metadata for the region-picker UI (no DEM, no geometry).

        `has_playa` is here so the studio can hide the Dry lakes toggle on a plate that
        carries no playa sidecar. Without it the toggle is a control that correctly does
        nothing, which is indistinguishable from a broken one. Cheap enough for the
        picker: one stat() per plate, no parse."""
        return {"id": self.id, "name": self.name,
                "bounds": list(self.cfg["bounds"]),
                "overview_size": list(self.cfg["overview_size"]),
                "native_resolution_m": self.cfg["native_resolution_m"],
                "max_upsample": MAX_UPSAMPLE,
                "overview": f"/regions/{self.id}/overview.png",
                "has_playa": os.path.exists(os.path.join(self.dir, "playa.json")),
                "lonlat_bbox": list(self.lonlat_bbox)}

    def readiness(self) -> dict:
        """Can this region actually render? The DEM must be present and its own bounds
        + CRS must match region.json -- the DEM's transform is the single source of
        truth, so a region.json whose bounds overhang the real DEM (red-team V1-1/V1-2:
        the fabricated-terrain root cause, and susanville shipping with no DEM at all)
        is caught here instead of surfacing as a 500 or a silently-wrong poster."""
        import rasterio
        dem = os.path.join(self.dir, self.cfg.get("dem_path", "dem.tif"))
        out = {"id": self.id, "dem_present": os.path.exists(dem)}
        if not out["dem_present"]:
            out["ready"] = False
            return out
        try:
            with rasterio.open(dem) as ds:
                b = ds.bounds
                cb = self.cfg["bounds"]
                # tolerance ~1.5 DEM pixels, so honest float rounding never trips it
                tol = max(abs(ds.transform.a), abs(ds.transform.e)) * 1.5
                drift = max(abs(b.left - cb[0]), abs(b.bottom - cb[1]),
                            abs(b.right - cb[2]), abs(b.top - cb[3]))
                crs_ok = ds.crs is not None and ds.crs.to_string() == self.cfg["crs"]
                out.update(bounds_drift_m=round(float(drift), 2),
                           bounds_match=bool(drift <= tol), crs_match=bool(crs_ok),
                           ready=bool(drift <= tol and crs_ok))
        except Exception as ex:
            out.update(ready=False, error=f"{type(ex).__name__}: {ex}")
        return out

def _not_ready(report: dict) -> str:
    """One humanized sentence per Region.readiness() failure. The prefix is a contract
    the studio's truth line and the tests both read; keep it."""
    rid = report.get("id", "?")
    fix = " Run scripts/verify_regions.py, then Repair an orphaned DEM in docs/changing-things.md."
    if not report.get("dem_present"):
        return f"Plate {rid} can't render: its DEM is missing on this machine.{fix}"
    if report.get("error"):
        return (f"Plate {rid} can't render: its DEM could not be opened "
                f"({report['error']}).{fix}")
    if not report.get("crs_match", True):
        return (f"Plate {rid} can't render: the DEM on disk is in a different CRS than "
                f"region.json, so it is not the DEM this plate was built with.{fix}")
    return (f"Plate {rid} can't render: the DEM on disk drifts "
            f"{report.get('bounds_drift_m', 0.0):.2f} m from region.json, so it is not "
            f"the DEM this plate was built with.{fix}")


class PlateNotReadyError(Exception):
    """The plate's elevation file is missing, or is not the one it was built with (HTTP 503).
    There is no override: such a plate paints the wrong ground."""


def ready(region: Region) -> Region:
    """`region`, when it can render. It reads one file header, so it runs on every request."""
    report = region.readiness()
    if not report.get("ready"):
        log.warning("event=plate.not_ready region=%s report=%s", region.id, report)
        raise PlateNotReadyError(_not_ready(report))
    return region


def discover(root: str = REGIONS_ROOT) -> dict:
    """Map region_id -> Region for every regions/<id>/region.json present."""
    out: dict[str, Region] = {}
    if not os.path.isdir(root):
        return out
    for rid in sorted(os.listdir(root)):
        if os.path.exists(os.path.join(root, rid, "region.json")):
            out[rid] = Region(rid, root)
    return out

# NOTE: an earlier lon/lat-based detect_region()/contains_lonlat() pair was removed
# as dead code (red-team): upload routing lives in app/upload.py, which counts
# points in CRS space against true bounds rather than an approximate lon/lat bbox.
