"""
Core Orchestrator: Agent-Based Structural Detection Pipeline

Stages executed:
  1. Security check       (services/security)
  2. Source data          (VectorProcessor + StreamingProcessor — parallel I/O)
  3. Parallel agents      (7 detection agents via asyncio.gather)
       GridDetectionAgent          — structural grid from vector geometry
       ColumnDetectionAgent        — YOLO tiling inference
       WallDetectionAgent          — vector path analysis (via fusion)
       StructuralFramingDetectionAgent — YOLO tiling inference
       StairsDetectionAgent        — stub, model pending
       LiftDetectionAgent          — stub, model pending
       SlabDetectionAgent          — stub, model pending
  4. Detection Merger     (HybridFusionPipeline + grid pixel alignment)
  4c. Intelligence layer  (TypeResolver → CrossElementValidator → ValidationAgent)
  5. BIM Enrichment       (BIMTranslatorEnricher + element deduplication)
  6. 3D Geometry          (GeometryGenerator — px → mm → Revit recipe)
  7. BIM Export           (RvtExporter + GltfExporter)

Scale is derived exclusively from structural grid lines and dimension annotations.
Scale text printed on the drawing (e.g. "1:100") is intentionally ignored.
"""

import asyncio
import dataclasses
import enum
import gc
import json
import math
import os
from pathlib import Path
from typing import Callable, Optional
from loguru import logger

from backend.services.column_annotator import annotate_columns
from backend.services.geometry_generator import (
    FLAG_DIM_FALLBACK,
    FLAG_OVERALL_LABELLED,
    FLAG_REVIEW_REQUIRED,
    KEY_PLACEMENT_CONFIDENCE,
    mark_overall_labelled,
    unmark_dim_fallback,
    placement_confidence,
    RECT_COLUMN_FAMILY,
    format_column_symbol,
    mark_review,
    rect_type_name,
)
from backend.services.yolo_runner import load_yolo
from backend.services.enlarged_plan_extractor import extract_enlarged
from backend.services.column_pair_policy import (
    ColumnPairLayouts,
    detect_column_pair_layouts,
)
from backend.services.construction_joint_detector import detect_construction_joints
from backend.services.cross_page_mapper import (
    FLAG_PROMOTED_FROM_ORPHAN,
    REASON_DIM_FALLBACK,
    REASON_LABEL_CONFLICT,
    REASON_LABEL_MISSING,
    ReviewEntry,
    StampedColumn,
    compute_page_offset,
    map_enlarged_to_canonical,
    review_to_dict,
)

from backend.services.security.secure_renderer import SecurePDFRenderer, ResourceMonitor
from backend.services.pdf_processing.processors import VectorProcessor, StreamingProcessor
from backend.services.fusion.pipeline import HybridFusionPipeline
from backend.services.grid_detector import GridDetector
from backend.services.intelligence.grid_coords import grid_total_y_mm
from backend.services.semantic_analyzer import SemanticAnalyzer
from backend.services.geometry_generator import GeometryGenerator
from backend.services.exporters.rvt_exporter import RvtExporter
from backend.services.exporters.gltf_exporter import GltfExporter
from backend.services.vision_comparator import VisionComparator

# ── Detection agents ──────────────────────────────────────────────────────────
from backend.services.detection_agents import (
    DetectionContext,
    GridDetectionAgent,
    YoloDetectionAgent,
    UntrainedDetectionAgent,
)

# ── Intelligence layer ────────────────────────────────────────────────────────
from backend.services.intelligence.type_resolver import resolve_types
from backend.services.intelligence.cross_element_validator import validate_elements
from backend.services.intelligence.validation_agent import enforce_rules, remove_outside_grid
from backend.services.intelligence.debug_overlay import (
    save_join_conflict_overlay,
    save_sanitizer_rejected_overlay,
)
from backend.services.intelligence.admittance import judge as admittance_judge
from backend.services.intelligence.admittance import ElementContext, REJECT
from backend.services.intelligence.admittance.legend_parser import parse_legend, enrich_with_vision
from backend.services.intelligence.bim_translator_enricher import enrich_recipe
from backend.services.intelligence.recipe_sanitizer import sanitize_recipe
from backend.services.revit_warning_handler import handle_warnings as handle_revit_warnings

# ── Observer (fire-and-forget event bus for chat agent) ──────────────────────
from backend.chat_agent.pipeline_observer import observer


def _to_revit_y(y_image_down: float, total_y_mm: float) -> float:
    """-00 image-Y-down → Revit-Y-up. Both `pixel_to_world` and the
    column_pair_policy output use image-down; recipe locations are Y-up."""
    return total_y_mm - y_image_down


def _apply_column_pair_layouts_to_recipe(
    cols:        list[dict],
    layouts:     ColumnPairLayouts,
    total_y_mm:  float,
    find_tol_mm: float = 2000.0,
) -> None:
    """Mutate the recipe column list to reflect the column-pair policy:
    each `ColumnPair` becomes 2 columns straddling the grid intersection,
    each on-grid one-half snaps its column to the face-on-grid rect centre,
    each off-grid one-half marks its column for human review. All three
    apply FLAG_REVIEW_REQUIRED for downstream operator confirmation.

    Recipe `location` is Revit-Y-up; `rect_mm` and `*_mm` from the policy
    are image-Y-down (matches `pixel_to_world`) — `_to_revit_y` flips it.
    """
    def _find_nearest(x_mm_id: float, y_mm_id: float, *, tol_mm=None, where=None):
        y_recipe = _to_revit_y(y_mm_id, total_y_mm)
        best_idx = None
        best_d   = tol_mm if tol_mm is not None else find_tol_mm
        for i, c in enumerate(cols):
            if where is not None and not where(c):
                continue
            loc = c.get("location") or {}
            cx, cy = loc.get("x", 0.0), loc.get("y", 0.0)
            d = math.hypot(cx - x_mm_id, cy - y_recipe)
            if d < best_d:
                best_d = d
                best_idx = i
        return best_idx

    def _stamp_rect_dims(col: dict, dims_xy, label, annot_dims_xy=(None, None)):
        wx, wy = dims_xy
        if wx is None or wy is None:
            return
        w, d = float(wx), float(wy)
        col["shape"]                = "rectangular"
        col["width"]                = w
        col["depth"]                = d
        col.setdefault("Properties", {})
        col["Properties"]["Width"]  = w
        col["Properties"]["Depth"]  = d
        col.setdefault("Parameters", {})
        col["Parameters"]["Family"] = RECT_COLUMN_FAMILY
        if label:
            col["type_mark"]            = label
            col["type_name"]            = rect_type_name(w, d, label, *annot_dims_xy)
            col["Parameters"]["Symbol"] = col["type_name"]

    n_pair = 0
    for pair in layouts.pairs:
        gx, gy = pair.grid_intersection_mm
        idx = _find_nearest(gx, gy)
        ax, ay = pair.half_a_mm
        bx, by = pair.half_b_mm
        neg_split = pair.pair_split_dict("neg")
        pos_split = pair.pair_split_dict("pos")
        if idx is None:
            new_a: dict = {
                "location":   {"x": ax, "y": _to_revit_y(ay, total_y_mm)},
                "Properties": {},
                "Parameters": {},
            }
            _stamp_rect_dims(new_a, pair.dims_a, pair.label_a, pair.annot_dims_a)
            new_a["pair_split"] = neg_split
            mark_review(new_a)
            cols.append(new_a)
        else:
            canonical = cols[idx]
            logger.debug(
                f"column_pair_policy apply: pair @ {pair.grid_label} replaces "
                f"canonical type_name={canonical.get('type_name')!r} "
                f"width={canonical.get('width')} depth={canonical.get('depth')}"
            )
            canonical["location"] = {"x": ax, "y": _to_revit_y(ay, total_y_mm)}
            _stamp_rect_dims(canonical, pair.dims_a, pair.label_a, pair.annot_dims_a)
            canonical["pair_split"] = neg_split
            mark_review(canonical)
        new_b: dict = {
            "location":   {"x": bx, "y": _to_revit_y(by, total_y_mm)},
            "Properties": {},
            "Parameters": {},
        }
        _stamp_rect_dims(new_b, pair.dims_b, pair.label_b, pair.annot_dims_b)
        new_b["pair_split"] = pos_split
        mark_review(new_b)
        cols.append(new_b)
        n_pair += 1

    def _apply_one_half(h) -> None:
        """Stamp a one-half column onto the recipe. If `_find_nearest` misses
        within `find_tol_mm`, also look for an orphan the cross-page mapper
        promoted to its nearest grid intersection — that row sits beyond the
        find-tol radius but is the same orphan, so mutate it in place rather
        than append a duplicate next to it."""
        rx0, ry0, rx1, ry1 = h.rect_mm
        cx = (rx0 + rx1) / 2
        cy = (ry0 + ry1) / 2
        idx = _find_nearest(*h.orig_centre_mm)
        if idx is None and h.label:
            idx = _find_nearest(
                *h.orig_centre_mm,
                tol_mm=GRID_BAY_MM,
                where=lambda c: (
                    c.get("type_mark") == h.label
                    and FLAG_PROMOTED_FROM_ORPHAN in (c.get("flags") or [])
                ),
            )
        loc = {"x": cx, "y": _to_revit_y(cy, total_y_mm)}
        half_snap = h.half_snap.to_recipe_dict()
        # One-halves: `h.dims_mm` already follows annotation order per
        # `_classify_one_half`, so the type_name fallback (annot=None →
        # physical) yields the correct verbatim string without plumbing.
        if idx is None:
            new_col: dict = {"location": loc, "Properties": {}, "Parameters": {}}
            _stamp_rect_dims(new_col, h.dims_mm, h.label)
            new_col["half_snap"] = half_snap
            mark_review(new_col)
            cols.append(new_col)
            return
        canonical = cols[idx]
        canonical["location"] = loc
        _stamp_rect_dims(canonical, h.dims_mm, h.label)
        canonical["half_snap"] = half_snap
        mark_review(canonical)

    for h in layouts.on_grid_halves:
        _apply_one_half(h)
    for h in layouts.off_grid_halves:
        _apply_one_half(h)
    n_on  = len(layouts.on_grid_halves)
    n_off = len(layouts.off_grid_halves)

    logger.info(
        f"column_pair_policy applied: {n_pair} pair(s) "
        f"(+{n_pair} new column(s)), {n_on} on-grid snapped, "
        f"{n_off} off-grid flagged for review"
    )


