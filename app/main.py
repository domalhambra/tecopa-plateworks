# app/main.py
"""The engine's HTTP face. A route reads a request, calls the module that does the work, and
answers. An error the engine raises becomes a status in one place, the table _STATUS."""
from __future__ import annotations

import hashlib
import inspect
import io
import json
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

import region_prep
from app import (
    basecache,
    blobs,
    compose,
    debug,
    delivery,
    film,
    jobs,
    logconfig,
    orderspec,
    orderstudio,
    provenance,
    regionbuild,
    regions,
    render,
    reopen,
    session,
    solar,
    terrain,
    timelapse,
    wallpaper,
)
from app import order as order_mod
from app import panels as panel_geo
from app import upload as track_upload
from app.geo import crs_to_overview_px, overview_px_to_crs, starter_crop
from app.spec import FINAL_DPI, CompositionSpec, SpecError

logconfig.setup_logging()
log = logging.getLogger("tecopa.api")

type Answer = dict[str, Any]
type Files = Annotated[list[UploadFile], File()]
type OneFile = Annotated[UploadFile, File()]
type Text = Annotated[str, Form()]
type Flag = Annotated[bool, Form()]
type Whole = Annotated[int, Form()]
type Number = Annotated[float, Form()]

# ---- settings ----

REGIONS_ROOT = os.environ.get("TECOPA_REGIONS", "regions")
REGIONS = regions.discover(REGIONS_ROOT)
UPLOADS_DIR = os.environ.get("TECOPA_UPLOADS", "uploads")
PREP_PYTHON = os.environ.get("TECOPA_PREP_PYTHON", ".venv-prep/bin/python")
PREP_SCRIPT = os.environ.get("TECOPA_PREP_SCRIPT", "region_prep.py")
LABELS_SCRIPT = os.environ.get("TECOPA_LABELS_SCRIPT", "scripts/build_labels.py")

PROOF_DPI = 96
REFINE_MAX_PIXELS = 40_000_000      # a few seconds of painting
REFINE_DPI_CAP = 200                # a print on a screen gains nothing past this

TRACK_FILE_MAX_BYTES = 64 * 1024 * 1024
TRACK_BATCH_MAX_BYTES = 256 * 1024 * 1024
PHOTO_MAX_BYTES = 20 * 1024 * 1024
PHOTO_MAX_PIXELS = 64_000_000       # a small file can declare an enormous picture
Image.MAX_IMAGE_PIXELS = 200_000_000
VALID_ICONS = {"", "dot", "peak", "camp", "water", "flag", "camera", "star"}

# How long finals, job records and uploaded photos are kept. 0 keeps them for good.
TTL_SECONDS = float(os.environ.get("TECOPA_TTL_SECONDS", "86400"))
BLOBS = blobs.LocalBlobs(os.environ.get("TECOPA_BLOBS", "blobs"), ttl_seconds=TTL_SECONDS)

# Three queues, so a build of several minutes never holds up a final, and a final never
# holds up the proof on screen. One final at a time: each peaks near 5 GB.
QUEUE: jobs.ThreadJobQueue[str] = jobs.ThreadJobQueue(
    TTL_SECONDS, int(os.environ.get("TECOPA_RENDER_CONCURRENCY", "1")))
BUILD_QUEUE: jobs.ThreadJobQueue[Answer] = jobs.ThreadJobQueue(TTL_SECONDS)
PROOF_QUEUE: jobs.ThreadJobQueue[str] = jobs.ThreadJobQueue(TTL_SECONDS)


def _cache(variable: str, default_mb: int) -> basecache.BaseCache:
    return basecache.BaseCache(int(float(os.environ.get(variable, default_mb)) * 1_000_000))


# The proof loop's two caches, the painted terrain and the inked route. A final renders
# at another dpi and never hits them. 0 MB turns one off.
BASE_CACHE = _cache("TECOPA_BASE_CACHE_MB", basecache.DEFAULT_MB)
INK_CACHE = _cache("TECOPA_INK_CACHE_MB", basecache.INK_DEFAULT_MB)
STARTED = time.time()

# No /docs, /redoc or /openapi.json: those pages load scripts and a font from the web, and
# the privacy page promises that the studio goes online only to build a plate.
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


# ---- errors ----

_STATUS: dict[type[Exception], int] = {
    SpecError: 422, orderstudio.PhotoChangeError: 422, regions.PlateNotReadyError: 503,
    order_mod.OrderError: 409, orderstudio.PhotoNotFound: 404,
}


def _answers(status: int) -> Callable[[Request, Exception], Awaitable[Response]]:
    async def answer(request: Request, error: Exception) -> Response:
        log.info("event=refused path=%s status=%d reason=%s", request.url.path, status, error)
        return JSONResponse({"detail": str(error)}, status_code=status)
    return answer


