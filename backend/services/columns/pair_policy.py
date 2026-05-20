"""
Column Pair Policy — classify labelled columns sitting on construction joints
into three review buckets and stage their default geometry on the overall (-00)
plan in millimetres.

Pipeline
--------
- Enumerate every labelled column with at least one dimension; map page-local
  centres + bboxes to -00 mm via `compute_page_offset`.
- Drop anything outside the ±JOINT_CORRIDOR_HALF_WIDTH_MM band around every
  joint segment via a Separating-Axis Theorem AABB-vs-OBB test.
- Match same-joint same-page same-dim candidates within PAIR_TWIN_MAX_MM into
  full back-to-back pairs (geometric, independent of any extractor flag).
  Whatever doesn't get paired falls through to the one-half threshold.
- One-half classification + snap:
    * Source rect: body bbox from centroid+dims for normal columns; for
      orphan-annotation columns, a joint-anchored estimate offset from the
      joint foot along the joint normal by the perpendicular half-extent.
    * Find the nearest grid intersection; `d_CS_mm` = column half-extent
      along the dominant displacement axis.
    * On-grid iff `d_CS_mm < D_CS_THRESHOLD_MM`: face sits
      HALF_DEFAULT_GAP_MM short of the perpendicular grid line at that
      intersection; the other axis is centered on the perpendicular grid
      line of the same intersection.
    * Off-grid: face sits HALF_DEFAULT_GAP_MM short of the construction
      joint dashline along the joint normal; the other axis (joint
      tangent direction) is centered on the nearest perpendicular grid
      line. Operator keys in the V/H deltas.
- Full pair: pair-half candidates are matched greedily by minimum centroid
  distance within PAIR_TWIN_MAX_MM, then the midpoint snaps to the nearest
  grid intersection and the two halves sit ±PAIR_DEFAULT_GAP_MM/2 along the
  joint normal.

Every output dataclass represents a row requiring human review — the type
itself signals the bucket (full pair vs on-grid half vs off-grid half) and
the fields to confirm.
"""
from __future__ import annotations

import asyncio
import itertools
import math
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from loguru import logger

from backend.services.columns.cross_page_mapper import compute_page_offset
from backend.services.enlarged_plan_extractor import (
    FLAG_ORPHAN_ANNOTATION,
    FLAG_PAIR_HALF,
    EnlargedExtractionResult,
    LabelledColumn,
)
from backend.services.geometry_generator import _nearest_index
from backend.services.intelligence.grid_coords import (
    bbox_px_to_overall_mm,
    page_xy_grids_mm,
)


class GridAxis(str, Enum):
    """Which axis the perpendicular grid line lies along: 'V' = vertical line
    (column drifted along X), 'H' = horizontal line (column drifted along Y).
    `str` base keeps JSON round-trip identical to the bare letter."""
    V = "V"
    H = "H"

# ── Constants ──────────────────────────────────────────────────────────────

# Full-pair: two halves straddle the joint with this total gap (each half
# offset by half this distance along the joint normal). Review-confirmed.
PAIR_DEFAULT_GAP_MM: float = 20.0
# One-half default gap between the column face and the snap anchor (grid
# line for on-grid, joint dashline for off-grid). The face sits this far
# short of the anchor; the operator confirms visually on the 3D rendering.
HALF_DEFAULT_GAP_MM: float = 10.0

# Pair-half twin gating: two same-joint candidates with identical dims whose
# centroids are closer than this are matched as a back-to-back pair.
# ~one-column-width budget — wide enough for a typical 800-wide pair with a
# 20 mm drafting gap, narrow enough that two columns in separate bays never
# pair up.
PAIR_TWIN_MAX_MM: float = 2500.0

# Joint corridor half-width (±this distance either side of each joint segment
# along its normal). One column bay-width is plenty to catch face-on-joint
# columns without grabbing the next-bay neighbour.
JOINT_CORRIDOR_HALF_WIDTH_MM: float = 4000.0

# On-grid threshold: the column qualifies as on-grid when its half-extent
# along the dominant displacement-to-nearest-intersection axis is below this
# value (i.e. the face nearest the intersection sits close enough to the
# centroid that snapping to the grid won't tear the body off the joint).
D_CS_THRESHOLD_MM: float = 250.0


# ── Public output ─────────────────────────────────────────────────────────
# Every dataclass below is a review row. The type identifies the bucket and
# the fields the operator confirms: ColumnPair → default_gap_mm,
# OneHalfOnGrid → snap_grid_axis/label, OneHalfOffGrid → dx_to_v_grid_mm + dy_to_h_grid_mm.

@dataclass
class GridAxes:
    """Page-local cumulative grid positions + labels, bundled to avoid the
    `(x_mm, y_mm, x_labels, y_labels)` four-tuple repeating in every helper."""
    x_mm:     list[float]
    y_mm:     list[float]
    x_labels: list[str]
    y_labels: list[str]


