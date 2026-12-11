"""
API Routes
"""

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Optional

# When false (default), human corrections are stored in the DB but never used
# to generate YOLO training data, preventing accidental model corruption.
_YOLO_RETRAIN_ENABLED = os.getenv("YOLO_RETRAIN_ENABLED", "false").lower() == "true"

from fastapi import APIRouter, UploadFile, File, HTTPException, BackgroundTasks
from fastapi.responses import FileResponse
from loguru import logger
from pydantic import BaseModel

from api.websocket import manager as ws_manager
from services.columns.pair_policy import HalfSnap
from services.columns.flags import FLAG_REVIEW_REQUIRED
from services.core.orchestrator import PipelineOrchestrator
from services.corrections_logger import CorrectionsLogger
from services.corrections.apply import apply_corrections, CorrectionError, TYPE_TO_ARRAY
from services.corrections.engine import interpret as interpret_correction
from services.job_store import JobStore
from services.revit_client import RevitClient
from services.storey_filename import OVERALL_SUFFIX, validate_batch
from utils.file_handler import save_storey_uploads, save_upload_file

# Concurrency limiter — prevents resource exhaustion from parallel pipeline runs
_MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT_JOBS", "3"))
_pipeline_semaphore = asyncio.Semaphore(_MAX_CONCURRENT)

router = APIRouter()

# Persistent SQLite-backed job store with LRU eviction
job_store = JobStore(db_path="data/jobs.db", max_jobs=100)

orchestrator      = PipelineOrchestrator()
revit_client      = RevitClient()
corrections_log   = CorrectionsLogger()


class ProcessRequest(BaseModel):
    project_name: Optional[str] = None


# ── Upload ─────────────────────────────────────────────────────────────────────


@router.post("/upload")
async def upload_floor_plan(files: list[UploadFile] = File(...)):
    """Accept a v5 storey batch and create a single processing job.

    Required: `<stem>-00.pdf` (overall plan). Optional: any number of
    `<stem>-NN.pdf` enlarged pages (N >= 1) that share the same stem.
    Enlarged pages are dimension fallbacks — the pipeline runs whatever
    is uploaded, falling back to -00 for any column the enlarged set
    doesn't cover.
    """
    filenames = [f.filename for f in files]
    try:
        storey_stem, suffix_map = validate_batch(filenames)
    except ValueError as e:
        raise HTTPException(400, str(e))

    job_id = str(uuid.uuid4())
    try:
        saved = await save_storey_uploads(files, job_id)
    except ValueError as e:
        raise HTTPException(400, str(e))

    overall_filename = suffix_map[0]
    # JSON dict keys must be strings; normalise here so `process` can read
    # them back without doing int/string lookups twice.
    suffix_map_str = {str(k): v for k, v in suffix_map.items()}
    job_store.put(job_id, {
        "status":           "uploaded",
        "progress":         0,
        "message":          "Storey batch uploaded",
        "filename":         overall_filename,
        "storey":           storey_stem,
        "suffix_filenames": suffix_map_str,
        "created_at":       time.time(),
    })
    logger.info(
        f"Storey upload: stem={storey_stem!r} files={list(suffix_map.values())} → job {job_id}"
    )
    return {
        "job_id":   job_id,
        "storey":   storey_stem,
        "files":    list(suffix_map.values()),
        "message":  "Storey batch uploaded successfully",
    }


# ── Process ────────────────────────────────────────────────────────────────────

@router.post("/process/{job_id}")
async def process_floor_plan(
    job_id: str,
    request: ProcessRequest,
    background_tasks: BackgroundTasks,
):
    """Start the v5 pipeline for an uploaded storey batch."""
    job = job_store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")

    suffix_map: dict = job.get("suffix_filenames") or {}
    if not suffix_map:
        raise HTTPException(404, "Storey batch metadata missing — re-upload required")

    job_dir = Path("data/uploads") / job_id
    overall_key = str(OVERALL_SUFFIX)
    try:
        overall_path = str(job_dir / suffix_map[overall_key])
    except KeyError as e:
        raise HTTPException(404, f"Missing overall plan in batch metadata: {e}")
    enlarged_paths = [
        str(job_dir / suffix_map[k])
        for k in sorted(suffix_map.keys(), key=int)
        if k != overall_key
    ]

    for p in [overall_path, *enlarged_paths]:
        if not Path(p).exists():
            raise HTTPException(404, f"Uploaded file not found on disk: {p}")

    job_store.update(job_id, {"status": "processing", "progress": 5, "message": "Pipeline starting…"})
    background_tasks.add_task(
        _run_pipeline_task, job_id, overall_path, enlarged_paths, request.project_name,
    )
    return {"job_id": job_id, "status": "processing", "message": "Processing started"}