for _error, _status in _STATUS.items():
    app.add_exception_handler(_error, _answers(_status))


@contextmanager
def _reading(what: str) -> Iterator[None]:
    """A hand-edited order file can be wrong in any way: say so, and what to do."""
    try:
        yield
    except (order_mod.OrderError, orderstudio.PhotoChangeError):
        raise
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        raise order_mod.OrderError(f"{what} cannot be read ({type(e).__name__}: {e}). "
                                   f"Run Prepare, then open the order again.") from e


# ---- what most routes need first ----

def _session(session_id: str) -> session.NewSession:
    try:
        return session.get(session_id)
    except KeyError:
        raise HTTPException(404, "Unknown or expired session") from None


def _region(region_id: str) -> regions.Region:
    if region_id not in REGIONS:
        raise HTTPException(404, f"Unknown region {region_id!r}")
    return regions.ready(REGIONS[region_id])


def _approved(session_id: str) -> tuple[CompositionSpec, regions.Region, delivery.Record]:
    """The spec of the proof on screen, its plate, and what a file of it would record."""
    st = _session(session_id)
    spec = st.get("spec")
    if spec is None:
        raise HTTPException(400, "Approve a proof first")
    region = _region(st["region_id"])
    return spec, region, delivery.Record(st.get("sources", []), st.get("lineage", []),
                                         provenance.region_pack_for(region.dir, spec))


def _spot(st: session.NewSession, i: int) -> dict[str, Any]:
    """Marker `i`, to change. An order's own photo is changed in the Order panel."""
    spots = st["hotspots"]
    if not 0 <= i < len(spots):
        raise HTTPException(422, "marker index out of range")
    if orderstudio.owns_photo(st.get("order_dir"), spots[i]):
        raise HTTPException(409, "This marker is an order photo: edit it in the Order panel.")
    return spots[i]


def _keep_spots(session_id: str, st: session.NewSession) -> None:
    """Save the markers. The proof no longer shows them, so it has to be made again."""
    session.update(session_id, hotspots=st["hotspots"], spec=None)


# ---- plates ----

@app.get("/readyz")
async def readyz() -> Response:
    """Whether every plate has the elevation file it was built with."""
    report = [region.readiness() for region in REGIONS.values()]
    ok = bool(report) and all(plate["ready"] for plate in report)
    return JSONResponse({"ready": ok, "regions": report}, status_code=200 if ok else 503)


@app.get("/api/regions")
async def list_regions() -> list[Answer]:
    return [region.meta() for region in REGIONS.values()]


async def _read_tracks(files: list[UploadFile]) -> list[track_upload.Payload]:
    payloads: list[track_upload.Payload] = []
    total = 0
    for file in files:
        data = await file.read()
        total += len(data)
        if len(data) > TRACK_FILE_MAX_BYTES or total > TRACK_BATCH_MAX_BYTES:
            raise HTTPException(422, "Track upload exceeds the size limit")
        payloads.append((data, file.filename))
    return payloads


@app.post("/api/regions/plan")
async def region_plan(files: Files) -> Answer:
    """Where a new plate for these tracks would be, and what it would take to build."""
    plan = track_upload.plan_region(await _read_tracks(files), REGIONS.keys(),
                                    prep_ready=os.path.exists(PREP_PYTHON))
    if plan is None:
        raise HTTPException(422, "No track points found in the dropped files")
    log.info("event=region.plan covered=%s epsg=%s id=%s",
             plan["us_covered"], plan["epsg"], plan["id"])
    return plan


class RegionBuildRequest(BaseModel):
    id: str
    name: str
    bbox: list[float]
    epsg: int


def _check_build(req: RegionBuildRequest) -> None:
    """The plan came back from a browser, so every part of it is checked again."""
    if not re.fullmatch(r"[a-z0-9_]{1,64}", req.id):
        raise HTTPException(422, "Region id must be lowercase letters, digits, _")
    if len(req.bbox) != 4:
        raise HTTPException(422, "bbox must be [west, south, east, north]")
    if not regionbuild.bbox_covered(tuple(req.bbox)):
        raise HTTPException(422, "USGS 3DEP terrain covers the US only")
    if req.id in REGIONS:
        raise HTTPException(409, f"Region id '{req.id}' already exists")
    if not 32601 <= req.epsg <= 32660:
        raise HTTPException(
            422, "epsg must be a northern-hemisphere UTM zone (32601-32660)")
    if region_prep.plan_build(tuple(req.bbox), f"EPSG:{req.epsg}")["over_budget"]:
        raise HTTPException(
            422, "This area is too large to build from the app (corridor-scale grid). "
                 "Build it deliberately from the terminal: python region_prep.py ...")