PerpAxis     = Literal["x", "y"]
PairSide     = Literal["neg", "pos"]
HalfSnapKind = Literal["on_grid", "off_grid"]


@dataclass
class ColumnPair:
    """Back-to-back full pair anchored at a grid intersection on a joint.
    `pair_axis="x"` means halves vary along X (straddle a V grid line);
    `"y"` means halves vary along Y (straddle an H grid line)."""
    page:                 str
    joint_label:          str
    label_a:              str | None
    label_b:              str | None
    dims_a:               tuple[float | None, float | None]
    dims_b:               tuple[float | None, float | None]
    annot_dims_a:         tuple[float | None, float | None]
    annot_dims_b:         tuple[float | None, float | None]
    grid_intersection_mm: tuple[float, float]
    grid_label:           tuple[str, str]          # (V-line label, H-line label)
    half_a_mm:            tuple[float, float]
    half_b_mm:            tuple[float, float]
    pair_axis:            PerpAxis
    default_gap_mm:       float = PAIR_DEFAULT_GAP_MM

    def pair_split_dict(self, side: PairSide) -> dict:
        """Per-half `pair_split` payload — same shape `geometry_generator.py`
        emits for v4 pairs, consumed by `api.routes._apply_pair_split` and the
        red gap-editor in `EditPanel.jsx`."""
        vlabel, hlabel = self.grid_label
        return {
            "axis":        self.pair_axis,
            "side":        side,
            "shared_line": vlabel if self.pair_axis == "x" else hlabel,
            "gap_mm":      self.default_gap_mm,
        }


@dataclass
class HalfSnap:
    """Per-half-column snap anchors persisted on the recipe so an operator
    can override the default gap and have the location re-derived without
    re-running the policy. All coords are -00 image-Y-down (the orchestrator
    flips Y when writing to a recipe `location`)."""
    kind:           HalfSnapKind          # face anchors to grid intersection vs joint foot
    face_anchor:    tuple[float, float]   # grid intersection (on-grid) or joint foot (off-grid)
    normal:         tuple[float, float]   # joint normal pointing away from joint, toward column
    half_perp_mm:   float                 # column half-extent across the joint
    perp_axis:      PerpAxis               # axis the perpendicular grid line locks
    perp_value_mm:  float                 # perpendicular grid-line coord (image-Y-down)
    gap_mm:         float                 # current gap between face and anchor

    def to_recipe_dict(self) -> dict:
        """Serialise to the JSON shape the orchestrator writes onto recipe rows
        (and the PATCH handler reads back via `from_recipe_dict`)."""
        return {
            "kind":          self.kind,
            "face_anchor":   {"x": self.face_anchor[0], "y": self.face_anchor[1]},
            "normal":        {"x": self.normal[0],      "y": self.normal[1]},
            "half_perp_mm":  self.half_perp_mm,
            "perp_axis":     self.perp_axis,
            "perp_value_mm": self.perp_value_mm,
            "gap_mm":        self.gap_mm,
        }

    @classmethod
    def from_recipe_dict(cls, d: dict) -> "HalfSnap":
        fa  = d["face_anchor"]
        nrm = d["normal"]
        return cls(
            kind=d["kind"],
            face_anchor=(float(fa["x"]), float(fa["y"])),
            normal=(float(nrm["x"]), float(nrm["y"])),
            half_perp_mm=float(d["half_perp_mm"]),
            perp_axis=d["perp_axis"],
            perp_value_mm=float(d["perp_value_mm"]),
            gap_mm=float(d["gap_mm"]),
        )

    def derive_centre_mm(self) -> tuple[float, float]:
        """Re-derive the snapped column centroid (-00 image-Y-down) from the
        stored anchors + current `gap_mm`. Face sits `gap_mm` short of
        `face_anchor` along `normal`; the perpendicular axis is locked to
        `perp_value_mm` so the centroid stays centered on the perp grid line.
        Used by both the policy's first-pass snap and the PATCH handler when
        the operator overrides the default gap."""
        fx, fy = self.face_anchor
        nx, ny = self.normal
        cx = fx + nx * (self.half_perp_mm + self.gap_mm)
        cy = fy + ny * (self.half_perp_mm + self.gap_mm)
        if self.perp_axis == "x":
            cx = self.perp_value_mm
        else:
            cy = self.perp_value_mm
        return cx, cy