def _dataclass_to_jsonable(obj):
    """Recursively convert a dataclass (or container of dataclasses) into a
    JSON-friendly structure: tuples become lists so json.dumps round-trips.
    Enum members emit `.value` so a `str`-subclassed enum round-trips through
    json.dumps' pure-Python encoder too, not just CPython's C accelerator."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _dataclass_to_jsonable(getattr(obj, f.name))
                for f in dataclasses.fields(obj)}
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, (list, tuple)):
        return [_dataclass_to_jsonable(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _dataclass_to_jsonable(v) for k, v in obj.items()}
    return obj


def _drop_by_id(seq: list[dict], dropped_ids: set[int]) -> list[dict]:
    """Filter dicts out of *seq* whose Python id() is in *dropped_ids*."""
    return [d for d in seq if id(d) not in dropped_ids]


# ── Path-rect tunables (orientation correction) ───────────────────────────
# Search radius around each canonical column for a supporting vector path.
# 850 mm covers the snap range (~half a column width plus drift) without
# spilling into a neighbour bay (8400 mm bay → 4200 mm half-bay).
_PATH_RECT_SEARCH_MM:    float = 850.0
# Aspect ratio bounds for "column-shaped" — beam tags / dimension-string
# boxes are very elongated (often 1:5+), real columns sit within 1:2.5.
_PATH_RECT_MIN_ASPECT:   float = 0.4
_PATH_RECT_MAX_ASPECT:   float = 2.5

# Cross-page-mapper snaps unbound orphans to their nearest grid intersection,
# so the row can sit up to a half-bay away from the orphan's original centre.
# Bound the duplicate-search radius at one full bay to cover that snap.
GRID_BAY_MM: float = 8400.0


def _has_v5_type_mark(col: dict) -> bool:
    """True when Parameters.Symbol carries a v5 type-mark prefix
    ("C2 800x800mm") rather than the bare v4-default form ("800x800mm").
    The space separator distinguishes the two."""
    return " " in ((col.get("Parameters") or {}).get("Symbol") or "")


def _column_survives_drop_filter(col: dict) -> bool:
    """Survival paths for the Stage 6.6 post-stamp drop filter, each one a
    valid reason to keep a column out of the YOLO-false-positive bucket:
      ① stamped by v5 (type-mark prefix on Symbol)
      ② already labelled on -00 (FLAG_OVERALL_LABELLED)
      ③ size is a Pass-5 default (FLAG_DIM_FALLBACK) — surfaced for review
      ④ off-grid with any type_mark (FLAG_REVIEW_REQUIRED + type_mark)"""
    flags = col.get("flags") or []
    if _has_v5_type_mark(col):
        return True
    if FLAG_OVERALL_LABELLED in flags or FLAG_DIM_FALLBACK in flags:
        return True
    return FLAG_REVIEW_REQUIRED in flags and bool(col.get("type_mark"))


def _apply_stamp_to_recipe_column(col: dict, sc: StampedColumn) -> None:
    """Mutate `col` in place with the (label, shape, dims, flags) carried
    by the cross-page mapper's StampedColumn. Type names embed the
    type-mark so two columns with identical dimensions but different
    annotations (C2 vs H-C2 at 800×800) produce *distinct* Revit types —
    required because they carry different rebar / material / detailing
    per type even at the same section. The C# add-in's
    GetOrDuplicateSizedType reads ColumnItem.TypeMark to construct the
    matching typeName.
    """
    for f in sc.flags:
        col.setdefault("flags", []).append(f)
    if not sc.label:
        return
    col["type_mark"] = sc.label
    col.setdefault("Properties", {})
    col.setdefault("Parameters", {})

    real_dim_applied = False
    if sc.shape == "round" and sc.diameter_mm:
        d = float(sc.diameter_mm)
        col["shape"]                = "circular"
        col["width"]                = d
        col["depth"]                = d
        col["Properties"]["Width"]  = d
        col["Properties"]["Depth"]  = d
        col["Parameters"]["Family"] = "CJY_RC Round Column"
        col["type_name"] = format_column_symbol(
            "circular", d, d, sc.label,
        )
        col["Parameters"]["Symbol"] = col["type_name"]
        real_dim_applied = True
    elif sc.dim_x_mm and sc.dim_y_mm:
        # square / rectangular / steel all land here — they share the
        # rectangular concrete-column family geometry, only the type_mark
        # distinguishes them upstream.
        w = float(sc.dim_x_mm)
        d = float(sc.dim_y_mm)
        col["shape"]                = "rectangular"
        col["width"]                = w
        col["depth"]                = d
        col["Properties"]["Width"]  = w
        col["Properties"]["Depth"]  = d
        col["Parameters"]["Family"] = RECT_COLUMN_FAMILY
        col["type_name"] = rect_type_name(
            w, d, sc.label, sc.annot_dim_x_mm, sc.annot_dim_y_mm,
        )
        col["Parameters"]["Symbol"] = col["type_name"]
        real_dim_applied = True
    # else: label only, no dim → leave any pre-existing geometry alone.

    # Real dim just landed — clear FLAG_DIM_FALLBACK so glTF/review treat
    # the column as confirmed. FLAG_REVIEW_REQUIRED is intentionally left
    # alone (position vs dim are independent concerns).
    if real_dim_applied:
        unmark_dim_fallback(col)


def _column_shape_rects(
    vector_data: dict,
    image_data:  dict,
    grid_info:   dict,
) -> list[tuple[float, float, float, float]]:
    """Walk -00 vector paths once and return column-shape rect tuples
    ``(cx_mm, cy_mm, w_mm, h_mm)`` filtered by the column-typical aspect
    band. Reuses recipe_sanitizer's rotation-aware pt→mm extractor; the
    aspect filter on top excludes elongated beam tags / dim-string boxes.
    """
    # Local import — avoids pulling sanitizer module into orchestrator's
    # top-level dependency cycle.
    from backend.services.intelligence.recipe_sanitizer import (
        _extract_vector_features_mm,
    )
    try:
        _, _, rects_mm = _extract_vector_features_mm(
            vector_data, grid_info, image_data,
        )
    except Exception as ex:
        logger.warning(f"v5 path-rects: feature extraction failed ({ex})")
        return []
    return [
        (cx, cy, w, h) for (cx, cy, w, h) in rects_mm
        if h > 0 and _PATH_RECT_MIN_ASPECT <= (w / h) <= _PATH_RECT_MAX_ASPECT
    ]


def _orient_to_ref(
    w_mm: float, d_mm: float, ref_w: float, ref_h: float,
) -> tuple[float, float]:
    """Return (width, depth) with the larger dim mapped to whichever
    axis is longer in the reference rectangle (ref_w, ref_h)."""
    large, small = max(w_mm, d_mm), min(w_mm, d_mm)
    return (large, small) if ref_w >= ref_h else (small, large)


def _correct_rectangular_orientation_via_paths(
    cols:       list[dict],
    candidates: list[tuple[float, float, float, float]],
) -> int:
    """Override (width, depth) on rectangular v5 columns using the actual
    column rectangle drawn on the -00 page.

    YOLO bbox + annotation order are both unreliable signals for orientation:
    the bbox is padded by neighbouring annotation glyphs, and consultants
    don't always list dims in physical order (e.g. "H-C9 1150x800" annotates
    a column that's 800 wide × 1150 deep). The vector path actually drawn
    for the column is the ground truth — its w_mm/h_mm directly tells us
    which axis is the longer side, so we assign (width, depth) to match.
    """
    if not cols or not candidates:
        return 0

    n_swapped = 0
    for col in cols:
        if not _has_v5_type_mark(col) or col.get("shape") == "circular":
            continue
        w_mm = float(col.get("width") or 0.0)
        d_mm = float(col.get("depth") or 0.0)
        if w_mm <= 0 or d_mm <= 0 or w_mm == d_mm:
            continue

        x_mm = float(col.get("location", {}).get("x", 0.0))
        y_mm = float(col.get("location", {}).get("y", 0.0))
        best_d = float("inf")
        best_rect: tuple[float, float] | None = None
        for cx, cy, rw, rh in candidates:
            d = math.hypot(cx - x_mm, cy - y_mm)
            if d <= _PATH_RECT_SEARCH_MM and d < best_d:
                best_d = d
                best_rect = (rw, rh)
        if best_rect is None:
            continue

        rw, rh = best_rect
        new_w, new_d = _orient_to_ref(w_mm, d_mm, rw, rh)
        if (w_mm, d_mm) == (new_w, new_d):
            continue

        col["width"] = new_w
        col["depth"] = new_d
        col.setdefault("Properties", {})
        col["Properties"]["Width"] = new_w
        col["Properties"]["Depth"] = new_d
        # Don't rewrite Symbol/type_name here — those carry the
        # consultant's annotation-order name and must not be coerced
        # back to physical width × depth after the orientation swap.
        n_swapped += 1
    return n_swapped


def _match_promoted_orientation_to_siblings(cols: list[dict]) -> int:
    """Copy (width, depth) order onto each promoted-orphan rectangular
    column from the nearest YOLO-confirmed sibling sharing its type_mark."""
    promoted_rect = []
    siblings_by_label: dict[str, list[dict]] = {}
    for col in cols:
        if col.get("shape") != "rectangular":
            continue
        type_mark = col.get("type_mark")
        if not type_mark:
            continue
        if FLAG_PROMOTED_FROM_ORPHAN in (col.get("flags") or []):
            promoted_rect.append(col)
        else:
            siblings_by_label.setdefault(type_mark, []).append(col)

    n = 0
    for col in promoted_rect:
        type_mark = col["type_mark"]
        siblings = siblings_by_label.get(type_mark) or []
        if not siblings:
            continue
        w_mm = float(col.get("width") or 0.0)
        d_mm = float(col.get("depth") or 0.0)
        if w_mm <= 0 or d_mm <= 0 or w_mm == d_mm:
            continue
        x_mm = float(col["location"]["x"])
        y_mm = float(col["location"]["y"])
        nearest = min(siblings, key=lambda s: math.hypot(
            float(s["location"]["x"]) - x_mm,
            float(s["location"]["y"]) - y_mm,
        ))
        sw = float(nearest.get("width") or 0.0)
        sd = float(nearest.get("depth") or 0.0)
        new_w, new_d = _orient_to_ref(w_mm, d_mm, sw, sd)
        if (w_mm, d_mm) == (new_w, new_d):
            continue
        col["width"] = new_w
        col["depth"] = new_d
        col["Properties"]["Width"] = new_w
        col["Properties"]["Depth"] = new_d
        # See _correct_rectangular_orientation_via_paths: type_name/Symbol
        # already carry the consultant's annotation order and stay put.
        n += 1
    return n


def _nearest_anchor_mm(
    col:     dict,
    anchors: list[tuple[float, float]],
) -> float | None:
    """Distance (mm) from a recipe column to the closest annotation anchor,
    or None when there are no anchors. Anchors must be in the same coord
    system as `col["location"]` (Revit-Y-up).
    """
    loc = col.get("location") or {}
    cx, cy = float(loc.get("x", 0.0)), float(loc.get("y", 0.0))
    return min(
        (math.hypot(ax - cx, ay - cy) for ax, ay in anchors),
        default=None,
    )


def _annotation_filter_pass(
    cols:        list[dict],
    nearest_mm:  list[float | None],
    bay_mm:      float,
    *,
    dry_run:     bool,
) -> int:
    """Drop (or log, when dry_run) columns whose nearest slanted column-
    callout annotation is more than `bay_mm` away. `nearest_mm[i]` is the
    precomputed distance for `cols[i]`. Returns the count that would be /
    were dropped. Mutates `cols` only when dry_run=False.
    """
    if not cols or len(nearest_mm) != len(cols):
        return 0
    n_far = 0
    kept: list[dict] = []
    for col, dist in zip(cols, nearest_mm):
        if dist is None or dist <= bay_mm:
            kept.append(col)
            continue
        n_far += 1
        tag = "WOULD-DROP" if dry_run else "DROP"
        loc = col.get("location") or {}
        logger.info(
            "  v5 annot-filter [{}] col @ ({:.0f}, {:.0f}) mark={} "
            "flags={} → nearest annotation {:.0f} mm > bay {:.0f} mm",
            tag, float(loc.get("x", 0.0)), float(loc.get("y", 0.0)),
            col.get("type_mark"), col.get("flags"), dist, bay_mm,
        )
        if dry_run:
            kept.append(col)
    cols[:] = kept
    return n_far


class PipelineOrchestrator:
    """
    Orchestrates: Security → Source Data → Parallel Agents → Merger
                  → Intelligence → BIM Enrichment → Geometry → Export
    """

    def __init__(self):
        self.security         = SecurePDFRenderer()
        self.vector_processor = VectorProcessor()
        self.stream_processor = StreamingProcessor()
        self.fusion           = HybridFusionPipeline()
        self.grid_detector    = GridDetector()
        self.semantic_ai      = SemanticAnalyzer()
        self.geometry_gen     = GeometryGenerator()
        self.rvt_exporter     = RvtExporter()
        self.gltf_exporter    = GltfExporter()
        self.vision_cmp       = VisionComparator()

        weights = Path(__file__).parent.parent.parent / "ml" / "weights"

        # ── Detection agents (one per structural element type) ────────────────
        self.grid_agent               = GridDetectionAgent(self.grid_detector)
        self.column_agent             = YoloDetectionAgent(
            load_yolo(weights / "column-detect.pt"), "column",
        )
        self.structural_framing_agent = YoloDetectionAgent(
            load_yolo(weights / "structural-framing-detect.pt"), "structural_framing",
            min_squareness=0.0,   # beams are rectangular, not square
            max_side=300,
            imgsz=640,            # framing model trained at 640 (column at 1280)
        )
        self.wall_agent  = UntrainedDetectionAgent("wall")    # walls extracted by fusion pipeline
        self.stairs_agent = UntrainedDetectionAgent("stairs")
        self.lift_agent   = UntrainedDetectionAgent("lift")
        self.slab_agent   = UntrainedDetectionAgent("slab")

    # ──────────────────────────────────────────────────────────────────────────

    async def run_pipeline(
        self,
        pdf_path: str,
        job_id: str,
        project_name: str = "Project",
        pdf_filename: str = "",
        progress_callback: Optional[Callable[[int, str], None]] = None,
        enlarged_paths: Optional[list[str]] = None,
    ):
        """
        Main execution flow.  Calls progress_callback(pct, message) at each
        stage so the frontend progress bar stays alive.

        v5 addition: when ``enlarged_paths`` is the four -01..04 quadrant
        PDFs, a stamp pass runs between Stage 6.5 (column dedup) and the
        Stage 6.7 sanitizer to copy each canonical column's label/shape/
        dims from the enlarged-quadrant extractor + cross-page mapper.
        """

        def progress(pct: int, msg: str):
            logger.info(f"[{pct}%] {msg}")
            if progress_callback:
                progress_callback(pct, msg)

        def emit(coro):
            """Fire-and-forget observer emission — never blocks the pipeline."""
            asyncio.create_task(coro)

        logger.info(f"🚀 Starting Hybrid Pipeline — Job {job_id}")
        monitor = ResourceMonitor()
        monitor.start()

        try:
            # ── Stage 1: Security Check ────────────────────────────────────────
            emit(observer.stage_started(job_id, 1, "Security & size check"))
            progress(5, "Security & size check…")
            secure_context = await self.security.safe_render(pdf_path)
            safe_dpi = secure_context.get("dpi", 150)
            emit(observer.stage_completed(job_id, 1, {"dpi": safe_dpi, "method": secure_context.get("method")}))

            # ── Stage 2: Source data acquisition (parallel I/O) ───────────────
            emit(observer.stage_started(job_id, 2, "Source data acquisition"))
            progress(15, "Vector extraction + raster render…")
            vector_data, extra_pages, image_data = await asyncio.gather(
                asyncio.to_thread(self.vector_processor.extract, pdf_path),
                asyncio.to_thread(self.vector_processor.extract_all_pages_text, pdf_path),
                self.stream_processor.render_safe(pdf_path, dpi=300),
            )

            path_count = len(vector_data.get("paths", []))
            is_scanned = path_count < 50
            if is_scanned:
                logger.warning(
                    f"Scanned/raster PDF detected ({path_count} vector paths). "
                    "Grid detection will use fallback coordinates — accuracy reduced."
                )
                emit(observer.warn(job_id, "scanned_pdf", {"vector_path_count": path_count}))

            schedule_page_texts = [
                item["text"]
                for page in extra_pages if page["is_schedule"]
                for item in page["text_items"]
            ]
            if schedule_page_texts:
                n_sched = sum(1 for p in extra_pages if p["is_schedule"])
                logger.info(
                    f"Cross-page schedule: {len(schedule_page_texts)} text items "
                    f"from {n_sched} schedule page(s) merged."
                )
            emit(observer.stage_completed(job_id, 2, {
                "vector_paths": path_count,
                "schedule_pages": sum(1 for p in extra_pages if p["is_schedule"]),
                "is_scanned": is_scanned,
            }))

            # ── Stage 3: Parallel detection agents ────────────────────────────
            emit(observer.stage_started(job_id, 3, "Parallel element detection agents"))
            progress(30, "Running element detection agents…")
            ctx = DetectionContext(
                pdf_path=pdf_path,
                image=image_data["image"],
                image_dpi=image_data.get("dpi", safe_dpi),
                vector_data=vector_data,
                schedule_texts=schedule_page_texts,
            )
            (
                grid_info,
                col_dets,
                wall_dets,
                sf_dets,
                stair_dets,
                lift_dets,
                slab_dets,
            ) = await asyncio.gather(
                self.grid_agent.detect_grid(ctx),
                self.column_agent.detect(ctx),
                self.wall_agent.detect(ctx),
                self.structural_framing_agent.detect(ctx),
                self.stairs_agent.detect(ctx),
                self.lift_agent.detect(ctx),
                self.slab_agent.detect(ctx),
            )
            self._save_job_checkpoint(job_id, "render.jpg", image_data["image"])
            self._save_job_checkpoint(job_id, "px_detections.json", col_dets)

            _det_counts: dict[str, int] = {}
            for _dets, _lbl in (
                (col_dets,   "column"),
                (wall_dets,  "wall"),
                (sf_dets,    "structural_framing"),
                (stair_dets, "stairs"),
                (lift_dets,  "lift"),
                (slab_dets,  "slab"),
            ):
                if _dets:
                    _det_counts[_lbl] = len(_dets)
                    emit(observer.element_detected(job_id, _lbl, len(_dets)))

            if grid_info.get("source") in ("fallback", "uniform_fallback"):
                emit(observer.warn(job_id, "fallback_grid", {
                    "source": grid_info.get("source"),
                    "confidence": grid_info.get("grid_confidence", 0.0),
                }))
            emit(observer.stage_completed(job_id, 3, {"agents_run": 7, "by_type": _det_counts}))

            # Release CLAHE/PIL copies created by YOLO agents — the raw numpy
            # image is still needed downstream (resolve_types), but the
            # intermediate copies inside run_yolo have already been returned
            # as tensors and can be GC'd now.
            gc.collect()

            # ── Stage 3b: Enlarged quadrants + construction joint detection ───
            # Modular per-element block (column-block today; beam/slab blocks
            # later). Independent of -00 YOLO/intelligence — only needs the
            # enlarged renders + -00 grid mm spacings. Runs here so joints are
            # available for the glTF export and Stage 6.6 pair policy.
            enlarged_results: list = []
            joints_00: list = []
            if enlarged_paths:
                emit(observer.stage_started(job_id, 31, "Enlarged quadrants + construction joints"))
                progress(35, "Enlarged quadrants + construction joints…")
                yolo = self.column_agent.model
                enlarged_results = await asyncio.gather(*[
                    extract_enlarged(Path(p), yolo_model=yolo) for p in enlarged_paths
                ])
                joints_00 = await detect_construction_joints(enlarged_results, grid_info)
                self._save_job_checkpoint(
                    job_id, "joints_00.json",
                    [_dataclass_to_jsonable(j) for j in joints_00],
                )
                emit(observer.stage_completed(job_id, 31, {
                    "enlarged_pages": len(enlarged_results),
                    "joints":         len(joints_00),
                }))

            # ── Stage 4: Detection Merger + Parser ────────────────────────────
            emit(observer.stage_started(job_id, 4, "Detection merger + parser"))
            progress(45, "Fusing detections with vector geometry…")
            fused_data = await self.fusion.fuse(
                vector_data,
                col_dets,
                {
                    "width":  image_data["width"],
                    "height": image_data["height"],
                    "dpi":    image_data.get("dpi", safe_dpi),
                },
            )
            # Refined column detections from fusion; other agents appended as-is.
            refined_detections = (
                (fused_data.get("refined_px") or col_dets)
                + wall_dets + sf_dets + stair_dets + lift_dets + slab_dets
            )
            emit(observer.stage_completed(job_id, 4, {"refined_count": len(refined_detections)}))

            # ── Stage 4b: Align grid pixel reference to column centres ─────────
            # Grid mm spacings come from PDF vector annotations (authoritative).
            # Pixel positions can be 10–40 px off from rendered column centres
            # due to rasterisation; align them while preserving all mm spacings.
            column_raw = [d for d in refined_detections if d.get("type") == "column"]
            if len(column_raw) >= 2:
                grid_info = self.grid_detector.align_pixels_to_columns(
                    grid_info, column_raw
                )
                logger.info(
                    f"Grid pixel alignment complete — "
                    f"{len(grid_info.get('x_lines_px',[]))} V × "
                    f"{len(grid_info.get('y_lines_px',[]))} H lines (PDF-authoritative)."
                )
            emit(observer.stage_completed(job_id, 5, {
                "grid_source": grid_info.get("source"),
                "x_lines": len(grid_info.get("x_lines_px", [])),
                "y_lines": len(grid_info.get("y_lines_px", [])),
                "confidence": grid_info.get("grid_confidence", 0.0),
            }))

            # ── Stage 4c: Intelligence middleware (post-detection, pre-geometry) ──
            emit(observer.stage_started(job_id, 6, "Intelligence middleware"))
            progress(58, "Intelligence layer: type resolution & validation…")
            framing_raw = [d for d in refined_detections if d.get("type") == "structural_framing"]
            raster = image_data.get("image")
            _column_dets = []
            if column_raw and raster is not None:
                _column_dets = resolve_types(column_raw, raster)
                _column_dets = validate_elements(
                    _column_dets,
                    grid_info=grid_info,
                    max_grid_dist_px=float(os.getenv("MAX_GRID_DIST_PX", "80")),
                    isolation_radius_px=float(os.getenv("ISOLATION_RADIUS_PX", "200")),
                )

            # ── DfMA bay-spacing checks (still handled by legacy agent) ─────
            # Admittance layer does per-element judgment; grid-level DfMA
            # rules (bay min/max) remain on enforce_rules.
            # Cull before enforce_rules so violation counts don't include
            # soon-to-drop title-block / legend / border noise.
            pre_cull = _column_dets + framing_raw
            all_dets, out_of_grid_actions = remove_outside_grid(pre_cull, grid_info)
            if out_of_grid_actions:
                kept_ids = {id(d) for d in all_dets}
                dropped_ids = {id(d) for d in pre_cull if id(d) not in kept_ids}
                refined_detections = _drop_by_id(refined_detections, dropped_ids)
                _column_dets = _drop_by_id(_column_dets, dropped_ids)
                emit(observer.warn(job_id, "outside_grid_culled", {
                    "count": len(out_of_grid_actions),
                    "examples": out_of_grid_actions[:5],
                }))

            enforce_rules(
                all_dets,
                grid_info=grid_info,
                min_bay_mm=float(os.getenv("MIN_BAY_MM", "3000")),
                max_bay_mm=float(os.getenv("MAX_BAY_MM", "12000")),
            )

            # ── Admittance framework: per-element triage ──────────────────────
            legend_map = parse_legend(vector_data)
            legend_map = enrich_with_vision(legend_map, raster, self.semantic_ai)
            page_rect = vector_data.get("page_rect", [0, 0, 0, 0])
            ctx = ElementContext(
                vector_data=vector_data,
                grid_info=grid_info,
                legend_map=legend_map,
                raster=raster,
                page_width_pt=page_rect[2] - page_rect[0],
                page_height_pt=page_rect[3] - page_rect[1],
                dpi=float(image_data.get("dpi", safe_dpi)),
            )
            # admittance_judge(all_dets, ctx)

            if raster is not None:
                save_join_conflict_overlay(
                    raster, all_dets, f"data/debug/{job_id}_join_conflicts.png",
                )

            rejected_ids = {
                id(d) for d in all_dets
                if (d.get("admittance_decision") or {}).get("action") == REJECT
            }
            before = len(refined_detections)
            refined_detections = _drop_by_id(refined_detections, rejected_ids)
            _column_dets = _drop_by_id(_column_dets, rejected_ids)
            deleted = before - len(refined_detections)
            if deleted:
                rejected = [d for d in all_dets if id(d) in rejected_ids]
                lines = []
                for d in rejected:
                    dec = d.get("admittance_decision") or {}
                    c = d.get("center") or []
                    cxy = f"({c[0]:.0f},{c[1]:.0f})" if len(c) >= 2 else "?"
                    lines.append(
                        f"   • {d.get('type','?')} id={d.get('id','?')} @{cxy} — {dec.get('reason','?')}"
                    )
                logger.warning(
                    "🗑️  Admittance rejected {} element(s):\n{}", deleted, "\n".join(lines)
                )
                emit(observer.warn(job_id, "admittance_rejections", {"count": deleted}))
            emit(observer.stage_completed(job_id, 6, {
                "column_dets_kept": len(_column_dets),
                "dfma_violations": sum(1 for d in _column_dets if not d.get("is_dfma_compliant", True)),
            }))

            # ── Stage 5: Semantic AI Analysis ─────────────────────────────────
            # Build structured element dict from pixel-space detections
            # so the geometry generator can snap them to the grid.
            emit(observer.stage_started(job_id, 7, "Semantic AI analysis"))
            progress(60, "AI semantic analysis…")
            structured_elements = self._format_for_geometry(refined_detections)

            # ── Stage 3b: Column annotation parsing ───────────────────────────
            # Match PDF text labels (e.g. "C1 800x800", "C20 Ø200") to the
            # YOLO-detected columns so geometry_generator uses real dimensions.
            # Must run AFTER _format_for_geometry() so structured_elements is
            # a dict with a "columns" key, not a raw list from YOLO.
            structured_elements = annotate_columns(
                structured_elements, vector_data, image_data,
                extra_schedule_texts=schedule_page_texts,
                semantic_ai=self.semantic_ai,
            )
            enriched_data = await self.semantic_ai.analyze(
                image_data,
                structured_elements,
                grid_info,
            )
            # ── Checkpoint: save enriched data for debugging / re-runs ──────────
            self._save_job_checkpoint(job_id, "enriched.json", enriched_data)
            emit(observer.stage_completed(job_id, 7, {"enriched_elements": len(enriched_data) if hasattr(enriched_data, "__len__") else None}))

            # ── Stage 6: 3D Geometry Generation ───────────────────────────────
            # Apply project profile defaults before generating geometry so that
            # user-configured wall heights, storey heights, etc. are respected.
            emit(observer.stage_started(job_id, 8, "3D geometry generation"))
            progress(75, "Generating 3D geometry…")
            _profile_path = Path("data/project_profile.json")
            if _profile_path.exists():
                with open(_profile_path) as _pf:
                    _profile = json.load(_pf)
                self.geometry_gen.apply_profile(_profile)
                logger.info(
                    f"Project profile applied: building_type={_profile.get('building_type')}, "
                    f"wall_h={_profile.get('typical_wall_height_mm')}mm, "
                    f"storey={_profile.get('floor_to_floor_height_mm')}mm"
                )
            dpi = float(image_data.get("dpi", safe_dpi))
            zone_labels_mm = [
                (code, *self.geometry_gen.pt_to_world(x, y, grid_info, dpi))
                for (code, x, y) in vector_data.get("zone_labels", [])
            ]
            # On/off-grid column policy step 3: precompute every PDF vector
            # path's centroid in absolute Revit-Y-up mm. geometry_generator
            # flags YOLO column bboxes that contain none of these (model
            # hallucinations). Grid lines are rendered into the glTF, so
            # human reviewers can locate flagged columns visually without
            # needing this internal frame to be grid-relative.
            from backend.services.intelligence.recipe_sanitizer import _make_pt_to_mm
            pt_to_mm = _make_pt_to_mm(grid_info, vector_data, image_data)
            path_centroids_mm: List[Tuple[float, float]] = []
            for path in vector_data.get("paths", []):
                rect = path.get("rect")
                if rect is None:
                    continue
                try:
                    rx0 = float(rect.x0 if hasattr(rect, "x0") else rect[0])
                    ry0 = float(rect.y0 if hasattr(rect, "y0") else rect[1])
                    rx1 = float(rect.x1 if hasattr(rect, "x1") else rect[2])
                    ry1 = float(rect.y1 if hasattr(rect, "y1") else rect[3])
                except (TypeError, ValueError, AttributeError, IndexError):
                    continue
                if rx1 <= rx0 or ry1 <= ry0:
                    continue
                ax_mm, ay_mm = pt_to_mm(rx0, ry0)
                bx_mm, by_mm = pt_to_mm(rx1, ry1)
                path_centroids_mm.append(((ax_mm + bx_mm) / 2,
                                          (ay_mm + by_mm) / 2))

            recipe = await self.geometry_gen.build(
                enriched_data, grid_info,
                zone_labels_mm=zone_labels_mm,
                slab_legend=vector_data.get("slab_legend") or {},
                path_centroids_mm=path_centroids_mm,
            )

            # ── Stage 6.5: BIM Translator Enrichment ─────────────────────────
            if _column_dets:
                recipe = enrich_recipe(recipe, _column_dets)

            # ── Deduplicate columns that snapped to the same grid intersection ─
            # Done AFTER enrich_recipe so intelligence metadata is already merged.
            # Revit rejects identical-location instances ("identical instances in
            # the same place" warning). Round to 1 dp to handle float near-equals.
            _cols = recipe.get("columns", [])
            if _cols:
                _seen: set = set()
                _unique = []
                for _c in _cols:
                    _loc = _c.get("location", {})
                    _key = (round(_loc.get("x", 0), 1), round(_loc.get("y", 0), 1))
                    if _key not in _seen:
                        _seen.add(_key)
                        _unique.append(_c)
                if len(_unique) < len(_cols):
                    logger.info(
                        f"Deduplicated {len(_cols)} → {len(_unique)} columns after grid snap"
                    )
                    recipe["columns"] = _unique

            # ── v5 Stage 6.6: enlarged-plan stamp pass ─────────────────────────
            review_entries: list[dict] = []
            if enlarged_paths:
                progress(80, "v5 enlarged-quadrant stamp pass…")
                review_entries = await self._v5_stamp_columns(
                    recipe, grid_info, enlarged_results, joints_00, job_id,
                    vector_data=vector_data, image_data=image_data,
                )

            # No-enlarged-page fallback for placement_confidence: when
            # _v5_stamp_columns didn't run, anchor-proximity is unavailable
            # but the other four terms still are. Stamp here so review
            # entries carry the score in every branch.
            if not enlarged_paths:
                for col in recipe.get("columns", []):
                    if col.get("flags"):
                        col[KEY_PLACEMENT_CONFIDENCE] = placement_confidence(
                            col, nearest_mm=None,
                        )

            # Unified dim-fallback review entries: any column whose dimension
            # came from column_annotator Pass 5 (safe default) and was not
            # rescued by a v5 stamp belongs in the review queue. Applies
            # whether enlarged pages were uploaded or not — operator must
            # confirm guessed dims before trusting the Revit recipe.
            review_entries.extend(self._collect_dim_fallback_review(recipe))

            if review_entries:
                from backend.services.storey_filename import parse_filename
                parsed_overall = parse_filename(pdf_filename) if pdf_filename else None
                storey_stem = parsed_overall.stem if parsed_overall else job_id
                review_path = Path(f"data/models/rvt/{job_id}_review.json")
                review_path.parent.mkdir(parents=True, exist_ok=True)
                with open(review_path, "w") as f:
                    json.dump({
                        "storey":          storey_stem,
                        "canonical_count":  len(recipe.get("columns", [])),
                        "labelled_count":   sum(1 for c in recipe.get("columns", [])
                                                if c.get("type_mark")),
                        "missing_count":    sum(1 for r in review_entries
                                                if r["reason"] == REASON_LABEL_MISSING),
                        "conflict_count":   sum(1 for r in review_entries
                                                if r["reason"] == REASON_LABEL_CONFLICT),
                        "dim_fallback_count": sum(1 for r in review_entries
                                                  if r["reason"] == REASON_DIM_FALLBACK),
                        "entries":          review_entries,
                    }, f, indent=2, default=str)
                logger.info(f"v5 review written → {review_path}")

            # ── Pre-clash validation ───────────────────────────────────────────
            validation_warnings = self._validate_recipe(recipe)
            if validation_warnings:
                emit(observer.warn(job_id, "pre_clash_validation", {
                    "count": len(validation_warnings),
                    "warnings": validation_warnings[:10],  # cap payload size
                }))
            emit(observer.stage_completed(job_id, 8, {
                "columns":            len(recipe.get("columns", [])),
                "walls":              len(recipe.get("walls", [])),
                "core_walls":         len(recipe.get("core_walls", [])),
                "structural_framing": len(recipe.get("structural_framing", [])),
                "stairs":             len(recipe.get("stairs", [])),
                "lifts":              len(recipe.get("lifts", [])),
                "slabs":              len(recipe.get("slabs", [])),
                "pre_clash_warnings": len(validation_warnings),
            }))

            # ── Pre-export sanitizer ───────────────────────────────────────────
            # Fix known geometry problems (beam-column overlaps, short beams,
            # undersized columns) before the recipe reaches the Windows machine.
            framing_before_sanitize = len(recipe.get("structural_framing", []))
            recipe, sanitizer_actions, sanitizer_rejected = sanitize_recipe(
                recipe,
                grid_info=grid_info,
                vector_data=vector_data,
                image_data=image_data,
            )
            if sanitizer_actions:
                framing_after_sanitize = len(recipe.get("structural_framing", []))
                emit(observer.warn(job_id, "pre_export_sanitizer", {
                    "count":   len(sanitizer_actions),
                    "actions": sanitizer_actions,
                    "framing_dropped": framing_before_sanitize - framing_after_sanitize,
                    "framing_kept":    framing_after_sanitize,
                }))
            if sanitizer_rejected:
                try:
                    save_sanitizer_rejected_overlay(
                        image_data["image"],
                        sanitizer_rejected,
                        grid_info,
                        f"data/debug/{job_id}_sanitizer_rejected.png",
                    )
                except Exception as exc:
                    logger.warning("Sanitizer-rejection overlay failed: {}", exc)

            # ── Stage 7: BIM Export ────────────────────────────────────────────
            emit(observer.stage_started(job_id, 9, "BIM export (RVT + glTF)"))
            progress(88, "Exporting RVT & glTF…")
            transaction_path = f"data/models/rvt/{job_id}_transaction.json"
            Path(transaction_path).parent.mkdir(parents=True, exist_ok=True)
            # Embed job_id so the Revit macro knows the output filename
            recipe["job_id"] = job_id
            # Persist total_y_mm so PATCH handlers can flip image-Y-down snap
            # anchors (`half_snap`) back to Revit-Y-up `location` coords
            # without re-running grid detection.
            recipe.setdefault("metadata", {})["total_y_mm"] = grid_total_y_mm(grid_info)
            with open(transaction_path, "w") as f:
                json.dump(recipe, f)

            # glTF — always attempted; must succeed for the job to be useful
            gltf_path = f"data/models/gltf/{job_id}.glb"
            gltf_out  = await self.gltf_exporter.export(recipe, gltf_path)

            # RVT — optional: Revit server may be unreachable; don't fail the job.
            # Two build modes controlled by USE_AGENT_BUILDER env var:
            #   "true"  → Claude MCP agent places elements step-by-step (P5/P6)
            #   default → Batch build_model call (original path, unchanged)
            rvt_path    = None
            vision_diff = None
            # rvt_status: "success" | "warnings_accepted" | "skipped" | "failed"
            rvt_status  = "skipped"
            rvt_warnings_final: list = []
            _use_agent  = os.getenv("USE_AGENT_BUILDER", "").lower() == "true"
            try:
                if _use_agent:
                    rvt_path, vision_diff = await self._run_agent_export(recipe, job_id, progress, pdf_filename)
                    rvt_status = "success" if rvt_path else "failed"
                else:
                    current_recipe = recipe
                    for _attempt in range(3):          # attempt 0, 1, 2
                        rvt_path, revit_warnings = await self.rvt_exporter.export(
                            transaction_path, job_id, pdf_filename
                        )

                        if not revit_warnings or _attempt == 2:
                            if revit_warnings:
                                logger.warning(
                                    f"Revit warnings remain after {_attempt + 1} correction "
                                    f"attempt(s) — accepted as-is: {revit_warnings}"
                                )
                                rvt_warnings_final = revit_warnings
                                rvt_status = "warnings_accepted"
                                emit(observer.warn(job_id, "revit_warnings", {
                                    "attempts": _attempt + 1,
                                    "warnings": revit_warnings,
                                }))
                            else:
                                rvt_status = "success"
                            break

                        progress(
                            90 + _attempt * 3,
                            f"Revit warnings — correcting (round {_attempt + 1}/3)…",
                        )

                        # ── Step 1: deterministic pattern-based handler ────────
                        current_recipe, det_actions, unresolved = handle_revit_warnings(
                            revit_warnings, current_recipe
                        )
                        if det_actions:
                            logger.info(
                                f"Deterministic corrections: {len(det_actions)} fix(es) — "
                                + ", ".join(det_actions[:3])
                                + (" …" if len(det_actions) > 3 else "")
                            )
                            emit(observer.warn(job_id, "revit_deterministic_corrections", {
                                "attempt": _attempt + 1,
                                "actions": det_actions,
                            }))
                            with open(transaction_path, "w") as f:
                                json.dump(current_recipe, f)

                            if not unresolved:
                                # All warnings handled — retry Revit without AI call
                                continue

                        # ── Step 2: AI for remaining unresolved warnings ───────
                        warnings_for_ai = unresolved if det_actions else revit_warnings
                        corrections = await self.semantic_ai.analyze_revit_warnings(
                            warnings_for_ai, current_recipe
                        )
                        if not corrections.get("corrections"):
                            logger.info(
                                "AI found no actionable corrections for Revit warnings "
                                f"— proceeding with current RVT: {warnings_for_ai}"
                            )
                            rvt_warnings_final = revit_warnings
                            rvt_status = "warnings_accepted"
                            emit(observer.warn(job_id, "revit_warnings", {
                                "attempts":        _attempt + 1,
                                "warnings":        revit_warnings,
                                "ai_corrections":  "none_actionable",
                                "det_actions":     det_actions,
                            }))
                            break

                        logger.info(
                            f"AI correction summary: {corrections.get('summary')} "
                            f"({len(corrections['corrections'])} change(s))"
                        )
                        current_recipe = self._apply_revit_corrections(
                            current_recipe, corrections
                        )
                        # Persist the combined (deterministic + AI) corrections
                        with open(transaction_path, "w") as f:
                            json.dump(current_recipe, f)

            except Exception as rvt_err:
                import traceback
                logger.warning(
                    f"RVT export skipped — {type(rvt_err).__name__}: {rvt_err}\n"
                    f"{traceback.format_exc()}"
                )
                rvt_status = "failed"
                emit(observer.warn(job_id, "rvt_export_failed", {
                    "error_type": type(rvt_err).__name__,
                    "message": str(rvt_err),
                }))

            emit(observer.stage_completed(job_id, 9, {
                "gltf": gltf_out,
                "rvt": rvt_path,
                "rvt_status": rvt_status,
            }))

            progress(100, "Complete!")
            logger.info(
                f"✅ Pipeline complete — glTF: {gltf_out} | RVT: {rvt_path or 'skipped'} ({rvt_status})"
            )

            result = {
                "job_id":     job_id,
                "status":     "completed",
                "files":      {"rvt": rvt_path, "gltf": gltf_out},
                "rvt_status": rvt_status,
                "stats":      {
                    "method":                secure_context.get("method"),
                    "dpi":                   safe_dpi,
                    "element_count":         len(refined_detections),
                    "yolo_detections":       len(col_dets),
                    "grid_source":           grid_info["source"],
                    "grid_lines":            f"{len(grid_info['x_lines_px'])}V × {len(grid_info['y_lines_px'])}H",
                    "has_grid":              grid_info["has_grid"],
                    "is_scanned":            is_scanned,
                    "grid_confidence":       grid_info.get("grid_confidence", 0.0),
                    "grid_confidence_label": grid_info.get("grid_confidence_label", "Unknown"),
                    "intelligence_valid":    sum(1 for d in _column_dets if d.get("is_valid", True)) if _column_dets else 0,
                    "intelligence_flagged":  sum(1 for d in _column_dets if not d.get("is_valid", True)) if _column_dets else 0,
                    "validation_warnings":   validation_warnings,
                    "vision_diff":           vision_diff,
                    "rvt_warnings":          rvt_warnings_final,
                },
            }
            emit(observer.job_completed(job_id, result))
            return result

        except Exception as e:
            import traceback
            logger.error(
                f"Pipeline failed: {type(e).__name__}: {e}\n"
                + traceback.format_exc()
            )
            emit(observer.error(job_id, type(e).__name__, {"message": str(e)}))
            raise
        finally:
            monitor.stop()

    # ── Helpers ───────────────────────────────────────────────────────────────

    async def _run_agent_export(
        self,
        recipe: dict,
        job_id: str,
        progress_fn: Callable[[int, str], None],
        pdf_filename: str = "",
    ) -> tuple[str | None, dict | None]:
        """
        P6: Use the Claude MCP agent to build the Revit model step-by-step.

        Called when USE_AGENT_BUILDER=true.  Falls back to (None, None) on
        any error so the pipeline still delivers the glTF to the user.

        Returns
        -------
        (rvt_path, vision_diff)
            rvt_path    — path to the saved .rvt file, or None on failure
            vision_diff — structured accuracy report from VisionComparator,
                          or None if the comparison could not run
        """
        try:
            from agents.revit_agent import RevitAgent
        except ImportError as e:
            logger.warning(f"RevitAgent import failed ({e}) — falling back to batch export")
            rvt_path, _ = await self.rvt_exporter.export(
                f"data/models/rvt/{job_id}_transaction.json", job_id, pdf_filename
            )
            return rvt_path, None

        progress_fn(89, "Agent builder: Claude is placing Revit elements…")

        def _on_agent_progress(msg: str):
            progress_fn(90, f"Agent: {msg}")

        agent = RevitAgent()
        result = await agent.run(recipe, job_id, on_progress=_on_agent_progress)

        if result["status"] != "done":
            logger.warning(
                f"Agent export failed after {result['turns']} turns: {result.get('error')}"
            )
            return None, None

        logger.info(
            f"Agent export complete — {result['placed_count']} elements placed, "
            f"{result['turns']} turns, rvt={result['rvt_path']}"
        )

        # ── Closed-loop vision comparison ─────────────────────────────────────
        # Export the Revit floor plan view and compare with the original render
        # to detect missing / misplaced elements.
        vision_diff = None
        session_id  = result.get("session_id")   # populated if agent kept session open
        original_render = f"data/jobs/{job_id}/render.jpg"

        if session_id:
            # Session still open — request the floor plan image before closing
            try:
                progress_fn(95, "Vision comparison: exporting Revit floor plan…")
                from services.revit_client import RevitClient
                rc = RevitClient()
                revit_png = await rc.export_floor_plan_view(session_id)
                progress_fn(96, "Vision comparison: comparing with original PDF…")
                vision_diff = await self.vision_cmp.compare(
                    original_image_path=original_render,
                    revit_png_bytes=revit_png,
                    job_id=job_id,
                )
                score = vision_diff.get("match_score")
                logger.info(f"Vision diff complete — match_score={score}")
            except Exception as ve:
                logger.warning(f"Vision comparison skipped: {ve}")

        return result["rvt_path"], vision_diff

    async def _v5_stamp_columns(
        self,
        recipe:           dict,
        overall_grid_info: dict,
        enlarged_results: list,
        joints_00:        list,
        job_id:           str,
        vector_data:      dict | None = None,
        image_data:       dict | None = None,
    ) -> list[dict]:
        """v5 Phase 4 stamp pass: copy (label, shape, dim_x, dim_y, diameter)
        from the four enlarged-quadrant pages onto the canonical -00 column
        recipe entries via the cross-page mapper. Returns the list of
        review-entry dicts (label_missing + label_conflict cases) to be
        written to ``data/models/rvt/{job_id}_review.json``.

        Inputs ``enlarged_results`` and ``joints_00`` are produced in Stage
        3b (right after the -00 detection agents finish); this method only
        does column-block work — pair policy + cross-page mapping + recipe
        stamping.

        When ``vector_data`` and ``image_data`` are supplied, runs a Pass-A
        vector-path validation: drops canonical YOLO detections at grid
        intersections that have no column-shape vector path drawn there
        (slab voids, stair openings, schedule cells the YOLO mistook for
        columns). Real columns are kept whether they're filled or just
        outlined.
        """
        cols = recipe.get("columns", [])
        if not cols:
            return []

        # Snapshot pre-stamp self-sufficiency *before* the mapper mutates
        # type_mark: a column the -00 column_annotator already labelled
        # doesn't need an enlarged-page hit to be kept. Drop filter below
        # honours this flag so partial-batch uploads don't discard real
        # columns just because their quadrant page wasn't supplied.
        for c in cols:
            if c.get("type_mark"):
                mark_overall_labelled(c)

        # v4's geometry_generator Y-flips column locations to Revit's Y-up
        # convention (line 449 of geometry_generator.py). The cross-page
        # mapper works in the image-down convention that GridDetector and
        # the enlarged extractor produce, so we have to undo the flip
        # before matching, then redo it for the review entries.
        total_y_mm = grid_total_y_mm(overall_grid_info)

        canonical = [
            {
                "center_mm": (
                    float(c.get("location", {}).get("x", 0.0)),
                    total_y_mm - float(c.get("location", {}).get("y", 0.0)),
                ),
                "bbox_px": (),
            }
            for c in cols
        ]

        # Surface joints in the recipe so the glTF exporter can render them
        # as red lines on the floor plane. `polyline_mm` uses the same
        # `{"x", "y"}` dict shape as `grids[].start/end` so the exporter can
        # reuse `_axis_box_mesh` without an adapter. Y-flipped image-down
        # → Revit-Y-up to match the rest of the recipe's location convention.
        recipe["construction_joints"] = [
            {
                "label_text":  j.label_text,
                "polyline_mm": [
                    {"x": float(x), "y": _to_revit_y(y, total_y_mm)}
                    for x, y in j.polyline_mm
                ],
                "total_mm":    j.total_mm,
            }
            for j in joints_00
        ]

        column_pair_layouts = await detect_column_pair_layouts(
            enlarged_results, joints_00, overall_grid_info,
        )
        self._save_job_checkpoint(
            job_id, "column_pair_layouts.json",
            _dataclass_to_jsonable(column_pair_layouts),
        )

        stamped, review = map_enlarged_to_canonical(
            canonical, overall_grid_info, enlarged_results,
        )

        # Re-flip the mapper's image-down review-entry centres back to
        # Revit Y-up so they line up with the recipe's location.y values.
        for r in review:
            cx, cy = r.center_mm
            r.center_mm = (cx, total_y_mm - cy)

        # The first len(cols) stamped entries correspond 1:1 with cols;
        # any trailing entries were promoted from unbound orphan
        # annotations (YOLO missed the column on -00) and become new
        # recipe columns at the orphan's grid-aligned position.
        for col, sc in zip(cols, stamped):
            _apply_stamp_to_recipe_column(col, sc)

        for sc in stamped[len(cols):]:
            cx, cy = sc.center_mm
            col = {
                "location": {"x": float(cx), "y": total_y_mm - float(cy)},
                "Properties": {},
                "Parameters": {},
            }
            _apply_stamp_to_recipe_column(col, sc)
            cols.append(col)
        recipe["columns"] = cols

        # Apply the column-pair policy to the stamped recipe: replace each
        # back-to-back pair's single canonical with two columns straddling
        # the grid intersection (20 mm gap), snap on-grid one-halves' faces
        # to the perpendicular grid line, flag the off-grid one-halves.
        _apply_column_pair_layouts_to_recipe(
            cols, column_pair_layouts, total_y_mm,
        )

        # Walk -00 vector paths once to correct rectangular column orientation
        # via the actual drawn rect's aspect.
        if vector_data is not None and image_data is not None:
            path_rects = _column_shape_rects(vector_data, image_data, overall_grid_info)

            n_swapped = _correct_rectangular_orientation_via_paths(cols, path_rects)
            if n_swapped:
                logger.info(
                    f"v5 orientation: corrected {n_swapped} rectangular "
                    "column(s) using -00 vector path aspect"
                )

        # Fallback for promoted orphans: the path-rect step above can't
        # help them (no -00 vector path either, since YOLO missed because
        # the path extractor probably missed too).
        n_sib = _match_promoted_orientation_to_siblings(cols)
        if n_sib:
            logger.info(
                f"v5 orientation: copied {n_sib} promoted-orphan column(s) "
                "from nearest same-type sibling"
            )

        # Drop YOLO false positives — columns no annotation source touched.
        # We deliberately keep dim-fallback columns so partial batches don't
        # silently lose real columns; they go to the review queue instead.
        kept = [c for c in cols if _column_survives_drop_filter(c)]
        dropped = len(cols) - len(kept)
        if dropped:
            logger.info(
                f"v5 stamp: dropped {dropped} canonical column(s) without "
                "a v5 type-mark prefix (YOLO false positives or unconfirmed "
                "v4 attributions)"
            )
            recipe["columns"] = kept

        # ── Annotation-presence filter (DRY RUN — logs only) ─────────────
        # Premise: every real column carries a slanted column-callout
        # annotation within one grid bay on the consultant's drawing.
        # Anchors are accumulated from each enlarged page in image-down
        # mm; recipe locations are Revit-Y-up. Y-flip the anchors via
        # `total_y_mm` so the two compare in the same coord system.
        anchors_overall_mm: list[tuple[float, float]] = []
        for er in enlarged_results:
            if er.rejected or not er.slanted_anchors_mm:
                continue
            offset = compute_page_offset(overall_grid_info, er.grid_info)
            if offset is None:
                continue
            dx, dy = offset
            anchors_overall_mm.extend(
                (ax + dx, total_y_mm - (ay + dy))
                for ax, ay in er.slanted_anchors_mm
            )
        x_sp = overall_grid_info.get("x_spacings_mm") or []
        y_sp = overall_grid_info.get("y_spacings_mm") or []
        bay_mm = min(min(x_sp), min(y_sp)) if (x_sp and y_sp) else 8400.0
        logger.info(
            f"v5 annotation filter (DRY RUN): {len(anchors_overall_mm)} "
            f"slanted anchors across {len(enlarged_results)} enlarged pages, "
            f"bay_mm={bay_mm:.0f}, total_y_mm={total_y_mm:.0f}"
        )
        # Precompute once; reused by the filter pass, the placement-
        # confidence stamp below, and the debug dump.
        cols = recipe["columns"]
        nearest_mm = [_nearest_anchor_mm(c, anchors_overall_mm) for c in cols]

        # Stamp placement_confidence on flagged columns only — clean columns
        # are implicit 1.0, so we don't bloat transaction.json's 400+ healthy
        # entries with a redundant field. Also enrich any cross-page-mapper
        # review entry (label_missing / label_conflict) whose centre matches
        # a flagged column, so the review.json carries the same score.
        flagged_lookup: dict[tuple[float, float], float] = {}
        for col, dist in zip(cols, nearest_mm):
            if not col.get("flags"):
                continue
            pc = placement_confidence(col, nearest_mm=dist, bay_mm=bay_mm)
            col[KEY_PLACEMENT_CONFIDENCE] = pc
            loc = col.get("location") or {}
            flagged_lookup[(round(float(loc.get("x", 0.0)), 1),
                            round(float(loc.get("y", 0.0)), 1))] = pc
        for r in review:
            cx, cy = r.center_mm
            pc = flagged_lookup.get((round(cx, 1), round(cy, 1)))
            if pc is None:
                continue
            if r.details is None:
                r.details = {}
            r.details[KEY_PLACEMENT_CONFIDENCE] = pc

        n_far = _annotation_filter_pass(cols, nearest_mm, bay_mm, dry_run=True)
        if n_far:
            logger.info(
                f"v5 annotation filter (DRY RUN): {n_far} column(s) WOULD "
                f"be dropped at bay_mm={bay_mm:.0f} threshold "
                f"(no actual drop yet — review per-column WOULD-DROP lines)"
            )
        # Dump anchors + per-column nearest-distance for visual overlay.
        # Coords are in the same Revit-Y-up frame as recipe locations, so
        # plotting anchors and recipe columns on one canvas verifies the
        # filter's spatial correctness before flipping dry_run off.
        annot_debug_path = Path(f"data/models/rvt/{job_id}_annot_filter.json")
        annot_debug_path.parent.mkdir(parents=True, exist_ok=True)
        with open(annot_debug_path, "w") as f:
            json.dump({
                "bay_mm":     bay_mm,
                "total_y_mm": total_y_mm,
                "n_anchors":  len(anchors_overall_mm),
                "anchors":    [{"x": x, "y": y} for x, y in anchors_overall_mm],
                "columns":    [
                    {
                        "location":   c.get("location"),
                        "type_mark":  c.get("type_mark"),
                        "flags":      c.get("flags"),
                        "nearest_mm": d,
                    }
                    for c, d in zip(recipe.get("columns", []), nearest_mm)
                ],
            }, f, indent=2, default=str)
        logger.info(f"v5 annotation filter debug → {annot_debug_path}")

        return [review_to_dict(r) for r in review]


    @staticmethod
    def _collect_dim_fallback_review(recipe: dict) -> list[dict]:
        """Build review entries for columns whose dimension is a Pass-5
        safe-default guess no v5 stamp rescued. Returns the same shape as
        cross_page_mapper.review_to_dict so the merged entries list is
        homogeneous for the frontend."""
        entries: list[dict] = []
        for idx, c in enumerate(recipe.get("columns", [])):
            flags = c.get("flags") or []
            if FLAG_DIM_FALLBACK not in flags or _has_v5_type_mark(c):
                continue
            loc = c.get("location") or {}
            review = ReviewEntry(
                center_mm=(float(loc.get("x", 0.0)), float(loc.get("y", 0.0))),
                reason=REASON_DIM_FALLBACK,
                primary=None,
                others=[],
                details={
                    "index":     idx,
                    "type_mark": c.get("type_mark"),
                    "width":     c.get("width"),
                    "depth":     c.get("depth"),
                    "shape":     c.get("shape"),
                    KEY_PLACEMENT_CONFIDENCE: c.get(KEY_PLACEMENT_CONFIDENCE),
                    "note":      "Dimension is a structural default (800×800). Confirm or correct in the Edit Panel.",
                },
            )
            entries.append(review_to_dict(review))
        return entries

    def _save_job_checkpoint(self, job_id: str, filename: str, data) -> None:
        """
        Persist intermediate pipeline data to data/jobs/{job_id}/{filename}.

        - .json files: serialised with json.dump (non-serialisable values skipped)
        - .jpg  files: numpy RGB array saved via PIL
        Never raises — checkpoint failures must not abort the pipeline.
        """
        try:
            job_dir = Path(f"data/jobs/{job_id}")
            job_dir.mkdir(parents=True, exist_ok=True)
            dest = job_dir / filename
            if filename.endswith(".json"):
                with open(dest, "w") as f:
                    json.dump(data, f, default=str)
            elif filename.endswith(".jpg"):
                from PIL import Image as _PIL
                _PIL.fromarray(data).save(str(dest), format="JPEG", quality=85)
        except Exception as e:
            logger.warning(f"Checkpoint save failed ({filename}): {e}")

    def _detect_grid(self, vector_data: dict, image_data: dict) -> dict:
        """
        Detect the structural column grid from PDF vector paths.

        The grid line positions and the spacing dimension annotations printed
        on the drawing are the ONLY source of real-world scale.  The scale
        label (e.g. "1:100") is intentionally ignored.
        """
        try:
            grid_info = self.grid_detector.detect(vector_data, image_data)
            logger.info(
                f"Grid detected: {len(grid_info['x_lines_px'])} vertical lines, "
                f"{len(grid_info['y_lines_px'])} horizontal lines "
                f"(source: {grid_info['source']})"
            )
            return grid_info
        except GridDimensionMissingError:
            # Grid lines were found but dimension annotations are missing.
            # Re-raise — BIM generation must NOT proceed without real coordinates.
            raise
        except Exception as e:
            logger.warning(f"Grid detection failed ({e}) — using fallback grid")
            return self.grid_detector._fallback_grid(
                image_data["width"], image_data["height"]
            )

    def _format_for_geometry(self, detections: list) -> dict:
        """
        Convert agent detection dicts (pixel-space) into the structured dict
        that geometry_generator expects.  Positions stay in pixel coords here;
        GeometryGenerator converts them to real-world mm via the grid.

        Structural elements: column, wall, structural_framing, stairs, lift, slab.
        Rooms are retained as a fallback input for slab boundary generation
        when SlabDetectionAgent returns no detections.
        """
        output = {
            "walls":               [],
            "columns":             [],
            "structural_framing":  [],
            "stairs":              [],
            "lifts":               [],
            "slabs":               [],
            "rooms":               [],  # fallback for slab boundary generation
        }

        for det in detections:
            el_type = det.get("type", "").lower().rstrip("s")
            bbox    = det.get("bbox", [0.0, 0.0, 0.0, 0.0])
            if len(bbox) < 4:
                continue

            x1, y1, x2, y2 = bbox[0], bbox[1], bbox[2], bbox[3]
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0
            w  = abs(x2 - x1)
            h  = abs(y2 - y1)

            base = {
                # Preserve YOLO's per-detection id so BIMTranslatorEnricher
                # can match recipe columns to detections after geometry_gen
                # drops some rows.
                "id":         det.get("id"),
                "confidence": det.get("confidence", 0.0),
                "center":     [cx, cy],
                "bbox":       bbox,
            }

            if el_type == "wall":
                # Axis inferred from bounding-box aspect ratio
                if w >= h:
                    endpoints = [[x1, cy], [x2, cy]]
                    thickness = h
                else:
                    endpoints = [[cx, y1], [cx, y2]]
                    thickness = w
                base.update({"endpoints": endpoints, "thickness": thickness})
                output["walls"].append(base)

            elif el_type == "column":
                base["dimensions"] = {"width_px": w, "height_px": h}
                output["columns"].append(base)

            elif el_type == "structural_framing":
                output["structural_framing"].append(base)

            elif el_type == "stair":
                output["stairs"].append(base)

            elif el_type == "lift":
                output["lifts"].append(base)

            elif el_type == "slab":
                output["slabs"].append(base)

            elif el_type == "room":
                output["rooms"].append(base)

        return output

    def _apply_revit_corrections(self, recipe: dict, corrections: dict) -> dict:
        """
        Apply AI-suggested corrections to the transaction recipe dict.

        Each correction item:
          { "element_type": "columns", "element_index": 0,
            "field": "width", "new_value": 400 }

        Only numeric fields on known element types are patched to prevent
        the AI from corrupting structural keys like "level" or "id".
        """
        import copy
        patched = copy.deepcopy(recipe)
        allowed_types  = {"columns", "walls", "structural_framing", "stairs", "lifts", "slabs"}
        numeric_fields = {"width", "depth", "height", "thickness",
                          "elevation", "area_sqm", "sill_height"}

        for corr in corrections.get("corrections", []):
            el_type = corr.get("element_type", "")
            idx     = corr.get("element_index")
            field   = corr.get("field", "")
            value   = corr.get("new_value")

            if el_type not in allowed_types:
                logger.debug(f"Skipping correction for unknown type '{el_type}'")
                continue
            if field not in numeric_fields:
                logger.debug(f"Skipping non-numeric field correction '{field}'")
                continue
            if not isinstance(value, (int, float)):
                continue

            elements = patched.get(el_type, [])
            if isinstance(idx, int) and 0 <= idx < len(elements):
                old = elements[idx].get(field)
                elements[idx][field] = value
                logger.info(
                    f"Correction applied: {el_type}[{idx}].{field} "
                    f"{old} → {value}"
                )

        return patched

    def _validate_recipe(self, recipe: dict) -> list:
        """
        Pre-clash validation: scan the geometry recipe for common structural
        problems before sending to Revit.

        Returns a list of human-readable warning strings (empty → all good).
        Warnings are informational — the pipeline always continues.
        """
        warnings = []

        # ── Columns: minimum 200 mm ──────────────────────────────────────────
        for idx, col in enumerate(recipe.get("columns", [])):
            w = col.get("width", 200)
            d = col.get("depth", 200)
            if w < 200 or d < 200:
                warnings.append(
                    f"Column {idx}: {w:.0f}×{d:.0f} mm is below the 200 mm safe "
                    "minimum for Revit column families — may be auto-deleted."
                )

        # ── Walls: very short walls are likely phantom detections ────────────
        for idx, wall in enumerate(recipe.get("walls", [])):
            sp = wall.get("start_point") or {}
            ep = wall.get("end_point")   or {}
            dx = ep.get("x", 0) - sp.get("x", 0)
            dy = ep.get("y", 0) - sp.get("y", 0)
            length = math.hypot(dx, dy)
            if 0 < length < 100:
                warnings.append(
                    f"Wall {idx}: very short ({length:.0f} mm). "
                    "Possible phantom detection — consider deleting."
                )

        # ── Doors: unusually wide openings may be misclassified walls ───────
        for idx, door in enumerate(recipe.get("doors", [])):
            w = door.get("width", 900)
            if w > 2000:
                warnings.append(
                    f"Door {idx}: width {w:.0f} mm > 2000 mm is unusually large. "
                    "May be misclassified — review in the 3D editor."
                )

        # ── Windows: similarly flag oversized openings ───────────────────────
        for idx, win in enumerate(recipe.get("windows", [])):
            w = win.get("width", 1200)
            if w > 3000:
                warnings.append(
                    f"Window {idx}: width {w:.0f} mm > 3000 mm is unusually large. "
                    "May be misclassified — review in the 3D editor."
                )

        if warnings:
            logger.warning(
                f"Pre-clash validation: {len(warnings)} issue(s) found"
            )
            for w in warnings:
                logger.warning(f"  • {w}")
        else:
            logger.info("Pre-clash validation: no issues found ✓")

        return warnings

    # ------------------------------------------------------------------
    # Human-in-the-loop rebuild (fast path: glTF only; slow path: + RVT)
    # ------------------------------------------------------------------

    async def rebuild_gltf(self, job_id: str) -> str:
        """
        Re-export glTF from the stored recipe after user corrections.
        Fast path — no YOLO, no AI, no Revit call (~1-2 s).
        """
        transaction_path = f"data/models/rvt/{job_id}_transaction.json"
        if not Path(transaction_path).exists():
            raise FileNotFoundError(f"Recipe not found: {transaction_path}")
        with open(transaction_path) as f:
            recipe = json.load(f)
        gltf_path = f"data/models/gltf/{job_id}.glb"
        await self.gltf_exporter.export(recipe, gltf_path)
        logger.info(f"glTF rebuilt for job {job_id}")
        return gltf_path

    async def rebuild_rvt(self, job_id: str, pdf_filename: str = "") -> str:
        """
        Send the (user-corrected) on-disk recipe to the Revit server.
        Slow path — triggers the full Windows Revit build.
        """
        transaction_path = f"data/models/rvt/{job_id}_transaction.json"
        if not Path(transaction_path).exists():
            raise FileNotFoundError(f"Recipe not found: {transaction_path}")
        rvt_path, warnings = await self.rvt_exporter.export(transaction_path, job_id, pdf_filename)
        if warnings:
            logger.warning(f"Revit rebuild warnings for {job_id}: {warnings}")
        logger.info(f"RVT rebuilt for job {job_id}")
        return rvt_path