@app.post("/api/regions/build")
async def region_build(req: RegionBuildRequest) -> Answer:
    _check_build(req)
    started: list[str] = []                 # the build can start before its job has an id

    def build() -> Answer:
        # every path is absolute and the work is in the order cache: the Mac app's bundle is
        # signed, and must never be written
        from app.orderprep import cache_env  # noqa: PLC0415  # it loads the build tools
        env, cache_dir = cache_env()
        root = os.path.abspath(REGIONS_ROOT)
        result = regionbuild.run_build(
            {"id": req.id, "name": req.name.strip()[:80] or req.id, "bbox": tuple(req.bbox),
             "epsg": req.epsg, "out_root": root},
            repo_root=os.getcwd(), regions_root=root, prep_python=os.path.abspath(PREP_PYTHON),
            prep_script=os.path.abspath(PREP_SCRIPT), labels_script=os.path.abspath(LABELS_SCRIPT),
            set_progress=lambda text: BUILD_QUEUE.set_progress("".join(started), text),
            env=env, cwd=cache_dir)
        found = regions.discover(REGIONS_ROOT)      # first: a bad plate must not empty the list
        REGIONS.clear()
        REGIONS.update(found)
        return {"region": req.id, "labels_note": result["labels_note"]}

    jid = BUILD_QUEUE.submit(build)
    started.append(jid)
    log.info("event=region.build.submit jid=%s id=%s", jid, req.id)
    return {"job": jid}


# ---- jobs ----

def _job[T](queue: jobs.ThreadJobQueue[T], jid: str) -> jobs.Job[T]:
    try:
        return queue.status(jid)
    except KeyError:
        raise HTTPException(404, "Unknown or expired job") from None


def _job_answer(job: jobs.Job[str], result_url: str) -> Answer:
    answer: Answer = {"state": job.state,
                      "error": job.error if isinstance(job, jobs.Failed) else None}
    return answer | {"result": result_url} if isinstance(job, jobs.Done) else answer


def _download(key: str) -> FileResponse:
    """A stored file. Its key ends in the name the download should have."""
    name = os.path.basename(key)
    return FileResponse(BLOBS.path(key), filename=name, media_type=delivery.media_type(name))


def _job_file(job: jobs.Job[str]) -> FileResponse:
    if not isinstance(job, jobs.Done):
        raise HTTPException(409, f"job is {job.state}")
    if not BLOBS.exists(job.result):
        raise HTTPException(404, "result expired")
    return _download(job.result)


def _store(key: str, make: Callable[..., bytes], *args: object) -> str:
    """Make a file and keep it. This is what runs on a queue."""
    BLOBS.put(key, make(*args))
    return key


@app.get("/api/regions/build/{jid}")
async def region_build_status(jid: str) -> Answer:
    job = _job(BUILD_QUEUE, jid)
    return {"state": job.state, "progress": BUILD_QUEUE.progress(jid),
            "error": job.error if isinstance(job, jobs.Failed) else None,
            "result": job.result if isinstance(job, jobs.Done) else None}


@app.get("/api/jobs/{jid}")
async def job_status(jid: str) -> Answer:
    return _job_answer(_job(QUEUE, jid), f"/api/jobs/{jid}/result")


@app.get("/api/jobs/{jid}/result")
async def job_result(jid: str) -> FileResponse:
    return _job_file(_job(QUEUE, jid))


# ---- tracks, markers and photos ----

def _sweep_uploads(ttl_seconds: float = TTL_SECONDS, root: str = UPLOADS_DIR) -> None:
    """Delete old photo folders, never one whose session is live. A folder's name is its
    session's id."""
    blobs.evict(Path(root), ttl_seconds, keep=session.has)