@dataclass
class OneHalfOnGrid:
    """Single column on a joint near a grid line (`d_CS_mm < D_CS_THRESHOLD_MM`).
    The face sits `HALF_DEFAULT_GAP_MM` short of the perpendicular grid line
    at the nearest grid intersection; the centroid on the other axis lands on
    the perp grid line of the same intersection. The operator confirms the
    gap visually on the 3D rendering. `orig_centre_mm` is the column's
    pre-snap -00 centroid so downstream consumers can locate the existing
    recipe row to mutate (rather than appending a duplicate next to it).
    `half_snap` carries the anchors needed to re-derive the location when
    the operator edits the gap from the UI."""
    page:                 str
    joint_label:          str
    label:                str | None
    dims_mm:              tuple[float | None, float | None]
    orig_centre_mm:       tuple[float, float]
    rect_mm:              tuple[float, float, float, float]   # grid-snapped
    snap_grid_axis:       GridAxis
    snap_grid_label:      str
    half_snap:            HalfSnap


@dataclass
class OneHalfOffGrid:
    """Single column on a joint not near any grid line. The face sits
    `HALF_DEFAULT_GAP_MM` short of the construction joint dashline along the
    joint normal; the centroid on the joint-tangent axis lands on the nearest
    perpendicular grid line. Operator keys in the V/H grid deltas and
    confirms the gap on the 3D rendering. `orig_centre_mm` is the column's
    pre-snap -00 centroid so downstream consumers can locate the existing
    recipe row to mutate (rather than appending a duplicate next to it).
    `half_snap` carries the anchors needed to re-derive the location when
    the operator edits the gap from the UI."""
    page:                  str
    joint_label:           str
    label:                 str | None
    dims_mm:               tuple[float | None, float | None]
    orig_centre_mm:        tuple[float, float]
    rect_mm:               tuple[float, float, float, float]   # joint-snapped
    nearest_v_grid_label:  str
    dx_to_v_grid_mm:       float                                # signed
    nearest_h_grid_label:  str
    dy_to_h_grid_mm:       float
    half_snap:             HalfSnap


@dataclass
class ColumnPairLayouts:
    """Three review buckets emitted by `detect_column_pair_layouts`: full
    back-to-back pairs, on-grid one halves, and off-grid one halves."""
    pairs:            list[ColumnPair]
    on_grid_halves:   list[OneHalfOnGrid]
    off_grid_halves: list[OneHalfOffGrid]


# Internal — a candidate column that survived the joint-corridor test, with
# its attachment metadata bound. Replaces the open-ended dict that previously
# threaded through 6 helpers. `is_pair_half` is intentionally absent: the
# flag-based matcher consumes FLAG_PAIR_HALF candidates BEFORE `_OnJoint` is
# built, so any survivor reaching this stage is by construction unflagged.
@dataclass
class _OnJoint:
    page:          str
    col:           LabelledColumn
    cx_mm_00:      float
    cy_mm_00:      float
    bbox_mm_00:    tuple[float, float, float, float]
    joint_idx:     int
    joint_seg_idx: int
    joint_foot_mm: tuple[float, float]
    joint_label:   str
    tangent:       tuple[float, float]


@dataclass
class _GridDelta:
    """Signed delta from a centre point to the nearest V/H grid line on each
    axis, plus the labels of those nearest lines. Signs follow the centre-
    minus-line convention (positive ⇒ centre is past the line)."""
    v_label: str
    dx_mm:   float
    h_label: str
    dy_mm:   float


# ── Coordinate helpers ────────────────────────────────────────────────────

def _grid_label(labels: list[str], i: int) -> str:
    return labels[i] if 0 <= i < len(labels) else str(i)


# ── Joint geometry helpers ────────────────────────────────────────────────

def _segment_tangents(polyline: list[tuple[float, float]]) -> list[tuple[float, float]]:
    tans: list[tuple[float, float]] = []
    for i in range(len(polyline) - 1):
        vx, vy = polyline[i + 1][0] - polyline[i][0], polyline[i + 1][1] - polyline[i][1]
        n = math.hypot(vx, vy) or 1.0
        tans.append((vx / n, vy / n))
    return tans


def _iter_joint_segments(joints_00, joint_tangents):
    """Yield (start_mm, end_mm, tangent, normal) for every polyline segment."""
    for j, tans in zip(joints_00, joint_tangents):
        poly = j["polyline_mm"]
        for si in range(len(poly) - 1):
            tx, ty = tans[si]
            yield poly[si], poly[si + 1], (tx, ty), (-ty, tx)


def _dist_pt_to_seg(
    px: float, py: float,
    ax: float, ay: float, bx: float, by: float,
) -> tuple[float, tuple[float, float]]:
    dx, dy = bx - ax, by - ay
    sq = dx * dx + dy * dy
    if sq == 0:
        return math.hypot(px - ax, py - ay), (ax, ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / sq))
    qx, qy = ax + t * dx, ay + t * dy
    return math.hypot(px - qx, py - qy), (qx, qy)


