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
   translated centre snaps to the *same grid intersection* as the
   canonical's centre. Bay-precise: drift between -00 and quadrant grid
   info no longer matters — only which bay corner the column lives in.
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
    FLAG_PAIR_HALF,
    LabelledColumn,
    propagate_label_dims,
)

# Used in the Step 5 cluster check between promoted entries: both sides
# are snapped to grid intersections so the only distance values possible
# are 0 (same intersection) or ≥ the smallest grid spacing (different
# intersections). 500 mm trivially distinguishes the two.
DEDUPE_TOL_MM: float = 500.0

# Stamped onto every column promoted from an unbound enlarged labelled
# column (Step 5). Distinct from FLAG_ORPHAN_ANNOTATION (which marks the
# enlarged-page synthesis): a promoted column has *no* canonical -00
# YOLO detection backing it.
FLAG_PROMOTED_FROM_ORPHAN: str = "promoted_from_orphan"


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
    # Annotation dims in consultant's typed order (e.g. 1150, 800 for
    # "H-C9 1150x800") — preserved for the Revit type-name override.
    annot_dim_x_mm: float | None = None
    annot_dim_y_mm: float | None = None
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
    xs = list(itertools.accumulate([0.0, *(grid_info.get("x_spacings_mm") or [])]))
    ys = list(itertools.accumulate([0.0, *(grid_info.get("y_spacings_mm") or [])]))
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


def _pair_half_stamp(ec, page: str, gx: float, gy: float):
    """Build a StampedColumn for a pair-half, carrying its off-grid (gx, gy)
    centre and the consultant-annotation order through verbatim."""
    return StampedColumn(
        center_mm=(float(gx), float(gy)),
        bbox_px=tuple(ec.bbox_px or ()),
        label=ec.label,
        shape=ec.shape,
        dim_x_mm=ec.dim_x_mm,
        dim_y_mm=ec.dim_y_mm,
        diameter_mm=ec.diameter_mm,
        annot_dim_x_mm=ec.annot_dim_x_mm,
        annot_dim_y_mm=ec.annot_dim_y_mm,
        flags=[*ec.flags],
        source_pages=[page],
    )


# ── Tuple comparison ────────────────────────────────────────────────────────