@app.post("/api/upload")
async def upload(files: Files, session_id: Annotated[str | None, Form()] = None,
                 region_id: Annotated[str | None, Form()] = None) -> Answer:
    """Start a session from track files, or add them to one."""
    _sweep_uploads()
    payloads = await _read_tracks(files)
    existing = session.get(session_id) if session_id and session.has(session_id) else None
    match track_upload.ingest_upload(existing, payloads, REGIONS, region_id=region_id):
        case track_upload.NoPlate(status, detail):
            raise HTTPException(status, detail)
        case track_upload.Merged() as m:
            region = m.region
    spots: list[dict[str, Any]] = [dict(spot) for spot in m.hotspots]
    if session_id and existing:
        sid = session_id
        session.update(sid, tracks=m.tracks, hotspots=spots, sources=m.sources)
        if m.changed:
            session.update(sid, spec=None)
    else:
        sid = session.create({"tracks": m.tracks, "hotspots": spots, "region_id": region.id,
                              "sources": m.sources})
    lines = [[crs_to_overview_px(region.geo, x, y) for x, y in t.coords] for t in m.tracks]
    log.info("event=upload session=%s region=%s tracks=%d hotspots=%d recovered=%s",
             sid, region.id, len(m.tracks), len(spots), m.recovered)
    return {"session": sid, "region": region.id, "name": region.name,
            "overview": f"/regions/{region.id}/overview.png",
            "overview_size": region.cfg["overview_size"], "tracks": lines,
            "track_days": [t.day for t in m.tracks],
            "hotspots": reopen.hotspots_px(region, spots),
            "starter_crop": list(starter_crop(
                region.geo, lines, 17, 22, native_resolution_m=region.cfg["native_resolution_m"])),
            "recovered": m.recovered, "skipped_duplicates": m.skipped_files,
            "skipped_duplicate_tracks": m.skipped_tracks, "dropped_points": m.dropped_points,
            "journeys_outside_plate": track_upload.journeys_outside_plate(m.tracks, region),
            "waypoints_left_out": m.waypoints_left_out,
            "waypoints_off_plate": track_upload.waypoints_off_plate(m.hotspots, region),
            "journey_light": track_upload.journey_light_meta(m.tracks), "final_dpi": FINAL_DPI}


@app.post("/api/markers")
async def set_markers(session_id: Text, markers: Text) -> Answer:
    """Set labels and icons, from a JSON list of {i, label, icon}. An entry that makes no
    sense, or that names an order's photo, is passed over."""
    st = _session(session_id)
    try:
        edits = json.loads(markers)
    except ValueError:
        raise HTTPException(422, "markers must be JSON") from None
    if not isinstance(edits, list):
        raise HTTPException(422, "markers must be a JSON list")
    spots = st["hotspots"]
    for edit in edits:
        i = edit.get("i") if isinstance(edit, dict) else None
        if (not isinstance(i, int) or not 0 <= i < len(spots)
                or orderstudio.owns_photo(st.get("order_dir"), spots[i])):
            continue
        if "label" in edit:
            spots[i]["label"] = str(edit["label"])[:60]
        if "icon" in edit:
            spots[i]["icon"] = str(edit["icon"]) if str(edit["icon"]) in VALID_ICONS else ""
    _keep_spots(session_id, st)
    return {"ok": True}


def _check_photo(data: bytes) -> None:
    if len(data) > PHOTO_MAX_BYTES:
        raise HTTPException(422, "photo exceeds the size limit")
    try:
        image = Image.open(io.BytesIO(data))        # the header only
        width, height = image.size
        image.verify()
    except Exception:  # noqa: BLE001  # a stranger's file can fail the decoder in any way
        raise HTTPException(422, "not a readable image") from None
    if width * height > PHOTO_MAX_PIXELS:
        raise HTTPException(422, "photo dimensions are too large")