def _nearest_joint_attachment(
    cx: float, cy: float, joints_00,
) -> tuple[float, int, int, tuple[float, float]]:
    best = (math.inf, -1, -1, (0.0, 0.0))
    for ji, j in enumerate(joints_00):
        poly = j["polyline_mm"]
        for si in range(len(poly) - 1):
            d, q = _dist_pt_to_seg(cx, cy, *poly[si], *poly[si + 1])
            if d < best[0]:
                best = (d, ji, si, q)
    return best


def _bbox_intersects_joint_corridor(
    bbox_mm: tuple[float, float, float, float],
    joints_00,
    joint_tangents,
    half_width_mm: float = JOINT_CORRIDOR_HALF_WIDTH_MM,
) -> bool:
    """Separating-Axis Theorem: AABB (column bbox) vs OBB (joint segment swept
    ±half_width along its normal). True ⇒ corridor and bbox overlap."""
    x0, y0, x1, y1 = bbox_mm
    bx_lo, bx_hi = min(x0, x1), max(x0, x1)
    by_lo, by_hi = min(y0, y1), max(y0, y1)
    bcx = (bx_lo + bx_hi) / 2; bcy = (by_lo + by_hi) / 2
    bhw = (bx_hi - bx_lo) / 2; bhh = (by_hi - by_lo) / 2
    for (sx, sy), (ex, ey), (tx, ty), (nx, ny) in _iter_joint_segments(joints_00, joint_tangents):
        mcx = (sx + ex) / 2; mcy = (sy + ey) / 2
        ht = math.hypot(ex - sx, ey - sy) / 2
        hn = half_width_mm
        dx, dy = mcx - bcx, mcy - bcy
        separated = False
        for ux, uy in ((1.0, 0.0), (0.0, 1.0), (tx, ty), (nx, ny)):
            r_aabb = abs(bhw * ux) + abs(bhh * uy)
            r_obb  = abs(ht * (tx * ux + ty * uy)) + abs(hn * (nx * ux + ny * uy))
            if abs(dx * ux + dy * uy) > r_aabb + r_obb:
                separated = True
                break
        if not separated:
            return True
    return False


# ── Column-rect helpers ──────────────────────────────────────────────────

def _column_half_extents(col: LabelledColumn) -> tuple[float, float]:
    half_w = (col.dim_x_mm or col.diameter_mm or 0.0) / 2.0
    half_h = (col.dim_y_mm or col.diameter_mm or 0.0) / 2.0
    return half_w, half_h


def _joint_normal_pointing_away(cand: _OnJoint) -> tuple[float, float]:
    """Joint normal pointing AWAY from the joint, towards the column body."""
    tx, ty = cand.tangent
    nx, ny = -ty, tx
    fx, fy = cand.joint_foot_mm
    if (cand.cx_mm_00 - fx) * nx + (cand.cy_mm_00 - fy) * ny < 0:
        nx, ny = -nx, -ny
    return nx, ny


def _rect_from_centre(
    cx: float, cy: float, half_w: float, half_h: float,
) -> tuple[float, float, float, float]:
    """AABB rect tuple `(x0, y0, x1, y1)` built from a centroid + half-extents."""
    return (cx - half_w, cy - half_h, cx + half_w, cy + half_h)


def _column_body_bbox_mm(cand: _OnJoint) -> tuple[float, float, float, float]:
    """Tight column-body rect from -00 centroid + annotated dims. Used as the
    on-joint source rect when the YOLO bbox is trustworthy (i.e. the column
    wasn't recovered from an orphan annotation)."""
    half_w, half_h = _column_half_extents(cand.col)
    return _rect_from_centre(cand.cx_mm_00, cand.cy_mm_00, half_w, half_h)


def _estimate_column_rect(cand: _OnJoint) -> tuple[float, float, float, float]:
    """Source-rect estimator for orphan-annotation columns: offset the joint
    foot along the joint normal by the column's perpendicular half-extent.
    The YOLO centroid is unreliable for these, so we anchor to the joint.
    See `_classify_one_half` for why we use `min(half_w, half_h)` instead of
    projecting onto the joint-normal axis (annotation-order vs physical-order
    dims, resolved later by the orchestrator's path-orientation pass)."""
    nx, ny = _joint_normal_pointing_away(cand)
    half_w, half_h = _column_half_extents(cand.col)
    half_perp = min(half_w, half_h)
    fx, fy = cand.joint_foot_mm
    return _rect_from_centre(fx + nx * half_perp, fy + ny * half_perp, half_w, half_h)


def _one_half_source_rect(cand: _OnJoint) -> tuple[float, float, float, float]:
    if FLAG_ORPHAN_ANNOTATION in cand.col.flags:
        return _estimate_column_rect(cand)
    return _column_body_bbox_mm(cand)


