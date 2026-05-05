"""
Cross-Page Column Mapper (v5 only)
===================================
Stamps (label, shape, dim_x_mm, dim_y_mm, diameter_mm) from the enlarged-
quadrant pages onto the canonical -00 columns by grid-coordinate matching.

Inputs
------
canonical_columns
    Columns extracted by v4's pipeline from the -00 overall plan, already
    converted to -00 grid-mm. Each: {"center_mm": (x, y), "bbox_px": (...)}
overall_grid_info
    v4 GridDetector result for the -00 page (provides x_labels, y_labels,
    x_spacings_mm, y_spacings_mm).
enlarged_results
    List of EnlargedExtractionResult (one per -01..04 page) carrying
    page-local columns and grid_info.

Algorithm (PLAN.md §"Cross-page mapping")
-----------------------------------------
1. Per enlarged page, find one shared axis bubble label with -00 on each
   axis. The mm difference of that shared label IS the page's offset.
2. Translate each labelled enlarged column to -00 grid-mm.
3. For each canonical -00 column, collect every enlarged column whose
   translated centre lies within DEDUPE_TOL_MM = 50 of it.
4. 0 hits → flag label_missing.
   1 hit  → stamp (label, shape, dims).
   ≥2 hits agreeing on every populated field → stamp closest (multi-source
                                                                confirmation).
   ≥2 hits with any disagreement → flag label_conflict, stamp closest as
                                    primary, surface dissenters in review.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

from loguru import logger

from backend.services.enlarged_plan_extractor import (
    EnlargedExtractionResult,
    FLAG_ORPHAN_ANNOTATION,
    LabelledColumn,
    propagate_label_dims,
)

# PLAN spec: 50 mm. In practice each page's GridDetector locates the grid
# bubble pixel positions independently, and the typical disagreement between
# -00 (rendered at ~34 mm/px) and -01..04 (~17 mm/px) is 100–400 mm at the
# bay scale of 8400 mm. 500 mm covers the worst observed drift while
# staying well under half-bay (4200 mm) — a canonical column can never
# accidentally match a neighbouring bay.
DEDUPE_TOL_MM: float = 500.0

# Orphan annotations (label-and-dim text pairs without a YOLO column
# nearby on the enlarged page) sit at the *text* position, not the
# column position — typically half a column width to one bay outside the
# column rectangle. Use a much wider tolerance for them so orphans bind
# to the canonical column they actually describe. Still under half-bay
# so it can't reach a neighbouring grid intersection.
ORPHAN_TOL_MM: float = 2500.0

# Stamped onto every column promoted from an unbound orphan annotation
# (Step 5). Distinct from FLAG_ORPHAN_ANNOTATION (which marks the
# enlarged-page synthesis): a promoted column has *no* canonical -00
# YOLO detection backing it.
FLAG_PROMOTED_FROM_ORPHAN: str = "promoted_from_orphan"

# Off-grid columns: real columns NOT at a grid intersection (rare —
# typically a structural exception at a stair/lift core). Their position
# can't be snapped to grid; we use the enlarged page's pixel-ratio mm
# value (rounded to a clean 5 mm increment) as the recipe location.
FLAG_OFFGRID: str = "off_grid"

# Threshold for orphan-anchor → nearest-grid-intersection distance.
# Orphan callouts typically sit ~500–1500 mm from the column they label
# (the leader length); anything beyond that means the column itself is
# truly off-grid, not just text-offset.
OFFGRID_ORPHAN_DIST_MM: float = 1500.0


def _round_to_5mm(x: float) -> float:
    """Round mm value to the nearest 5 mm increment (e.g., 1142.9 → 1145)."""
    return round(x / 5.0) * 5.0


def _bbox_crosses_grid_line(
    bbox_px: tuple, grid_info: dict,
) -> bool:
    """True if any X- or Y- grid line passes through `bbox_px`. Real
    columns drawn at grid intersections always have at least one grid
    line crossing their body; columns with no line crossing are off-grid."""
    if not bbox_px or len(bbox_px) < 4:
        return False
    x0, y0, x1, y1 = bbox_px[:4]
    for xl in grid_info.get("x_lines_px") or []:
        if x0 <= xl <= x1:
            return True
    for yl in grid_info.get("y_lines_px") or []:
        if y0 <= yl <= y1:
            return True
    return False


def _grid_axes_mm(grid_info: dict) -> tuple[list[float], list[float]]:
    """Cumulative-sum mm positions along each grid axis (x_lines, y_lines)."""
    xs = list(itertools.accumulate([0.0, *(grid_info.get("x_spacings_mm") or [])]))
    ys = list(itertools.accumulate([0.0, *(grid_info.get("y_spacings_mm") or [])]))
    return xs, ys


def _nearest_grid_distance_mm(
    x_mm: float, y_mm: float, grid_info: dict,
) -> float:
    """Distance from (x_mm, y_mm) to the nearest grid intersection."""
    xs, ys = _grid_axes_mm(grid_info)
    if len(xs) < 2 or len(ys) < 2:
        return 0.0
    nx = min(xs, key=lambda v: abs(v - x_mm))
    ny = min(ys, key=lambda v: abs(v - y_mm))
    return math.hypot(nx - x_mm, ny - y_mm)


def _is_offgrid_enlarged(ec: "LabelledColumn", grid_info: dict) -> bool:
    """Decide whether an enlarged-page labelled column is off-grid.

    YOLO-bound: the bbox spans the actual column body, so we can ask
    "does any grid line cross the bbox?" — no crossing ⇒ off-grid.

    Orphan: bbox_px is a 2-px placeholder around the *text anchor*, so
    the bbox check is meaningless. Fall back to "is the text anchor
    farther from the nearest grid intersection than a typical leader
    length?" — yes ⇒ the column it labels is off-grid.
    """
    is_orphan = FLAG_ORPHAN_ANNOTATION in ec.flags
    if not is_orphan:
        return not _bbox_crosses_grid_line(ec.bbox_px, grid_info)
    cx, cy = ec.center_mm_local
    return _nearest_grid_distance_mm(cx, cy, grid_info) > OFFGRID_ORPHAN_DIST_MM


# ── Result types ────────────────────────────────────────────────────────────

@dataclass
class StampedColumn:
    center_mm:    tuple[float, float]
    bbox_px:      tuple[float, float, float, float]
    label:        str | None = None
    shape:        str | None = None
    dim_x_mm:     float | None = None
    dim_y_mm:     float | None = None
    diameter_mm:  float | None = None
    flags:        list[str] = field(default_factory=list)
    source_pages: list[str] = field(default_factory=list)


@dataclass
class ReviewEntry:
    center_mm: tuple[float, float]
    reason:    str          # "label_missing" | "label_conflict"
    primary:   dict | None
    others:    list[dict]


# ── Page-offset solver ──────────────────────────────────────────────────────

def _label_index_to_mm(label: str, labels: list[str], spacings_mm: list[float]) -> float | None:
    """Return cumulative mm distance from this page's origin to the line
    carrying `label`. Returns None if the label isn't on this page."""
    try:
        idx = labels.index(label)
    except ValueError:
        return None
    return sum(spacings_mm[:idx]) if idx > 0 else 0.0