def _tuples_agree(a, b) -> bool:
    """True if every field that *both* sides set has the same value.
    Duck-typed: accepts any object exposing label/shape/dim_x_mm/
    dim_y_mm/diameter_mm (LabelledColumn or StampedColumn)."""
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
        for c in er.columns:
            gx = c.center_mm_local[0] + dx
            gy = c.center_mm_local[1] + dy
            enlarged_global.append((c, er.pdf_name, (gx, gy)))

    # ── Step 3-4: per-canonical match + stamp + review ────────────────────
    # Bay-precise match: both sides snap to the nearest grid intersection;
    # binding fires when they land on the same intersection. Precompute
    # the enlarged snaps once — reused across every canonical iteration.
    enlarged_snap: list[tuple[float, float]] = [
        _snap_to_grid_intersection(gx, gy, overall_grid_info)
        for _, _, (gx, gy) in enlarged_global
    ]
    stamped: list[StampedColumn] = []
    review:  list[ReviewEntry]   = []
    bound_enlarged_ids: set[int] = set()
    pair_buffer: list[StampedColumn] = []

    # Y-flip helper — overall_grid_info's spacings sum to the page height;
    # the mapper works in image-down convention. Translation between the
    # mapper's coords and `enlarged_snap` is identity since the latter is
    # also image-down.
    for canon in canonical_columns:
        cx, cy = canon["center_mm"]
        canon_snap = _snap_to_grid_intersection(cx, cy, overall_grid_info)
        hits: list[tuple[float, LabelledColumn, str, float, float]] = []
        for (ec, page, (gx, gy)), esnap in zip(enlarged_global, enlarged_snap):
            if esnap != canon_snap:
                continue
            hits.append((math.hypot(gx - cx, gy - cy), ec, page, gx, gy))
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

        # Pair-half short-circuit: ≥ 2 same-page agreeing FLAG_PAIR_HALF
        # hits → back-to-back pair. Mark canonical label_missing (drops at
        # v5-prefix filter); the two halves go into pair_buffer.
        halves_by_page: dict[str, list] = {}
        for h in hits:
            if FLAG_PAIR_HALF in h[1].flags:
                halves_by_page.setdefault(h[2], []).append(h)
        pair_hits = next(
            (hs for hs in halves_by_page.values()
             if len(hs) >= 2 and _tuples_agree(hs[0][1], hs[1][1])),
            None,
        )
        if pair_hits is not None:
            for _, ec, page, gx, gy in pair_hits[:2]:
                pair_buffer.append(_pair_half_stamp(ec, page, gx, gy))
            sc.flags.append("label_missing")
            stamped.append(sc)
            continue

        # Primary = closest hit; stamp its fields.
        d0, c0, p0, _, _ = hits[0]
        sc.label          = c0.label
        sc.shape          = c0.shape
        sc.dim_x_mm       = c0.dim_x_mm
        sc.dim_y_mm       = c0.dim_y_mm
        sc.diameter_mm    = c0.diameter_mm
        sc.annot_dim_x_mm = c0.annot_dim_x_mm
        sc.annot_dim_y_mm = c0.annot_dim_y_mm
        sc.flags.extend(c0.flags)
        sc.source_pages.append(p0)

        # Compare every other hit; stash dissenters.
        dissenters: list[dict] = []
        for d, c, p, _, _ in hits[1:]:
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
    # Snap to the nearest -00 grid intersection (over-snap baseline).
    # Cluster within DEDUPE_TOL_MM to merge same-column hits from
    # overlapping quadrants.
    promoted: list[StampedColumn] = []
    for ec, page, (gx, gy) in enlarged_global:
        if id(ec) in bound_enlarged_ids:
            continue
        # Pair halves carry an off-grid centre by construction
        # (grid_x, grid_y ± half_split). Both the grid snap and the
        # tuple-agree dedupe would collapse the two halves onto one
        # point — bypass them and route the half through pair_buffer
        # so it lands at its real offset.
        if FLAG_PAIR_HALF in ec.flags:
            pair_buffer.append(_pair_half_stamp(ec, page, gx, gy))
            continue
        sx, sy = _snap_to_grid_intersection(gx, gy, overall_grid_info)
        # Merge into any identical column at this grid intersection —
        # canonical or earlier-promoted from another quadrant. Position
        # check first (cheap), full-identity check second.
        merged = False
        for sc in itertools.chain(stamped, promoted):
            px, py = sc.center_mm
            if math.hypot(sx - px, sy - py) > DEDUPE_TOL_MM:
                continue
            if not _tuples_agree(sc, ec):
                continue
            if page not in sc.source_pages:
                sc.source_pages.append(page)
            merged = True
            break
        if merged:
            continue
        sc = StampedColumn(
            center_mm=(float(sx), float(sy)),
            bbox_px=(),
            label=ec.label,
            shape=ec.shape,
            dim_x_mm=ec.dim_x_mm,
            dim_y_mm=ec.dim_y_mm,
            diameter_mm=ec.diameter_mm,
            annot_dim_x_mm=ec.annot_dim_x_mm,
            annot_dim_y_mm=ec.annot_dim_y_mm,
            flags=[*ec.flags, FLAG_PROMOTED_FROM_ORPHAN],
            source_pages=[page],
        )
        promoted.append(sc)
    stamped.extend(promoted)
    stamped.extend(pair_buffer)

    n_canonical = len(canonical_columns)
    n_lbl = sum(1 for s in stamped if s.label)
    n_dim = sum(1 for s in stamped if s.dim_x_mm or s.diameter_mm)
    n_miss = n_confl = 0
    for s in stamped[:n_canonical]:
        if "label_missing"  in s.flags: n_miss  += 1
        if "label_conflict" in s.flags: n_confl += 1
    logger.info(
        f"  cross-page mapper: {n_canonical} canonical columns stamped — "
        f"{n_lbl} labelled, {n_dim} dim'd, {n_miss} label_missing, "
        f"{n_confl} label_conflict, +{len(promoted)} promoted, "
        f"+{len(pair_buffer)} pair-halves"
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