async def _run_pipeline_task(
    job_id: str, file_path: str, enlarged_paths: list[str], project_name: Optional[str],
):
    """Background task — runs the full pipeline and pushes updates via WebSocket."""
    async with _pipeline_semaphore:
        await _run_pipeline_task_inner(job_id, file_path, enlarged_paths, project_name)


async def _run_pipeline_task_inner(
    job_id: str, file_path: str, enlarged_paths: list[str], project_name: Optional[str],
):
    """Actual pipeline work, guarded by the concurrency semaphore."""

    def on_progress(pct: int, msg: str):
        job_store.update(job_id, {"progress": pct, "message": msg})
        asyncio.ensure_future(ws_manager.send_progress(job_id, {
            "type":     "progress",
            "job_id":   job_id,
            "progress": pct,
            "message":  msg,
        }))

    job = job_store.get(job_id) or {}
    pdf_filename = job.get("filename", "")
    try:
        result = await orchestrator.run_pipeline(
            file_path,
            job_id,
            project_name or "Project",
            pdf_filename=pdf_filename,
            progress_callback=on_progress,
            enlarged_paths=enlarged_paths,
        )
        job_store.update(job_id, {"status": "completed", "progress": 100, "result": result})
        await ws_manager.send_progress(job_id, {
            "type":     "completed",
            "job_id":   job_id,
            "progress": 100,
            "message":  "Processing complete — your RVT and glTF files are ready.",
            "result":   result,
        })
    except Exception as e:
        logger.error(f"Pipeline failed for job {job_id}: {e}")
        job_store.update(job_id, {"status": "failed", "progress": -1, "error": str(e)})
        await ws_manager.send_progress(job_id, {
            "type":    "failed",
            "job_id":  job_id,
            "progress": -1,
            "message": f"Processing failed: {e}",
        })


# ── Status ─────────────────────────────────────────────────────────────────────

@router.get("/status/{job_id}")
async def get_status(job_id: str):
    job = job_store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


# ── Downloads ──────────────────────────────────────────────────────────────────

