"""v5 Stage 6.6 column stamp pass + supporting helpers.

Moved verbatim from `backend/services/core/orchestrator.py` during the
column-consolidation refactor (Phase 3). The public entrypoint is
`apply_stamp_pass(recipe, ...)` — the orchestrator now calls this
instead of running the work inline.

A follow-up /simplify pass will decompose the 240-line `apply_stamp_pass`
into smaller named functions (apply_pair_policy, apply_cross_page_stamp,
correct_orientation, drop_false_positives, score_placement_confidence,
…); the verbatim move is intentional so any regression here is purely a
relocation bug, not a semantic refactor bug.

Helpers in this module are otherwise unchanged from their orchestrator
form — see commit history for the pre-move location.
"""

import dataclasses
import enum
import json
import math
from pathlib import Path
from typing import Callable

from loguru import logger

from backend.services.columns.flags import (
    FLAG_DIM_FALLBACK,
    FLAG_OVERALL_LABELLED,
    FLAG_REVIEW_REQUIRED,
    mark_overall_labelled,
    mark_review,
    unmark_dim_fallback,
)
from backend.services.columns.geometry import (
    RECT_COLUMN_FAMILY,
    format_column_symbol,
    rect_type_name,
)
from backend.services.columns.scoring import (
    KEY_PLACEMENT_CONFIDENCE,
    placement_confidence,
)
from backend.services.columns.pair_policy import (
    ColumnPairLayouts,
    detect_column_pair_layouts,
)
from backend.services.columns.cross_page_mapper import (
    FLAG_PROMOTED_FROM_ORPHAN,
    REASON_DIM_FALLBACK,
    ReviewEntry,
    StampedColumn,
    compute_page_offset,
    map_enlarged_to_canonical,
    review_to_dict,
)
from backend.services.intelligence.grid_coords import grid_total_y_mm


# ── Module-level constants (column-specific tunables) ─────────────────────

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


# ── Coord-system helpers ──────────────────────────────────────────────────

def _to_revit_y(y_image_down: float, total_y_mm: float) -> float:
    """-00 image-Y-down → Revit-Y-up. Both `pixel_to_world` and the
    column_pair_policy output use image-down; recipe locations are Y-up."""
    return total_y_mm - y_image_down


# Local copy of orchestrator._dataclass_to_jsonable — avoids a circular
# import between orchestrator and this module. The orchestrator still
# has its own copy for non-column checkpoints (e.g. joints_00 save).
def _dataclass_to_jsonable(obj):
    """Recursively convert a dataclass (or container of dataclasses) into a
    JSON-friendly structure: tuples become lists so json.dumps round-trips."""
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


# ── Type-mark + drop-filter predicates ────────────────────────────────────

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


# ── Recipe-mutation helpers ───────────────────────────────────────────────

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


# ── Path-rect orientation correction ──────────────────────────────────────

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
    # Local import — avoids pulling sanitizer module into this module's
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


# ── Annotation-presence filter ────────────────────────────────────────────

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


# ── Public entry point ────────────────────────────────────────────────────

async def apply_stamp_pass(
    recipe:           dict,
    overall_grid_info: dict,
    enlarged_results: list,
    joints_00:        list,
    job_id:           str,
    *,
    checkpoint:       Callable[[str, str, object], None],
    vector_data:      dict | None = None,
    image_data:       dict | None = None,
) -> list[dict]:
    """v5 Phase 4 stamp pass: copy (label, shape, dim_x, dim_y, diameter)
    from the four enlarged-quadrant pages onto the canonical -00 column
    recipe entries via the cross-page mapper. Returns the list of
    review-entry dicts (label_missing + label_conflict cases) to be
    written to ``data/models/rvt/{job_id}_review.json``.

    `checkpoint` is the orchestrator's `_save_job_checkpoint` bound method
    (passed in so this module doesn't need a back-reference to
    PipelineOrchestrator).

    Inputs ``enlarged_results`` and ``joints_00`` are produced in Stage
    3b (right after the -00 detection agents finish); this function only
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
    checkpoint(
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