@dataclass
class _GridIntersectionTest:
    centre_mm:          tuple[float, float]
    intersection_mm:    tuple[float, float]
    intersection_idx:   tuple[int, int]        # (ix, iy) into axes.x_mm / axes.y_mm
    d_CS_mm:            float                  # column half-extent along dominant displacement axis


def _centroid_to_grid_intersection(
    rect_mm: tuple[float, float, float, float],
    axes:    GridAxes,
) -> _GridIntersectionTest:
    """Pick the nearest grid intersection to the rect centroid. `d_CS_mm` is
    the column half-extent along the axis carrying the dominant displacement
    to that intersection — small `d_CS_mm` means the face on the intersection
    side sits close to the centroid, so face-snapping won't tear the body off
    the joint (the on-grid classifier)."""
    x0, y0, x1, y1 = rect_mm
    cx = (x0 + x1) / 2; cy = (y0 + y1) / 2
    hw = abs(x1 - x0) / 2; hh = abs(y1 - y0) / 2
    ix = _nearest_index(cx, axes.x_mm)
    iy = _nearest_index(cy, axes.y_mm)
    Ix, Iy = axes.x_mm[ix], axes.y_mm[iy]
    dx, dy = Ix - cx, Iy - cy
    d_CS = hw if abs(dx) >= abs(dy) else hh
    return _GridIntersectionTest(
        centre_mm=(cx, cy),
        intersection_mm=(Ix, Iy),
        intersection_idx=(ix, iy),
        d_CS_mm=d_CS,
    )


def _signed_delta_to_nearest_grid(
    centre_mm: tuple[float, float],
    axes:      GridAxes,
) -> _GridDelta:
    cx, cy = centre_mm
    ix = _nearest_index(cx, axes.x_mm)
    iy = _nearest_index(cy, axes.y_mm)
    return _GridDelta(
        v_label=_grid_label(axes.x_labels, ix), dx_mm=cx - axes.x_mm[ix],
        h_label=_grid_label(axes.y_labels, iy), dy_mm=cy - axes.y_mm[iy],
    )


# ── Candidate enumeration ────────────────────────────────────────────────

def _has_any_dim(col: LabelledColumn) -> bool:
    return col.diameter_mm is not None or col.dim_x_mm or col.dim_y_mm


@dataclass
class _PreJointCandidate:
    page:         str
    col:          LabelledColumn
    cx_mm_00:     float
    cy_mm_00:     float
    bbox_mm_00:   tuple[float, float, float, float]
    is_pair_half: bool   # extractor-confirmed back-to-back via vector rects


def _build_candidates(
    enlarged_results:  list[EnlargedExtractionResult],
    overall_grid_info: dict,
) -> list[_PreJointCandidate]:
    """Enumerate every labelled column with at least one dimension, mapped
    into -00 mm via compute_page_offset."""
    out: list[_PreJointCandidate] = []
    for er in enlarged_results:
        if er.rejected:
            continue
        off = compute_page_offset(overall_grid_info, er.grid_info)
        if off is None:
            logger.debug(f"  {er.pdf_name}: no shared axis labels — skipped")
            continue
        bbox_to_mm = bbox_px_to_overall_mm(er.grid_info, off)
        dx, dy = off
        for col in er.columns:
            if not _has_any_dim(col):
                continue
            out.append(_PreJointCandidate(
                page=er.pdf_name, col=col,
                cx_mm_00=col.center_mm_local[0] + dx,
                cy_mm_00=col.center_mm_local[1] + dy,
                bbox_mm_00=bbox_to_mm(col.bbox_px),
                is_pair_half=FLAG_PAIR_HALF in col.flags,
            ))
    return out


# ── Sync pipeline (CPU-bound; wrapped in asyncio.to_thread) ──────────────