@app.post("/api/photo")
async def set_photo(session_id: Text, i: Whole, file: OneFile) -> Answer:
    st = _session(session_id)
    spot = _spot(st, i)
    data = await file.read()
    _check_photo(data)
    path = Path(UPLOADS_DIR, session_id, f"{i}_{os.path.basename(file.filename or 'photo')}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    spot["photo"] = str(path)
    _keep_spots(session_id, st)
    return {"ok": True}


@app.post("/api/markers/move")
async def move_marker(session_id: Text, i: Whole, px: Number, py: Number) -> Answer:
    """Put a dragged marker down, inside the plate. The answer is where it landed."""
    st = _session(session_id)
    spot = _spot(st, i)
    if not (math.isfinite(px) and math.isfinite(py)):
        raise HTTPException(422, "marker position must be finite")
    region = _region(st["region_id"])
    west, south, east, north = region.cfg["bounds"]
    x, y = overview_px_to_crs(region.geo, px, py)
    spot["x"], spot["y"] = min(max(x, west), east), min(max(y, south), north)
    _keep_spots(session_id, st)
    landed_x, landed_y = crs_to_overview_px(region.geo, spot["x"], spot["y"])
    return {"ok": True, "px": landed_x, "py": landed_y}


# ---- proofs ----

def _proof_dpi(spec: CompositionSpec) -> float:
    """96 for a print. A wallpaper's proof is as much smaller than its final as a print's."""
    return spec.final_dpi() * PROOF_DPI / FINAL_DPI


def _refine_dpi(spec: CompositionSpec) -> float:
    area = (spec.print_w_in + 2 * spec.bleed_in) * (spec.print_h_in + 2 * spec.bleed_in)
    cap = REFINE_DPI_CAP if spec.output_kind == "print" else spec.final_dpi()
    return min(cap, (REFINE_MAX_PIXELS / area) ** 0.5, spec.final_dpi())


def _preview(spec: CompositionSpec, region: regions.Region, dpi: float) -> bytes:
    """The picture to judge on screen: the final's own, watermarked, each gap of a set in
    the wall tone, cut at the trim line."""
    img = render.rasterize(spec, dpi=dpi, region_dir=region.dir, watermark=True, cfg=region.cfg,
                           base_cache=BASE_CACHE, ink_cache=INK_CACHE)
    img = panel_geo.paint_gaps(img, spec, dpi)
    bleed, out = round(spec.bleed_in * dpi), io.BytesIO()
    img.crop((bleed, bleed, img.width - bleed, img.height - bleed)).save(out, "PNG")
    return out.getvalue()


@app.post("/api/proof")
async def proof(form: Annotated[compose.ProofForm, Form()]) -> Response:
    """Paint the picture the form describes. Only a proof that paints is kept as the one to
    approve."""
    st = _session(form.session_id)
    region = _region(st["region_id"])
    spec = compose.spec_from(form, st, region)
    start = time.time()
    png = _preview(spec, region, _proof_dpi(spec))
    session.update(form.session_id, spec=spec)
    log.info("event=proof session=%s region=%s kind=%s dpi=%.0f ms=%d", form.session_id,
             region.id, spec.output_kind, _proof_dpi(spec), (time.time() - start) * 1000)
    return Response(png, media_type="image/png")


@app.post("/api/proof/refine")
async def proof_refine(session_id: Text) -> Answer:
    """The same picture, sharper, as a job. `skip` means the proof is already close to the
    sharpest this output can be."""
    spec, region, _ = _approved(session_id)
    dpi = _refine_dpi(spec)
    if dpi <= _proof_dpi(spec) * 1.2:
        return {"skip": True, "dpi": _proof_dpi(spec)}
    jid = PROOF_QUEUE.submit(_store, f"{session_id}/proof_refine.png", _preview, spec, region, dpi)
    log.info("event=proof.refine.submit session=%s dpi=%.0f jid=%s", session_id, dpi, jid)
    return {"skip": False, "job": jid, "dpi": dpi}


@app.get("/api/proof/refine/{jid}")
async def proof_refine_status(jid: str) -> Answer:
    return _job_answer(_job(PROOF_QUEUE, jid), f"/api/proof/refine/{jid}/result")


@app.get("/api/proof/refine/{jid}/result")
async def proof_refine_result(jid: str) -> FileResponse:
    return _job_file(_job(PROOF_QUEUE, jid))


# ---- finals ----

def _final_work(session_id: str, asked: str, *, embed_spec: bool) -> tuple[Any, ...]:
    """What `_store` needs to make the final of the approved proof. The photos go in now, so
    the picture and the record hold the same ones."""
    delivery.format_for(None, asked)
    spec, region, record = _approved(session_id)
    fmt = delivery.format_for(spec, asked)
    spec, manifest = delivery.with_record(spec, spec.final_dpi(),
                                          record if embed_spec and fmt == "png" else None)
    key = f"{session_id}/{delivery.final_name(spec, fmt)}"
    return key, delivery.final, spec, region.dir, fmt, manifest


@app.post("/api/final")
async def final(session_id: Text, format: Text = "png", embed_spec: Flag = True) -> FileResponse:
    return _download(_store(*_final_work(session_id, format, embed_spec=embed_spec)))


@app.post("/api/final/submit")
async def final_submit(session_id: Text, format: Text = "png", embed_spec: Flag = True) -> Answer:
    return {"job": QUEUE.submit(_store, *_final_work(session_id, format, embed_spec=embed_spec))}


# ---- wallpapers and films ----

def _fit(spec: CompositionSpec, preset: wallpaper.Preset,
         region: regions.Region) -> CompositionSpec:
    """The approved picture on another screen. Nobody has proofed this frame, so its ground is
    checked here and not after the paint."""
    fitted = wallpaper.spec_for_preset(spec, preset, tuple(region.cfg["bounds"]))
    missing = terrain.off_dem(terrain.Plate(region.dir, region.cfg), fitted.crop)
    if missing > terrain.MAX_OFF_DEM:
        raise SpecError(f"the {preset.name} frame extends past the region's elevation data "
                        f"({missing * 100:.0f}% has no DEM coverage)")
    return fitted


def _area(crop: tuple[float, float, float, float]) -> float:
    return (crop[2] - crop[0]) * (crop[3] - crop[1])


@app.get("/api/wallpapers/presets")
async def wallpaper_presets() -> list[Answer]:
    return [preset.meta() for preset in wallpaper.PRESETS.values()]


@app.post("/api/wallpapers/submit")
async def wallpapers_submit(session_id: Text, presets: Text, embed_spec: Flag = True) -> Answer:
    """The approved picture on each screen named, in one zip. A screen the plate cannot fill is
    in `skipped` with the reason, and `crop_growth` says how much more ground a screen shows
    than the proof did."""
    spec, region, record = _approved(session_id)
    delivery.refuse_set(spec, "wallpaper bundle")
    names = list(dict.fromkeys(name.strip() for name in presets.split(",") if name.strip()))
    if not names:
        raise SpecError("presets must name at least one wallpaper preset")
    items: list[tuple[CompositionSpec, str]] = []
    skipped: list[Answer] = []
    fitted: list[Answer] = []
    for preset in map(wallpaper.find, names):
        try:
            own = _fit(spec, preset, region)
        except SpecError as e:
            skipped.append({"preset": preset.id, "reason": str(e)})
            continue
        fitted.append({"preset": preset.id,
                       "crop_growth": round(_area(own.crop) / _area(spec.crop), 2)})
        if embed_spec:
            try:
                own, _ = delivery.with_record(own, own.final_dpi(), record,
                                              what="wallpaper bundle")
            except SpecError as e:
                raise SpecError(f"{preset.name}: {e}") from None
        stem = delivery.stem(region.id)
        items.append((own, f"{stem}_{preset.id}_{preset.px_w}x{preset.px_h}.png"))
    if not items:
        raise SpecError("No requested device fits this region: "
                        + "; ".join(skip["reason"] for skip in skipped))
    jid = QUEUE.submit(_store, f"{session_id}/{delivery.name(spec, '_wallpapers', 'zip')}",
                       delivery.bundle, items, terrain.Plate(region.dir, region.cfg),
                       record if embed_spec else None)
    log.info("event=wallpapers.submit session=%s region=%s n=%d skipped=%d",
             session_id, region.id, len(items), len(skipped))
    return {"job": jid, "count": len(items), "skipped": skipped, "fitted": fitted}


def _film_sheet(spec: CompositionSpec, region: regions.Region, preset: str,
                dpi: float) -> tuple[CompositionSpec, float]:
    """What to film, and at what dpi: a screen at its own, or a print at a proof's."""
    if preset.strip():
        spec = _fit(spec, wallpaper.find(preset), region)
    if spec.output_kind == "wallpaper":
        return spec, spec.final_dpi()
    asked = dpi if math.isfinite(dpi) and dpi > 0 else float(PROOF_DPI)
    if asked > FINAL_DPI:
        raise SpecError(f"dpi must be between 1 and {FINAL_DPI}")
    return spec, asked


def _film_format(asked: str) -> Literal["apng"] | film.Twin:
    fmt = (asked or "apng").lower()
    if fmt == "apng":
        return "apng"
    if fmt not in film.TWINS:
        raise SpecError(f"format must be one of {sorted(['apng', *film.TWINS])}")
    if fmt == "mp4" and not timelapse.MP4_AVAILABLE:
        raise SpecError("MP4 export needs the share extra — "
                        "pip install -r requirements-share.txt")
    return film.TWINS[fmt]


def _moving_sun(motion: str, tracks: list[Any]) -> film.MovingSun | None:
    if motion == "none":
        return None
    if motion not in film.MOTIONS:
        raise SpecError("light_motion must be none, diurnal, seasonal, or auto")
    anchor = solar.track_anchor(tracks)
    if anchor is None:
        raise SpecError("A Journey Light film needs timestamped tracks (a GPX with <time>).")
    return film.MovingSun(film.MOTIONS[motion], [t.coords_t for t in tracks], anchor)


@app.post("/api/timelapse/submit")
async def timelapse_submit(  # noqa: PLR0913  # the form's own fields
        session_id: Text, max_frames: Whole = timelapse.DEFAULT_MAX_FRAMES,
        step_ms: Whole = timelapse.DEFAULT_STEP_MS, hold_ms: Whole = timelapse.DEFAULT_HOLD_MS,
        leader_ms: Whole = timelapse.DEFAULT_LEADER_MS, wallpaper_preset: Text = "",
        dpi: Number = 0.0, embed_spec: Flag = True, format: Text = "apng",
        light_motion: Text = "none") -> Answer:
    """The approved picture as a film: its journeys arrive in order, and the last frame is the
    poster. An APNG carries the poster's record. A WebP or an MP4 never does."""
    fmt = _film_format(format)
    if fmt == "apng" and light_motion in film.MOTIONS:
        raise SpecError("A Journey Light film (the sun travels with the hike) "
                        "is a share twin — choose the WebP or MP4 format.")
    spec, region, record = _approved(session_id)
    sun = _moving_sun(light_motion, _session(session_id)["tracks"])
    out = (film.Archive(record if embed_spec else None) if fmt == "apng"
           else film.Share(fmt, sun))
    delivery.refuse_set(spec, "film")
    pacing = film.Pacing(max_frames, step_ms, hold_ms, leader_ms)
    pacing.check()
    spec, dpi = _film_sheet(spec, region, wallpaper_preset, dpi)
    frames = film.frame_count(spec, dpi, pacing)
    if isinstance(out, film.Archive) and out.record:
        spec, _ = delivery.with_record(
            spec, dpi, out.record, what="film",
            animation=film.animation(dpi, pacing, default_image=True))
    jid = QUEUE.submit(_store, f"{session_id}/{delivery.name(spec, '_film', out.ext)}",
                       film.make, spec, dpi, pacing, out, region.dir)
    log.info("event=timelapse.submit session=%s region=%s frames=%d dpi=%.0f fmt=%s motion=%s",
             session_id, region.id, frames, dpi, out.ext, light_motion)
    return {"job": jid, "frames": frames}


# ---- a poster file, opened again ----

@app.post("/api/reprint/inspect")
async def reprint_inspect(file: OneFile) -> Response:
    """What a poster file says about itself. It builds no spec."""
    manifest = reopen.extract_manifest(await file.read())
    return Response(reopen.encode_inspect(reopen.inspect_manifest(manifest, REGIONS)),
                    media_type="application/json")


@app.post("/api/reprint")
async def reprint(file: OneFile, format: Text = "png", allow_plate_mismatch: Flag = False,
                  embed_spec: Flag = True) -> Response:
    """The poster again, at full size, from its file alone. A film is painted as a job."""
    delivery.format_for(None, format)
    data = await file.read()
    manifest, spec = reopen.load_spec(data)
    fmt = delivery.format_for(spec, format)
    region = reopen.resolve_plate(spec, "reprint", manifest, REGIONS,
                                  allow_plate_mismatch=allow_plate_mismatch)
    record = delivery.Record(manifest.get("sources", []), manifest.get("lineage", []),
                             provenance.region_pack_for(region.dir, spec)) if embed_spec else None
    block = manifest.get("animation")
    if isinstance(block, dict):
        delivery.refuse_set(spec, "film")
        if fmt != "png":
            raise SpecError("a time-lapse is PNG-only")
        pacing, dpi, default_image = film.from_record(block, spec)
        frames = film.frame_count(spec, dpi, pacing)
        key = f"reprint/{hashlib.sha256(data).hexdigest()[:16]}/{delivery.name(spec, '_film')}"
        jid = QUEUE.submit(_store, key, film.make, spec, dpi, pacing,
                           film.Archive(record, default_image), region.dir)
        log.info("event=reprint.timelapse region=%s frames=%d dpi=%.0f", region.id, frames, dpi)
        return JSONResponse({"job": jid, "frames": frames})
    start = time.time()
    try:
        out = delivery.final(spec, region.dir, fmt, record.manifest(spec) if record else None)
    except SpecError:
        raise
    except Exception:
        log.exception("event=reprint.render_error region=%s", region.id)
        raise SpecError("This poster's embedded recipe couldn't be rendered.") from None
    log.info("event=reprint region=%s fmt=%s embed=%s ms=%d",
             region.id, fmt, embed_spec, (time.time() - start) * 1000)
    name = delivery.final_name(spec, fmt)
    return Response(out, media_type=delivery.media_type(name),
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/continue")
async def continue_poster(file: OneFile, allow_plate_mismatch: Flag = False) -> Answer:
    """Open a poster file as a session, for its next edition."""
    return reopen.continue_poster(await file.read(), REGIONS,
                                  allow_plate_mismatch=allow_plate_mismatch)


# ---- orders in the studio (app/orderstudio.py) ----

def _order(st: session.NewSession) -> order_mod.Order:
    if not st.get("order_dir"):
        raise HTTPException(409, "This session was not opened from an order")
    return order_mod.load(st["order_dir"])


def _proofed_order(session_id: str) -> tuple[CompositionSpec, order_mod.Order]:
    st = _session(session_id)
    spec = st.get("spec")
    if not spec:
        raise HTTPException(409, "Render a proof first")
    return spec, _order(st)


@app.get("/api/orders")
async def orders_list() -> Any:
    return orderstudio.list_orders()


@app.post("/api/order/open")
async def order_open(folder: Text) -> Answer:
    """Open an order: its plate joins the others, and a session starts from the spec that
    Finish would print."""
    real = os.path.realpath(os.path.expanduser(folder))
    if (not orderstudio.under(real, order_mod.orders_root())
            or not os.path.isfile(os.path.join(real, "order.toml"))):
        raise HTTPException(404, "Not an order in the orders folder")
    with _reading("The order's saved spec or plate"):
        order = order_mod.load(real)
        state = order_mod.read_state(order)
        spec = orderspec.order_spec(order, state)
        plate_id = state["plate"]["id"]
        region = regions.Region(plate_id, os.path.dirname(orderspec.plate_dir(state)))
    REGIONS[plate_id] = region
    answer = reopen.open_spec_session(spec, region, extra={
        "order_dir": real, "order_view": spec, "order_photo": orderstudio.photo_fields(spec)})
    if not orderstudio.under(region.dir, REGIONS_ROOT):
        answer["overview"] = f"/api/order/plate/{plate_id}/overview.png"
    answer["hotspots"] = reopen.hotspots_px(
        region, session.get(answer["session"])["hotspots"],
        is_order_photo=lambda spot: orderstudio.owns_photo(real, spot))
    answer["order"] = {"folder": real, "title": order.title,
                       "approved": orderstudio.approval_ok(order, state),
                       "photo_view": orderstudio.photo_view(order, state, spec, _proof_dpi(spec))}
    return answer


@app.post("/api/order/photo")
async def order_photo(session_id: Text, file: Text = "", change: Text = "{}") -> Answer:
    """Change one of the order's photos (`file`), or with no file, move the band. `change` is a
    JSON object, and an empty one only answers. A change undoes the approval and the proof."""
    st = _session(session_id)
    order = _order(st)
    try:
        parsed = json.loads(change)
    except ValueError:
        raise HTTPException(422, "change must be JSON") from None
    region = _region(st["region_id"])
    view = st.get("spec") or st.get("order_view")
    with _reading("The order's photos"):
        out = orderstudio.edit_photo(order, file, parsed, view=view,
                                     dpi=_proof_dpi(view) if view else PROOF_DPI)

    def is_own(spot: object) -> bool:
        return orderstudio.owns_photo(order.dir, spot)

    spots = st["hotspots"]
    if out["edited"] or out["relaid"]:
        spots = ([spot for spot in spots if not is_own(spot)]
                 + [dict(spot) for spot in out["view"].hotspots if is_own(spot)])
        session.update(session_id, hotspots=spots, spec=None, order_view=out["view"],
                       order_photo=orderstudio.photo_fields(out["view"]))
    return {**{key: value for key, value in out.items() if key not in ("state", "view")},
            "hotspots": reopen.hotspots_px(region, spots, is_order_photo=is_own),
            "crop_px": reopen.crop_to_overview_px(region.geo, out["view"].crop)}


@app.get("/api/order/plate/{plate_id}/overview.png")
async def order_plate_overview(plate_id: str) -> FileResponse:
    """The overview of a plate in an order's folder, which /regions does not serve."""
    region = REGIONS.get(plate_id)
    path = os.path.join(region.dir, "overview.png") if region else ""
    if (not region or not orderstudio.under(region.dir, order_mod.orders_root())
            or not os.path.isfile(path)):
        raise HTTPException(404, "No such plate overview")
    return FileResponse(path, media_type="image/png")


@app.post("/api/order/save")
async def order_save(session_id: Text) -> Answer:
    """Make the proof's spec the order's, and write its proof files again."""
    spec, order = _proofed_order(session_id)
    out = orderstudio.save_spec(order, spec)
    answer = {"saved": True, "approved": orderstudio.approval_ok(order, out["state"]),
              "proof": out["proof"]}
    return answer | ({"proof_error": out["proof_error"]} if out["proof_error"] else {})


@app.post("/api/order/approve")
async def order_approve(session_id: Text) -> Answer:
    spec, order = _proofed_order(session_id)
    return {"approved": True, "at": orderstudio.approve(order, spec)["approval"]["at"]}


# ---- the debug routes and the studio's own files ----

# The fields of each route the `tecopa` tool sends a form to. They are read from the
# functions, so a renamed route breaks this line.
DEBUG_FORMS = {"proof": compose.ProofForm.names()} | {
    name: list(inspect.signature(route).parameters) for name, route in (
        ("final_submit", final_submit), ("wallpapers_submit", wallpapers_submit),
        ("timelapse_submit", timelapse_submit), ("reprint", reprint),
        ("continue", continue_poster))}
if debug.enabled():
    app.include_router(debug.build_router(
        queues={"render": QUEUE, "build": BUILD_QUEUE, "proof": PROOF_QUEUE},
        caches={"base": BASE_CACHE, "ink": INK_CACHE},
        started=STARTED, forms=DEBUG_FORMS, regions=REGIONS,
        proof_form=reopen.proof_form, crop_px=reopen.crop_to_overview_px))


class _StudioFiles(StaticFiles):
    """The studio, checked for changes on every load: the Mac app keeps its web cache when the
    app is updated."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


# "/" answers every path that nothing above it did, so these two stay last.
app.mount("/regions", StaticFiles(directory=REGIONS_ROOT), name="regions")
app.mount("/", _StudioFiles(directory=Path(__file__).resolve().parent / "static", html=True),
          name="static")