def _snap_to_grid_intersection(
    x_mm: float, y_mm: float, grid_info: dict,
) -> tuple[float, float]:
    """Snap (x_mm, y_mm) to the nearest grid-line intersection. Returns
    the input unchanged if the grid has no spacings."""
    xs, ys = _grid_axes_mm(grid_info)
    if len(xs) < 2 or len(ys) < 2:
        return x_mm, y_mm
    return (
        min(xs, key=lambda v: abs(v - x_mm)),
        min(ys, key=lambda v: abs(v - y_mm)),
    )


def compute_page_offset(
    overall_grid_info: dict,
    page_grid_info:    dict,
) -> tuple[float, float] | None:
    """Find shared axis labels and return (dx, dy) such that
    page_local_mm + (dx, dy) = overall_mm. None if no overlap on either axis."""
    o_xl = overall_grid_info.get("x_labels", [])
    o_yl = overall_grid_info.get("y_labels", [])
    p_xl = page_grid_info.get("x_labels", [])
    p_yl = page_grid_info.get("y_labels", [])
    o_xs = overall_grid_info.get("x_spacings_mm", [])
    o_ys = overall_grid_info.get("y_spacings_mm", [])
    p_xs = page_grid_info.get("x_spacings_mm", [])
    p_ys = page_grid_info.get("y_spacings_mm", [])

    dx = None
    for lbl in p_xl:
        mm_p = _label_index_to_mm(lbl, p_xl, p_xs)
        mm_o = _label_index_to_mm(lbl, o_xl, o_xs)
        if mm_p is not None and mm_o is not None:
            dx = mm_o - mm_p
            break

    dy = None
    for lbl in p_yl:
        mm_p = _label_index_to_mm(lbl, p_yl, p_ys)
        mm_o = _label_index_to_mm(lbl, o_yl, o_ys)
        if mm_p is not None and mm_o is not None:
            dy = mm_o - mm_p
            break

    if dx is None or dy is None:
        return None
    return dx, dy


# ── Tuple comparison ────────────────────────────────────────────────────────

def _tuple_of(c: LabelledColumn) -> tuple:
    """The fields that define a column's identity for conflict comparison.
    Two columns "agree" iff every populated field matches; an unpopulated
    field on one side never disagrees with a populated field on the other
    (it's just less informative)."""
    return (c.label, c.shape, c.dim_x_mm, c.dim_y_mm, c.diameter_mm)