def _classify_one_half(
    c:    _OnJoint,
    axes: GridAxes,
) -> OneHalfOnGrid | OneHalfOffGrid:
    dims_mm = (c.col.dim_x_mm, c.col.dim_y_mm)
    half_w, half_h = _column_half_extents(c.col)
    orig_centre_mm = (c.cx_mm_00, c.cy_mm_00)
    rect = _one_half_source_rect(c)
    test = _centroid_to_grid_intersection(rect, axes)

    # Joint orientation drives which axis the face snaps along; for axis-
    # aligned joints (the only kind the detector currently emits) the
    # dominant component of the tangent is ~±1 and the other ~0.
    nx, ny = _joint_normal_pointing_away(c)
    # Long side runs parallel to the joint, so project across the joint with
    # the SHORT side. `dim_x_mm`/`dim_y_mm` follow annotation order, not
    # physical XY (the orchestrator's path-orientation pass swaps width/depth
    # later), so use `min(half_w, half_h)` rather than projecting onto the
    # joint normal axis.
    half_perp = min(half_w, half_h)
    tx, ty = c.tangent
    joint_horizontal = abs(tx) >= abs(ty)

    if test.d_CS_mm < D_CS_THRESHOLD_MM:
        ix, iy = test.intersection_idx
        Ix, Iy = test.intersection_mm
        if joint_horizontal:
            snap_axis     = GridAxis.H
            snap_label    = _grid_label(axes.y_labels, iy)
            perp_axis: PerpAxis = "x"
            perp_value_mm = Ix
        else:
            snap_axis     = GridAxis.V
            snap_label    = _grid_label(axes.x_labels, ix)
            perp_axis     = "y"
            perp_value_mm = Iy
        half_snap = HalfSnap(
            kind="on_grid", face_anchor=(Ix, Iy), normal=(nx, ny),
            half_perp_mm=half_perp, perp_axis=perp_axis,
            perp_value_mm=perp_value_mm, gap_mm=HALF_DEFAULT_GAP_MM,
        )
        new_cx, new_cy = half_snap.derive_centre_mm()
        return OneHalfOnGrid(
            page=c.page, joint_label=c.joint_label,
            label=c.col.label, dims_mm=dims_mm,
            orig_centre_mm=orig_centre_mm,
            rect_mm=_rect_from_centre(new_cx, new_cy, half_w, half_h),
            snap_grid_axis=snap_axis, snap_grid_label=snap_label,
            half_snap=half_snap,
        )

    fx, fy = c.joint_foot_mm
    par_cx = fx + (half_perp + HALF_DEFAULT_GAP_MM) * nx
    par_cy = fy + (half_perp + HALF_DEFAULT_GAP_MM) * ny
    if joint_horizontal:
        perp_axis: PerpAxis = "x"
        perp_value_mm = axes.x_mm[_nearest_index(par_cx, axes.x_mm)]
    else:
        perp_axis     = "y"
        perp_value_mm = axes.y_mm[_nearest_index(par_cy, axes.y_mm)]
    half_snap = HalfSnap(
        kind="off_grid", face_anchor=(fx, fy), normal=(nx, ny),
        half_perp_mm=half_perp, perp_axis=perp_axis,
        perp_value_mm=perp_value_mm, gap_mm=HALF_DEFAULT_GAP_MM,
    )
    new_cx, new_cy = half_snap.derive_centre_mm()
    snapped = _rect_from_centre(new_cx, new_cy, half_w, half_h)
    delta = _signed_delta_to_nearest_grid((new_cx, new_cy), axes)
    return OneHalfOffGrid(
        page=c.page, joint_label=c.joint_label,
        label=c.col.label, dims_mm=dims_mm,
        orig_centre_mm=orig_centre_mm, rect_mm=snapped,
        nearest_v_grid_label=delta.v_label, dx_to_v_grid_mm=delta.dx_mm,
        nearest_h_grid_label=delta.h_label, dy_to_h_grid_mm=delta.dy_mm,
        half_snap=half_snap,
    )


def _matching_dims(a: LabelledColumn, b: LabelledColumn) -> bool:
    """Two on-joint candidates form a full pair iff they have identical
    physical size — the consultant's back-to-back pairs are "always equally
    spaced" with identical halves. Compares rect dims AND diameter so a
    rectangular column won't pair with a round one of the same footprint."""
    return (a.dim_x_mm == b.dim_x_mm
            and a.dim_y_mm == b.dim_y_mm
            and a.diameter_mm == b.diameter_mm)


def _half_width_along(col: LabelledColumn, nx: float, ny: float) -> float:
    """Half the column body's slab-width along the unit vector (nx, ny).
    AABB-onto-axis projection — valid for any direction; for axis-aligned
    normals it reduces to plain hw or hh. Round columns are direction-
    invariant, so we return the radius."""
    if col.diameter_mm:
        return col.diameter_mm / 2.0
    hw, hh = _column_half_extents(col)
    return abs(nx) * hw + abs(ny) * hh