@router.get("/download/rvt/{job_id}")
async def download_rvt(job_id: str):
    job = _require_completed(job_id)
    rvt_path = job.get("result", {}).get("files", {}).get("rvt")
    if not rvt_path or not Path(rvt_path).exists():
        raise HTTPException(404, "RVT file not available — Revit server may have been unreachable")
    # no-store: each rebuild bumps the on-disk filename to _v{N}.rvt, but
    # the download URL stays /api/download/rvt/{job_id}; tell the browser
    # not to cache the response body or rebuilt RVTs may serve stale.
    return FileResponse(
        rvt_path,
        media_type="application/octet-stream",
        filename=Path(rvt_path).name,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/download/gltf/{job_id}")
async def download_gltf(job_id: str):
    job = _require_completed(job_id)
    gltf_path = job.get("result", {}).get("files", {}).get("gltf")
    if not gltf_path or not Path(gltf_path).exists():
        raise HTTPException(404, "glTF file not found")
    return FileResponse(gltf_path, media_type="model/gltf-binary", filename=f"{job_id}.glb")


# ── RVT upload & render ────────────────────────────────────────────────────────

@router.post("/upload-rvt")
async def upload_rvt(file: UploadFile = File(...), background_tasks: BackgroundTasks = None):
    """Upload an existing RVT file for Revit rendering."""
    if not file.filename.lower().endswith('.rvt'):
        raise HTTPException(400, "Only .rvt files are supported")

    job_id = str(uuid.uuid4())
    file_path = await save_upload_file(file, job_id)

    job_store.put(job_id, {
        "status":     "uploaded_rvt",
        "progress":   0,
        "message":    "RVT uploaded, rendering queued",
        "filename":   file.filename,
        "file_path":  str(file_path),
        "created_at": time.time(),
    })
    background_tasks.add_task(_run_rvt_render_task, job_id, str(file_path))
    return {"job_id": job_id, "message": "RVT uploaded and rendering started"}


async def _run_rvt_render_task(job_id: str, rvt_path: str):
    try:
        job_store.update(job_id, {"status": "rendering", "progress": 10})
        render_path = await revit_client.render_model(rvt_path, job_id)
        job_store.update(job_id, {
            "status": "completed",
            "progress": 100,
            "result": {"files": {"render": render_path, "rvt": rvt_path}},
        })
    except Exception as e:
        logger.error(f"RVT render failed for job {job_id}: {e}")
        job_store.update(job_id, {"status": "failed", "error": str(e)})


@router.get("/download/render/{job_id}")
async def download_render(job_id: str):
    job = job_store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    render_path = job.get("result", {}).get("files", {}).get("render")
    if not render_path or not Path(render_path).exists():
        raise HTTPException(404, "Render not found")
    return FileResponse(render_path, media_type="image/png")


@router.get("/download/render-source/{job_id}")
async def download_render_source(job_id: str):
    """Serve the SOURCE floor-plan raster (the rasterized PDF, `render.jpg`) for use
    as the web viewer's ground-plane texture — distinct from `/download/render`, which
    is the Revit-generated render. Downscaled (longest edge 4096 px) and cached; UVs are
    normalized, so the smaller image samples identically."""
    if not job_store.contains(job_id):
        raise HTTPException(404, "Job not found")
    src = Path(f"data/jobs/{job_id}/render.jpg")
    if not src.exists():
        raise HTTPException(404, "Source render not found")

    _MAX_EDGE = 4096
    cache = src.with_name("render_texture.jpg")
    try:
        if not cache.exists() or cache.stat().st_mtime < src.stat().st_mtime:
            from PIL import Image
            # These renders are our own (upstream secure_renderer already gates page
            # size); a floor-plan sheet is legitimately >89 MP, so lift PIL's
            # untrusted-image DoS guard instead of tripping its warning/error.
            Image.MAX_IMAGE_PIXELS = None
            with Image.open(src) as im:
                im = im.convert("RGB")
                scale = min(1.0, _MAX_EDGE / max(im.width, im.height))
                if scale < 1.0:
                    im = im.resize((round(im.width * scale), round(im.height * scale)))
                im.save(cache, "JPEG", quality=85)
    except Exception as e:
        logger.warning(f"Floor-plan texture downscale failed ({e}) — serving source render")
        return FileResponse(src, media_type="image/jpeg")
    return FileResponse(cache, media_type="image/jpeg")


# ── Chat model info ────────────────────────────────────────────────────────────

@router.get("/chat/models")
async def chat_models():
    """Return available chat AI backends and the current server default."""
    from chat_agent.agent import get_available_models
    return get_available_models()


# ── Human-in-the-loop correction ───────────────────────────────────────────────

_ALLOWED_ELEMENT_TYPES = {"walls", "doors", "windows", "columns", "floors", "ceilings"}
_BLOCKED_FIELDS        = {"id", "level", "top_level", "host_wall_id",
                           "location", "start_point", "end_point", "boundary_points"}

# Per-element-type PATCH schema — must mirror frontend/src/components/EditPanel.jsx
# FIELD_DEFS. Changing this list is a breaking change for the edit UI.
_PATCH_FIELD_SCHEMA: dict[str, set[str]] = {
    "walls":    {"thickness", "height", "material", "is_structural"},
    "columns":  {"width", "depth", "height", "shape", "material", "grid_offset", "pair_split", "half_snap"},
    "doors":    {"width", "height", "type_name"},
    "windows":  {"width", "height", "type_name"},
    "floors":   {"thickness"},
    "ceilings": {"thickness"},
}


@router.get("/model/{job_id}/recipe")
async def get_recipe(job_id: str):
    """Return the stored RevitTransaction recipe JSON for a completed job."""
    if not job_store.contains(job_id):
        raise HTTPException(404, "Job not found")
    tx = Path(f"data/models/rvt/{job_id}_transaction.json")
    if not tx.exists():
        raise HTTPException(404, "Recipe not found — pipeline may not have completed")
    with open(tx) as f:
        return json.load(f)


class RecipePatch(BaseModel):
    element_type:  str   # e.g. "walls", "columns"
    element_index: int   # 0-based index into the element array
    changes:       dict  # fields to update, e.g. {"thickness": 300}
    delete:        bool = False


def _find_grid_line_mm(grids: list[dict], axis: str, name: str) -> float | None:
    """Look up the mm position of the named V- or H-line in `recipe["grids"]`.
    Returns None when the line isn't present. Used by both grid_offset and
    pair_split apply helpers."""
    coord = "x" if axis == "V" else "y"
    for g in grids:
        if g.get("axis") == axis and g.get("name") == name:
            return float(g["start"][coord])
    return None


def _apply_pair_split(elem: dict, grids: list[dict]) -> None:
    """Recompute the column's Location from its `pair_split` payload.
    Offset is `(gap_mm + pair_extent)/2` along the pair axis — width for
    axis="x", depth for axis="y". `side="neg"/"pos"` is authored in
    image-down coords by the policy, so the sign inverts for axis="y"
    where the recipe is Revit-Y-up (otherwise a gap edit would push the
    column to the wrong side of the grid line — see the 490mm overlap bug).
    """
    ps = elem.get("pair_split") or {}
    axis  = ps.get("axis")
    side  = ps.get("side")
    label = ps.get("shared_line")
    gap   = float(ps.get("gap_mm", 0.0))
    pair_extent = float(elem.get("width" if axis == "x" else "depth") or 0.0)
    if not (axis and side and label) or pair_extent <= 0:
        return

    line_mm = _find_grid_line_mm(grids, "V" if axis == "x" else "H", label)
    if line_mm is None:
        return

    sign = (-1.0 if side == "neg" else 1.0) * (-1.0 if axis == "y" else 1.0)
    offset = gap / 2.0 + pair_extent / 2.0
    loc = elem.get("location") or {}
    z = loc.get("z", 0.0)
    if axis == "x":
        new_x, new_y = line_mm + sign * offset, loc.get("y", 0.0)
    else:
        new_x, new_y = loc.get("x", 0.0), line_mm + sign * offset
    elem["location"] = {"x": new_x, "y": new_y, "z": z}
    elem.setdefault("Parameters", {})["Location"] = {"X": new_x, "Y": new_y, "Z": z}


def _apply_half_snap(elem: dict, total_y_mm: float) -> None:
    """Recompute a one-half column's Location from its `half_snap` payload
    after the operator overrides `gap_mm`. Snap math lives on `HalfSnap`."""
    snap = HalfSnap.from_recipe_dict(elem["half_snap"])
    cx_id, cy_id = snap.derive_centre_mm()
    z = (elem.get("location") or {}).get("z", 0.0)
    new_x, new_y = cx_id, total_y_mm - cy_id
    elem["location"] = {"x": new_x, "y": new_y, "z": z}
    elem.setdefault("Parameters", {})["Location"] = {"X": new_x, "Y": new_y, "Z": z}


def _apply_grid_offset(elem: dict, grids: list[dict]) -> None:
    """Translate an off-grid column's `grid_offset` payload into an
    absolute `location` / `Parameters.Location`. Filters grids by their
    `axis` flag ("V" / "H") set by `_build_grid_commands` — robust to any
    future non-axis-aligned grid types. Sign convention: +x_offset = East
    (Revit +X), +y_offset = North (Revit +Y, project-north up).
    Silently no-ops if either named line isn't in the recipe.
    """
    go = elem.get("grid_offset") or {}
    x_name, y_name = go.get("x_line"), go.get("y_line")
    if not (x_name and y_name):
        return
    x_line_mm = _find_grid_line_mm(grids, "V", x_name)
    y_line_mm = _find_grid_line_mm(grids, "H", y_name)
    if x_line_mm is None or y_line_mm is None:
        return
    new_x = x_line_mm + float(go.get("x_offset_mm", 0.0))
    new_y = y_line_mm + float(go.get("y_offset_mm", 0.0))
    z = (elem.get("location") or {}).get("z", 0.0)
    elem["location"] = {"x": new_x, "y": new_y, "z": z}
    elem.setdefault("Parameters", {})["Location"] = {"X": new_x, "Y": new_y, "Z": z}


@router.patch("/model/{job_id}/recipe")
async def patch_recipe(job_id: str, patch: RecipePatch):
    """
    Apply a single-element correction to the on-disk recipe, then
    immediately re-export the glTF (fast path, no Revit call).
    """
    if not job_store.contains(job_id):
        raise HTTPException(404, "Job not found")
    if patch.element_type not in _ALLOWED_ELEMENT_TYPES:
        raise HTTPException(400, f"Unknown element_type: {patch.element_type!r}")

    # Schema validation — reject unknown / blocked fields up-front so the
    # frontend gets a clear error instead of silent drops.
    if not patch.delete:
        allowed = _PATCH_FIELD_SCHEMA.get(patch.element_type, set())
        unknown = [k for k in patch.changes if k not in allowed]
        blocked = [k for k in patch.changes if k in _BLOCKED_FIELDS]
        if unknown:
            raise HTTPException(
                400,
                f"Unknown field(s) for {patch.element_type}: {unknown}. "
                f"Allowed: {sorted(allowed)}",
            )
        if blocked:
            raise HTTPException(
                400,
                f"Protected field(s) cannot be patched: {blocked}",
            )

    tx = Path(f"data/models/rvt/{job_id}_transaction.json")
    if not tx.exists():
        raise HTTPException(404, "Recipe not found on disk")

    with open(tx) as f:
        recipe = json.load(f)

    elems = recipe.get(patch.element_type, [])
    if not (0 <= patch.element_index < len(elems)):
        raise HTTPException(400, f"element_index {patch.element_index} out of range "
                                  f"(type '{patch.element_type}' has {len(elems)} elements)")

    # Snapshot the element BEFORE mutation so the logger stores YOLO's original output
    original_element = dict(elems[patch.element_index])

    if patch.delete:
        elems.pop(patch.element_index)
    else:
        elem = elems[patch.element_index]
        for k, v in patch.changes.items():
            elem[k] = v
        # A user-initiated PATCH on a flagged column means a human has
        # reviewed it — clear the flag so the rebuilt glTF renders the
        # column grey and the frontend banner count decrements.
        if patch.element_type == "columns" and elem.get("flags"):
            elem["flags"] = [f for f in elem["flags"] if f != FLAG_REVIEW_REQUIRED]
            if not elem["flags"]:
                del elem["flags"]
        # Off-grid position edits — derive absolute Location from the
        # signed offset off the named V/H grid line, since `location`
        # itself is in _BLOCKED_FIELDS (the user can't PATCH it directly).
        if patch.element_type == "columns" and "grid_offset" in patch.changes:
            _apply_grid_offset(elem, recipe.get("grids", []))
        if patch.element_type == "columns" and "pair_split" in patch.changes:
            _apply_pair_split(elem, recipe.get("grids", []))
        if patch.element_type == "columns" and "half_snap" in patch.changes:
            total_y_mm = float(
                (recipe.get("metadata") or {}).get("total_y_mm", 0.0)
            )
            _apply_half_snap(elem, total_y_mm)

    recipe[patch.element_type] = elems
    with open(tx, "w") as f:
        json.dump(recipe, f)

    # Log correction for training flywheel only when explicitly enabled.
    # Default is disabled (YOLO_RETRAIN_ENABLED=false) to prevent the
    # YOLO model from being retrained on incorrect detections.
    if _YOLO_RETRAIN_ENABLED:
        corrections_log.log(
            job_id          = job_id,
            element_type    = patch.element_type,
            element_index   = patch.element_index,
            original_element= original_element,
            changes         = patch.changes,
            is_delete       = patch.delete,
        )

    try:
        await orchestrator.rebuild_gltf(job_id)
    except Exception as e:
        raise HTTPException(500, f"glTF rebuild failed: {e}")

    # Return the patched recipe so the frontend can update state without a
    # follow-up GET round-trip.
    return {
        "status":  "ok",
        "job_id":  job_id,
        "message": "Recipe patched and glTF rebuilt",
        "recipe":  recipe,
    }


class CorrectionRequest(BaseModel):
    actions: Optional[list[dict]] = None        # explicit structured edits (primary path)
    instruction: Optional[str] = None           # natural-language note (automated path)
    annotation: Optional[str] = None            # base64 PNG of the pen-annotated plan
    elements_plan: Optional[list[dict]] = None  # frontend plan positions, for mark->element matching


@router.post("/jobs/{job_id}/correct")
async def correct_model(job_id: str, req: CorrectionRequest):
    """Human-guided correction (auto-apply): apply explicit structured `actions`,
    or interpret an `instruction` + pen `annotation` via Gemini, then rebuild
    the glTF so the viewer reloads. Mirrors patch_recipe's load->mutate->rebuild
    path but handles add/delete/reclassify across element types."""
    if not job_store.contains(job_id):
        raise HTTPException(404, "Job not found")
    tx = Path(f"data/models/rvt/{job_id}_transaction.json")
    if not tx.exists():
        raise HTTPException(404, "Recipe not found on disk")
    with open(tx) as f:
        recipe = json.load(f)

    actions = req.actions
    if not actions:
        if not (req.instruction or req.annotation):
            raise HTTPException(
                400, "Provide `actions`, or an `instruction`/`annotation` to interpret")
        try:
            actions = await interpret_correction(
                recipe, req.instruction or "", req.annotation, req.elements_plan)
        except RuntimeError as e:
            raise HTTPException(503, f"Correction engine unavailable: {e}")
        if not actions:
            return {"status": "noop", "job_id": job_id, "applied": [], "recipe": recipe,
                    "message": "No change inferred from the instruction/annotation"}

    try:
        results = apply_corrections(recipe, actions)
    except CorrectionError as e:
        raise HTTPException(400, f"Correction failed: {e}")

    # Feed the training flywheel only when explicitly enabled (same guard as
    # patch_recipe) — a VLM correction is still a human-verified signal, but we
    # don't auto-retrain on it by default.
    if _YOLO_RETRAIN_ENABLED:
        for r in results:
            if r.get("snapshot") is not None:
                corrections_log.log(
                    job_id=job_id,
                    element_type=TYPE_TO_ARRAY.get(r["type"], r["type"]),
                    element_index=r["index"],
                    original_element=r["snapshot"],
                    changes={"op": r["op"], "summary": r["summary"]},
                    is_delete=(r["op"] == "delete"),
                )

    with open(tx, "w") as f:
        json.dump(recipe, f)
    try:
        await orchestrator.rebuild_gltf(job_id)
    except Exception as e:
        raise HTTPException(500, f"glTF rebuild failed: {e}")

    return {"status": "ok", "job_id": job_id,
            "message": f"Applied {len(results)} correction(s); glTF rebuilt",
            "applied": [r["summary"] for r in results],
            "recipe": recipe}


@router.post("/rebuild/{job_id}")
async def rebuild_rvt_endpoint(job_id: str, background_tasks: BackgroundTasks):
    """
    Send the (user-corrected) recipe to the Revit server and rebuild the RVT.
    Frontend polls /api/status/{job_id} for completion.
    """
    if not job_store.contains(job_id):
        raise HTTPException(404, "Job not found")
    job_store.update(job_id, {
        "status":   "rebuilding",
        "progress": 10,
        "message":  "Sending corrected model to Revit…",
    })
    background_tasks.add_task(_run_rebuild_task, job_id)
    return {"job_id": job_id, "status": "rebuilding"}


async def _run_rebuild_task(job_id: str):
    try:
        job = job_store.get(job_id) or {}
        pdf_filename = job.get("filename", "")
        rvt_path = await orchestrator.rebuild_rvt(job_id, pdf_filename)
        job_store.update(job_id, {
            "status":   "completed",
            "progress": 100,
            "message":  "Revit rebuild complete",
        })
        job_store.set_nested_value(job_id, "result", "files", "rvt", rvt_path)
        await ws_manager.send_progress(job_id, {
            "type":     "completed",
            "job_id":   job_id,
            "progress": 100,
            "message":  "Revit rebuild complete — corrected RVT ready.",
        })
    except Exception as e:
        logger.error(f"Rebuild failed for job {job_id}: {e}")
        job_store.update(job_id, {
            "status":   "completed",
            "progress": 100,
            "message":  f"Revit rebuild failed: {e}",
        })


# ── Agent build (P6: on-demand Claude agent BIM build) ─────────────────────────

@router.post("/agent-build/{job_id}")
async def agent_build_endpoint(job_id: str, background_tasks: BackgroundTasks):
    """
    Run the Claude MCP agent to build a Revit model from an existing completed job's
    recipe.  Useful for re-building without re-running the full pipeline.

    The agent uses the session API (step-by-step family loading and placement)
    rather than the batch build-model call.

    Frontend polls /api/status/{job_id} for progress.
    """
    if not job_store.contains(job_id):
        raise HTTPException(404, "Job not found")

    tx_path = Path(f"data/models/rvt/{job_id}_transaction.json")
    if not tx_path.exists():
        raise HTTPException(404, "Recipe not found — run the full pipeline first")

    job_store.update(job_id, {
        "status":   "agent_building",
        "progress": 5,
        "message":  "Claude agent starting Revit session…",
    })
    background_tasks.add_task(_run_agent_build_task, job_id, str(tx_path))
    return {"job_id": job_id, "status": "agent_building"}


async def _run_agent_build_task(job_id: str, transaction_path: str):
    """Background task: run RevitAgent on an existing transaction JSON."""
    def _on_progress(msg: str):
        job_store.update(job_id, {"message": f"Agent: {msg}"})

    try:
        from agents.revit_agent import RevitAgent
        with open(transaction_path) as f:
            recipe = json.load(f)

        agent  = RevitAgent()
        result = await agent.run(recipe, job_id, on_progress=_on_progress)

        if result["status"] == "done":
            job_store.update(job_id, {
                "status":   "completed",
                "progress": 100,
                "message":  f"Agent built {result['placed_count']} elements in {result['turns']} turns.",
            })
            job_store.set_nested_value(job_id, "result", "files", "rvt", result["rvt_path"])
            await ws_manager.send_progress(job_id, {
                "type":     "completed",
                "job_id":   job_id,
                "progress": 100,
                "message":  f"Agent build complete — {result['placed_count']} elements placed.",
            })
        else:
            raise RuntimeError(result.get("error", "Agent did not produce an RVT"))

    except Exception as e:
        logger.error(f"Agent build failed for job {job_id}: {e}")
        job_store.update(job_id, {
            "status":   "completed",
            "progress": 100,
            "message":  f"Agent build failed: {e}",
        })


# ── Corrections (training flywheel) ────────────────────────────────────────────

@router.get("/corrections/stats")
async def corrections_stats():
    """Return aggregate counts of user corrections by element type."""
    return corrections_log.stats()


@router.get("/corrections/defaults/{element_type}")
async def corrections_defaults(element_type: str):
    """
    Return the firm's most commonly corrected field values for an element type.

    The frontend uses this to show "firm default: 800 mm" hints next to form
    fields so engineers can apply historical corrections in one click.
    Returns {} when there is not enough correction history (< 2 samples).
    """
    return corrections_log.defaults(element_type)


@router.get("/corrections/export")
async def corrections_export(limit: int = 5000):
    """
    Return all logged corrections as JSON.

    Each record contains:
      - original_element: the YOLO/AI output before the user's edit
        (includes bbox, center, confidence — enough to crop the source PDF)
      - changes: the fields the user corrected
      - is_delete: true if the user deleted the element entirely

    Use this endpoint to build a YOLO fine-tuning dataset:
      for row in records:
          crop PDF at row['original_element']['bbox']
          label = row['changes'] or DELETE
    """
    return corrections_log.export(limit=limit)


@router.post("/corrections/yolo-export")
async def corrections_yolo_export(output_dir: str = "data/yolo_training"):
    """
    Generate YOLO-format training samples from all human corrections.
    Disabled by default — set YOLO_RETRAIN_ENABLED=true in .env to enable.
    """
    if not _YOLO_RETRAIN_ENABLED:
        raise HTTPException(
            403,
            "YOLO retraining is disabled. Set YOLO_RETRAIN_ENABLED=true in .env to enable. "
            "The current ml/weights/column-detect.pt is the authoritative model."
        )
    result = corrections_log.export_yolo_training_data(output_dir=output_dir)
    if "error" in result:
        raise HTTPException(500, result["error"])
    return result


# ── Project profile ────────────────────────────────────────────────────────────

_PROFILE_PATH = Path("data/project_profile.json")
_DEFAULT_PROFILE = {
    "building_type":             "commercial",
    "typical_wall_height_mm":    2800.0,
    "typical_wall_thickness_mm": 200.0,
    "typical_column_size_mm":    800.0,
    "floor_to_floor_height_mm":  3000.0,
    "typical_door_width_mm":     900.0,
    "typical_sill_height_mm":    900.0,
    # Revit commit confidence gate — warn user before sending a risky model.
    # gate_block_on_fallback_grid : block on fallback grid detection
    # gate_block_on_scanned_pdf   : block when PDF appears to be scanned
    # gate_low_conf_threshold     : fraction of low-confidence elements that triggers a warning
    "gate_block_on_fallback_grid": True,
    "gate_block_on_scanned_pdf":   True,
    "gate_low_conf_threshold":     0.30,
}


@router.get("/project_profile")
async def get_project_profile():
    """Return the saved project profile, or the system defaults if none saved."""
    if _PROFILE_PATH.exists():
        with open(_PROFILE_PATH) as f:
            return json.load(f)
    return _DEFAULT_PROFILE


class ProjectProfileModel(BaseModel):
    building_type:             str   = "commercial"
    typical_wall_height_mm:    float = 2800.0
    typical_wall_thickness_mm: float = 200.0
    typical_column_size_mm:    float = 800.0
    floor_to_floor_height_mm:  float = 3000.0
    typical_door_width_mm:     float = 900.0
    typical_sill_height_mm:    float = 900.0
    # Revit commit confidence gate
    gate_block_on_fallback_grid: bool  = True
    gate_block_on_scanned_pdf:   bool  = True
    gate_low_conf_threshold:     float = 0.30


@router.post("/project_profile")
async def set_project_profile(profile: ProjectProfileModel):
    """Save the project profile.  Applied as dimension defaults on next pipeline run."""
    _PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(_PROFILE_PATH, "w") as f:
        json.dump(profile.model_dump(), f, indent=2)
    logger.info(f"Project profile saved: {profile.model_dump()}")
    return {"status": "ok"}


# ── Revit family manifest ───────────────────────────────────────────────────────

@router.get("/revit/families")
async def get_revit_families():
    """
    Return available Revit families cached from the last successful build.
    Returns empty lists if no build has been completed yet.
    """
    families_path = Path(__file__).resolve().parents[2] / "data" / "revit_families.json"
    if families_path.exists():
        with open(families_path) as f:
            return json.load(f)
    return {"structural_columns": [], "wall_types": [], "door_families": [], "window_families": []}


# ── RFA family library index ────────────────────────────────────────────────────

@router.get("/revit/library")
async def get_family_library(category: Optional[str] = None, keyword: Optional[str] = None):
    """
    Return the RFA family library index (generated by scripts/scan_family_library.py).
    Optional: ?category=OST_StructuralColumns  ?keyword=concrete
    """
    index_path = Path("data/family_library/index.json")
    if not index_path.exists():
        return {
            "total": 0, "families": [],
            "message": "Library not indexed yet. Run: python scripts/scan_family_library.py",
        }

    with open(index_path) as f:
        index = json.load(f)

    families = index.get("families", [])

    if category:
        families = [f for f in families
                    if f.get("category", "").lower() == category.lower()]
    if keyword:
        kw = keyword.lower()
        families = [
            f for f in families
            if kw in f.get("family_name", "").lower()
            or any(kw in t for t in f.get("tags", []))
            or any(kw in (t.get("type_name") or "").lower() for t in f.get("types", []))
        ]

    return {"total": len(families), "indexed_at": index.get("indexed_at"), "families": families}


# ── Stateful Revit session (MCP agent step-by-step workflow) ────────────────────


class _PlaceRequest(BaseModel):
    family_name: str
    type_name:   str
    x_mm:        float
    y_mm:        float
    z_mm:        float = 0.0
    level:       str   = "Level 0"
    top_level:   Optional[str] = None
    parameters:  Optional[dict] = None


class _SetParamRequest(BaseModel):
    element_id:     str
    parameter_name: str
    value:          object
    value_type:     str = "mm"


@router.post("/revit/session/new")
async def revit_new_session():
    """Open a new Revit document from template. Returns session_id."""
    try:
        return await revit_client.new_session()
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


@router.post("/revit/session/{session_id}/load-family")
async def revit_load_family(session_id: str, body: dict):
    """Load an .rfa into an open session. Body: { rfa_path }."""
    try:
        rfa_path = body.get("rfa_path") or body.get("windows_rfa_path")
        if not rfa_path:
            raise HTTPException(400, "rfa_path is required")
        return await revit_client.load_family(session_id, rfa_path)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


@router.get("/revit/session/{session_id}/families")
async def revit_list_families(session_id: str):
    """List all loaded families in a session."""
    try:
        return await revit_client.list_families(session_id)
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


@router.post("/revit/session/{session_id}/place")
async def revit_place_instance(session_id: str, req: _PlaceRequest):
    """Place a single FamilyInstance in an open session."""
    try:
        return await revit_client.place_instance(
            session_id,
            req.family_name, req.type_name,
            req.x_mm, req.y_mm, req.z_mm,
            req.level, req.top_level, req.parameters,
        )
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


@router.post("/revit/session/{session_id}/set-param")
async def revit_set_param(session_id: str, req: _SetParamRequest):
    """Set a parameter on a placed element in a session."""
    try:
        return await revit_client.set_parameter(
            session_id, req.element_id,
            req.parameter_name, req.value, req.value_type,
        )
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


@router.get("/revit/session/{session_id}/state")
async def revit_session_state(session_id: str):
    """Return current state of an open session (levels, families, placed elements)."""
    try:
        return await revit_client.get_session_state(session_id)
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


@router.post("/revit/session/{session_id}/close")
async def revit_close_session(session_id: str):
    """Close an open session without saving."""
    try:
        return await revit_client.close_session(session_id)
    except Exception as e:
        raise HTTPException(502, f"Revit server error: {e}")


# ── Health ─────────────────────────────────────────────────────────────────────

@router.get("/health")
async def health():
    return {"status": "healthy"}


# ── Helper ─────────────────────────────────────────────────────────────────────

def _require_completed(job_id: str) -> dict:
    """Return job data if completed; raise HTTPException otherwise."""
    job = job_store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if job.get("status") != "completed":
        raise HTTPException(400, "Job not completed yet")
    return job