def _tuples_agree(a: LabelledColumn, b: LabelledColumn) -> bool:
    """True if every field that *both* sides set has the same value."""
    pairs = [
        (a.label,       b.label),
        (a.shape,       b.shape),
        (a.dim_x_mm,    b.dim_x_mm),
        (a.dim_y_mm,    b.dim_y_mm),
        (a.diameter_mm, b.diameter_mm),
    ]
    for av, bv in pairs:
        if av is None or bv is None:
            continue
        if av != bv:
            return False
    return True


def _serialise(c: LabelledColumn, source_page: str, distance_mm: float) -> dict:
    return {
        "label":        c.label,
        "shape":        c.shape,
        "dim_x_mm":     c.dim_x_mm,
        "dim_y_mm":     c.dim_y_mm,
        "diameter_mm":  c.diameter_mm,
        "source_page":  source_page,
        "distance_mm":  round(distance_mm, 2),
        "flags":        list(c.flags),
    }


# ── Main mapper ─────────────────────────────────────────────────────────────

def map_enlarged_to_canonical(
    canonical_columns: list[dict],
    overall_grid_info: dict,
    enlarged_results:  list[EnlargedExtractionResult],
) -> tuple[list[StampedColumn], list[ReviewEntry]]:
    """Stamp enlarged-page (label, shape, dims) onto each canonical -00
    column. Returns the stamped column list plus a review-entry list for
    label_missing and label_conflict cases."""

    # ── Step 0: cross-page label→dim consensus ────────────────────────────
    # The per-page pass inside extract_enlarged already filled label-only
    # columns from any same-label sibling on the same page. Run the same
    # propagation across ALL four pages now, so e.g. a "C9 / 1130 Ø"
    # annotation that only appears on -02 fills every label-only "C9" on
    # -01 / -03 / -04 too. Round columns benefit the most: most instances
    # carry only the type code, only a handful carry the diameter glyph.
    all_enl_cols: list[LabelledColumn] = []
    for er in enlarged_results:
        if not er.rejected:
            all_enl_cols.extend(er.columns)
    n_xpage = propagate_label_dims(all_enl_cols, scope="cross-page")
    if n_xpage:
        logger.info(f"  cross-page consensus: backfilled {n_xpage} columns from sibling labels")

    # ── Step 1-2: translate every enlarged column to overall mm ───────────
    enlarged_global: list[tuple[LabelledColumn, str, tuple[float, float]]] = []
    page_grid_info: dict[str, dict] = {}
    for er in enlarged_results:
        if er.rejected:
            logger.warning(f"  cross-page mapper: skipping rejected page {er.pdf_name} ({er.rejected})")
            continue
        offset = compute_page_offset(overall_grid_info, er.grid_info)
        if offset is None:
            logger.warning(
                f"  cross-page mapper: no shared axis labels between -00 and "
                f"{er.pdf_name} — skipping the page"
            )
            continue
        dx, dy = offset
        logger.info(f"  page-offset {er.pdf_name}: dx={dx:.0f} mm, dy={dy:.0f} mm")
        page_grid_info[er.pdf_name] = er.grid_info
        for c in er.columns:
            gx = c.center_mm_local[0] + dx
            gy = c.center_mm_local[1] + dy
            enlarged_global.append((c, er.pdf_name, (gx, gy)))

    # ── Step 3-4: per-canonical match + stamp + review ────────────────────
    stamped: list[StampedColumn] = []
    review:  list[ReviewEntry]   = []
    bound_enlarged_ids: set[int] = set()
    # Per-enlarged translation lookup so the off-grid override below can
    # recover the precise (gx, gy) without re-scanning enlarged_global.
    ec_pos: dict[int, tuple[float, float]] = {
        id(ec): (gx, gy) for ec, _, (gx, gy) in enlarged_global
    }

    for canon in canonical_columns:
        cx, cy = canon["center_mm"]
        # Collect every enlarged column within tolerance of the canonical
        # centre. Orphan annotations (text-only, no YOLO bbox) get a wider
        # tolerance because the text position is offset from the column —
        # the YOLO-confirmed columns still use the tight DEDUPE_TOL_MM.
        hits: list[tuple[float, LabelledColumn, str]] = []
        for ec, page, (gx, gy) in enlarged_global:
            d = math.hypot(gx - cx, gy - cy)
            is_orphan = FLAG_ORPHAN_ANNOTATION in ec.flags
            tol = ORPHAN_TOL_MM if is_orphan else DEDUPE_TOL_MM
            if d <= tol:
                hits.append((d, ec, page))
                bound_enlarged_ids.add(id(ec))
        hits.sort(key=lambda h: h[0])

        sc = StampedColumn(
            center_mm=(float(cx), float(cy)),
            bbox_px=tuple(canon.get("bbox_px") or ()),
        )

        if not hits:
            sc.flags.append("label_missing")
            stamped.append(sc)
            review.append(ReviewEntry(
                center_mm=(float(cx), float(cy)),
                reason="label_missing",
                primary=None,
                others=[],
            ))
            continue

        # Primary = closest hit; stamp its fields.
        d0, c0, p0 = hits[0]
        sc.label        = c0.label
        sc.shape        = c0.shape
        sc.dim_x_mm     = c0.dim_x_mm
        sc.dim_y_mm     = c0.dim_y_mm
        sc.diameter_mm  = c0.diameter_mm
        sc.flags.extend(c0.flags)
        sc.source_pages.append(p0)

        # Off-grid override: canonical -00 YOLO got snapped to grid
        # upstream; use the enlarged page's pixel-ratio mm (5 mm rounded)
        # instead.
        src_grid = page_grid_info.get(p0) or {}
        if _is_offgrid_enlarged(c0, src_grid):
            gx, gy = ec_pos[id(c0)]
            sc.center_mm = (_round_to_5mm(gx), _round_to_5mm(gy))
            sc.flags.append(FLAG_OFFGRID)

        # Compare every other hit; stash dissenters.
        dissenters: list[dict] = []
        for d, c, p in hits[1:]:
            if _tuples_agree(c0, c):
                if p not in sc.source_pages:
                    sc.source_pages.append(p)
            else:
                dissenters.append(_serialise(c, p, d))

        if dissenters:
            sc.flags.append("label_conflict")
            review.append(ReviewEntry(
                center_mm=(float(cx), float(cy)),
                reason="label_conflict",
                primary=_serialise(c0, p0, d0),
                others=dissenters,
            ))
        stamped.append(sc)

    # ── Step 5: promote unbound enlarged labelled columns ────────────────
    # Off-grid promotees use the enlarged page's pixel-ratio mm (5 mm
    # rounded); grid-aligned ones snap to the nearest grid intersection
    # (the orphan text anchor is offset from the column by a leader
    # length, so the grid line is the authoritative anchor). Cluster
    # within DEDUPE_TOL_MM to merge same-column hits from overlapping
    # quadrants.
    promoted: list[StampedColumn] = []
    for ec, page, (gx, gy) in enlarged_global:
        if id(ec) in bound_enlarged_ids:
            continue
        is_orphan = FLAG_ORPHAN_ANNOTATION in ec.flags
        src_grid = page_grid_info.get(page) or {}
        offgrid = _is_offgrid_enlarged(ec, src_grid)
        if offgrid:
            sx, sy = _round_to_5mm(gx), _round_to_5mm(gy)
        else:
            sx, sy = _snap_to_grid_intersection(gx, gy, overall_grid_info)
        # Already promoted as the same column from another quadrant?
        merged = False
        for sc in promoted:
            px, py = sc.center_mm
            if math.hypot(sx - px, sy - py) <= DEDUPE_TOL_MM:
                if page not in sc.source_pages:
                    sc.source_pages.append(page)
                merged = True
                break
        if merged:
            continue
        flags = [*ec.flags, FLAG_PROMOTED_FROM_ORPHAN]
        if offgrid:
            flags.append(FLAG_OFFGRID)
        sc = StampedColumn(
            center_mm=(float(sx), float(sy)),
            bbox_px=(),
            label=ec.label,
            shape=ec.shape,
            dim_x_mm=ec.dim_x_mm,
            dim_y_mm=ec.dim_y_mm,
            diameter_mm=ec.diameter_mm,
            flags=flags,
            source_pages=[page],
        )
        promoted.append(sc)
    stamped.extend(promoted)

    n_canonical = len(canonical_columns)
    n_lbl = sum(1 for s in stamped if s.label)
    n_dim = sum(1 for s in stamped if s.dim_x_mm or s.diameter_mm)
    n_offgrid = sum(1 for s in stamped if FLAG_OFFGRID in s.flags)
    n_miss = n_confl = 0
    for s in stamped[:n_canonical]:
        if "label_missing"  in s.flags: n_miss  += 1
        if "label_conflict" in s.flags: n_confl += 1
    logger.info(
        f"  cross-page mapper: {n_canonical} canonical columns stamped — "
        f"{n_lbl} labelled, {n_dim} dim'd, {n_miss} label_missing, "
        f"{n_confl} label_conflict, +{len(promoted)} promoted, "
        f"{n_offgrid} off-grid (5 mm rounded)"
    )
    return stamped, review


def review_to_dict(entry: ReviewEntry) -> dict:
    """Serialise a ReviewEntry into JSON-friendly dict for the review file."""
    return {
        "center_mm_x":  round(entry.center_mm[0]),
        "center_mm_y":  round(entry.center_mm[1]),
        "reason":       entry.reason,
        "primary":      entry.primary,
        "others":       entry.others,
    }