def _build_pair(
    a: "_PreJointCandidate | _OnJoint",
    b: "_PreJointCandidate | _OnJoint",
    axes: GridAxes, joint_label: str = "",
) -> ColumnPair:
    """Snap the midpoint of two pair-halves to the nearest grid intersection
    and place each half on its own side of the joint line so the **faces**
    of the two halves sit PAIR_DEFAULT_GAP_MM apart (not their centres). The
    joint-normal direction is taken from the line connecting the two source
    centroids — the same axis the extractor's back-to-back detection split
    them on."""
    cx = (a.cx_mm_00 + b.cx_mm_00) / 2
    cy = (a.cy_mm_00 + b.cy_mm_00) / 2
    ix = _nearest_index(cx, axes.x_mm)
    iy = _nearest_index(cy, axes.y_mm)
    snap_x, snap_y = axes.x_mm[ix], axes.y_mm[iy]
    dxn = b.cx_mm_00 - a.cx_mm_00
    dyn = b.cy_mm_00 - a.cy_mm_00
    norm = math.hypot(dxn, dyn) or 1.0
    nx, ny = dxn / norm, dyn / norm
    pair_axis: PerpAxis = "x" if abs(dxn) >= abs(dyn) else "y"
    # Each centre sits half its body-width-along-normal AWAY from the joint
    # line, plus half the gap, so the faces are PAIR_DEFAULT_GAP_MM apart.
    half_gap = PAIR_DEFAULT_GAP_MM / 2.0
    off_a = _half_width_along(a.col, nx, ny) + half_gap
    off_b = _half_width_along(b.col, nx, ny) + half_gap
    return ColumnPair(
        page=a.page, joint_label=joint_label,
        label_a=a.col.label, label_b=b.col.label,
        dims_a=(a.col.dim_x_mm, a.col.dim_y_mm),
        dims_b=(b.col.dim_x_mm, b.col.dim_y_mm),
        annot_dims_a=(a.col.annot_dim_x_mm, a.col.annot_dim_y_mm),
        annot_dims_b=(b.col.annot_dim_x_mm, b.col.annot_dim_y_mm),
        grid_intersection_mm=(snap_x, snap_y),
        grid_label=(_grid_label(axes.x_labels, ix),
                    _grid_label(axes.y_labels, iy)),
        half_a_mm=(snap_x - nx * off_a, snap_y - ny * off_a),
        half_b_mm=(snap_x + nx * off_b, snap_y + ny * off_b),
        pair_axis=pair_axis,
    )


def _greedy_twin_match(
    items,           # list of _PreJointCandidate | _OnJoint
    pair_predicate,  # callable (a, b) -> bool: eligible to consider pairing
    pair_builder,    # callable (a, b) -> ColumnPair
) -> tuple[list[ColumnPair], set[int]]:
    """Greedy global minimum-distance pair matching. Edges where the
    predicate holds and distance ≤ PAIR_TWIN_MAX_MM are sorted shortest
    first; each is committed if neither endpoint is already matched.
    Returns the built pairs plus the set of matched indices in `items`."""
    twin_edges: list[tuple[float, int, int]] = []
    for i, j in itertools.combinations(range(len(items)), 2):
        a, b = items[i], items[j]
        if not pair_predicate(a, b):
            continue
        d = math.hypot(a.cx_mm_00 - b.cx_mm_00, a.cy_mm_00 - b.cy_mm_00)
        if d <= PAIR_TWIN_MAX_MM:
            twin_edges.append((d, i, j))
    twin_edges.sort()
    matched: set[int] = set()
    pairs: list[ColumnPair] = []
    for _, i, j in twin_edges:
        if i in matched or j in matched:
            continue
        matched.add(i); matched.add(j)
        pairs.append(pair_builder(items[i], items[j]))
    return pairs, matched


def _match_flagged_pairs(
    candidates: list[_PreJointCandidate],
    axes:       GridAxes,
) -> tuple[list[ColumnPair], set[int]]:
    """Pair up FLAG_PAIR_HALF candidates by same-page proximity + identical
    dims, no joint required. The extractor's vector-rect detection already
    confirmed the back-to-back signature; we just snap them to the nearest
    grid intersection. Returns the pairs plus the index set of matched
    candidates (in `candidates`) so the caller can route the rest through
    joint-based classification."""
    flagged_idx = [i for i, c in enumerate(candidates) if c.is_pair_half]
    flagged     = [candidates[i] for i in flagged_idx]
    pairs, local_matched = _greedy_twin_match(
        flagged,
        pair_predicate=lambda a, b: a.page == b.page and _matching_dims(a.col, b.col),
        pair_builder=lambda a, b: _build_pair(a, b, axes),
    )
    matched_orig = {flagged_idx[i] for i in local_matched}
    return pairs, matched_orig


def _match_joint_pairs(
    on_joint: list[_OnJoint],
    axes:     GridAxes,
) -> tuple[list[ColumnPair], list[_OnJoint]]:
    """Geometric pair matching among on-joint candidates: same page + same
    joint + matching dims, within PAIR_TWIN_MAX_MM. Used for candidates the
    extractor didn't tag FLAG_PAIR_HALF. Returns matched pairs plus
    unmatched on-joint candidates (the caller routes those to the one-half
    classifier)."""
    pairs, matched = _greedy_twin_match(
        on_joint,
        pair_predicate=lambda a, b: (
            a.page == b.page and a.joint_idx == b.joint_idx
            and _matching_dims(a.col, b.col)
        ),
        # Carry the joint label through — `_OnJoint` and `_PreJointCandidate`
        # share the fields `_build_pair` reads, so duck typing works here.
        pair_builder=lambda a, b: _build_pair(a, b, axes, joint_label=a.joint_label),
    )
    unmatched = [c for i, c in enumerate(on_joint) if i not in matched]
    return pairs, unmatched


def _run_sync(
    enlarged_results:  list[EnlargedExtractionResult],
    joints_00:         list[dict],
    overall_grid_info: dict,
) -> ColumnPairLayouts:
    x_mm, y_mm = page_xy_grids_mm(overall_grid_info)
    axes = GridAxes(
        x_mm=x_mm, y_mm=y_mm,
        x_labels=overall_grid_info.get("x_labels") or [],
        y_labels=overall_grid_info.get("y_labels") or [],
    )

    candidates = _build_candidates(enlarged_results, overall_grid_info)

    # Flag-based pair matching runs first and unconditionally: the extractor's
    # FLAG_PAIR_HALF stamps a column when it already saw two equal vector
    # rects sharing a face on a grid line, so the back-to-back signature is
    # confirmed independently of joint detection. Recovers the case where
    # the joint detector finds nothing (e.g. dashlines not picked up).
    flag_pairs, matched_flag_idx = _match_flagged_pairs(candidates, axes)
    remaining = [c for i, c in enumerate(candidates) if i not in matched_flag_idx]

    if not joints_00:
        logger.info(
            f"column_pair_policy: no joints; {len(flag_pairs)} flag-based "
            f"pair(s) from {len(candidates)} candidates "
            f"(skipping on/off-grid classification — needs joints)"
        )
        return ColumnPairLayouts(
            pairs=flag_pairs, on_grid_halves=[], off_grid_halves=[],
        )

    joint_tangents = [_segment_tangents(j["polyline_mm"]) for j in joints_00]
    on_joint: list[_OnJoint] = []
    for c in remaining:
        if not _bbox_intersects_joint_corridor(c.bbox_mm_00, joints_00, joint_tangents):
            continue
        _, ji, si, foot = _nearest_joint_attachment(c.cx_mm_00, c.cy_mm_00, joints_00)
        on_joint.append(_OnJoint(
            page=c.page, col=c.col,
            cx_mm_00=c.cx_mm_00, cy_mm_00=c.cy_mm_00,
            bbox_mm_00=c.bbox_mm_00,
            joint_idx=ji, joint_seg_idx=si,
            joint_foot_mm=foot,
            joint_label=joints_00[ji]["label_text"],
            tangent=joint_tangents[ji][si],
        ))

    joint_pairs, one_half_cands = _match_joint_pairs(on_joint, axes)

    on_grid:  list[OneHalfOnGrid]  = []
    off_grid: list[OneHalfOffGrid] = []
    for c in one_half_cands:
        classified = _classify_one_half(c, axes)
        if isinstance(classified, OneHalfOnGrid):
            on_grid.append(classified)
        else:
            off_grid.append(classified)

    all_pairs = flag_pairs + joint_pairs
    logger.info(
        f"column_pair_policy: {len(candidates)} candidates → "
        f"{len(flag_pairs)} flag-based + {len(joint_pairs)} joint-based "
        f"pair(s) ({len(on_joint)} on-joint), "
        f"{len(on_grid)} on-grid half/halves, "
        f"{len(off_grid)} off-grid half/halves"
    )
    return ColumnPairLayouts(
        pairs=all_pairs,
        on_grid_halves=on_grid,
        off_grid_halves=off_grid,
    )


# ── Public entrypoint ─────────────────────────────────────────────────────

async def detect_column_pair_layouts(
    enlarged_results:  list[EnlargedExtractionResult],
    joints_00:         list[dict] | list,
    overall_grid_info: dict,
) -> ColumnPairLayouts:
    """Classify on-joint columns into full pairs / on-grid halves / off-grid
    halves with default geometry on -00. All buckets carry review flags."""
    # joints_00 may arrive as either ConstructionJoint dataclasses or as
    # plain dicts (e.g. from the checkpoint JSON); normalise to dict-keyed
    # access so internal helpers can use `j["polyline_mm"]`.
    j_dicts = [
        j if isinstance(j, dict)
        else {
            "label_text":   getattr(j, "label_text", ""),
            "polyline_mm":  list(getattr(j, "polyline_mm", []) or []),
            "total_mm":     float(getattr(j, "total_mm", 0.0)),
            "source_pages": list(getattr(j, "source_pages", []) or []),
        }
        for j in joints_00
    ]
    return await asyncio.to_thread(_run_sync, enlarged_results, j_dicts, overall_grid_info)
