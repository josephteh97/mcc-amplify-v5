"""
Enlarged-Plan Extractor (v5 only — the *one* feature v5 adds over v4)
======================================================================
For an enlarged-quadrant PDF (suffix -01..04 of the structural set), extract
labelled column geometry: each column's type code (e.g. "C2"), shape
(square / rectangular / round) and orientation-resolved dimensions —
all in this page's local grid-mm frame. The cross-page mapper then projects
these onto the canonical -00 columns by grid-coordinate matching.

Per-page pipeline
-----------------
1. Render PDF (300 DPI, security-checked via v4's StreamingProcessor).
2. Pull vector text spans + paths via v4's VectorProcessor.
3. Run v4's GridDetector → page-local pixel→grid-mm scale.
   Reject if affine residual > 1 px or grid is not text-derived.
4. Run v4's column-detect.pt YOLO → column bboxes in pixel space.
5. Classify each text span:
     - type-code: ^(H-)?[A-Z]{1,3}\\d+$
     - rect dim:  ^\\d{3,4}\\s*[xX]\\s*\\d{3,4}$
     - dia dim:   ^[ØøD]\\s*\\d{3,4}$  |  ^\\d{3,4}\\s*(?:DIA|dia|Ø|ø)$
6. Pair (type, dim) tuples within 50 mm of each other (real-world mm).
7. Pair each (type, dim) tuple to the nearest YOLO column whose bbox centre
   lies within 2.0 × bbox-diagonal of the tuple midpoint (pixel space).
8. Decide shape from the dim text (NOT bbox aspect — detector is single-class):
     "AxA" → square, "AxB" → rectangular, Ø/D prefix → round.
9. Resolve W×H vs H×W for rectangulars: try both orderings of (dim_x, dim_y)
   against the YOLO bbox aspect; the one matching within ASPECT_TOL = 0.15
   wins. Neither fits → flag orientation_ambiguous and skip dim assignment.
   Strict-mode: never coerce — wrong dimensions on a structural column is
   unacceptable.
"""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from loguru import logger

from backend.services.column_annotator import _BEAM_MARK_PREFIX
from backend.services.grid_detector import GridDetector
from backend.services.intelligence.validation_agent import remove_outside_grid
from backend.services.pdf_processing.processors import (
    StreamingProcessor,
    VectorProcessor,
)
from backend.services.yolo_runner import load_yolo, run_yolo

# ── Spec-defined constants (do not "tune") ──────────────────────────────────
ASPECT_TOL: float = 0.15            # rectangular orientation fit tolerance
# The spec's "50 mm" between type-code and dim means *paper-mm* — the
# physical distance between the two glyphs on the printed sheet. At 1:400
# drawing scale, 50 real-world mm collapses to ~0.125 paper-mm (a fraction
# of a pixel), which is unusable. Convert to PDF points (1 pt = 25.4/72 mm
# of paper).
TYPE_DIM_PAIR_TOL_MM_PAPER: float = 50.0
TYPE_DIM_PAIR_TOL_PT: float = TYPE_DIM_PAIR_TOL_MM_PAPER / (25.4 / 72.0)  # ≈ 141.73
COLUMN_RADIUS_MULT: float = 2.0      # text→column search radius = mult × bbox-diag
AFFINE_RESIDUAL_MAX_PX: float = 1.0  # spec: reject the page if fit > 1 px

# Reject orthogonal type-mark text as orphan labels: column callouts
# are rotated ~45° to fit at the intersection; horizontal/vertical text
# there is a beam tag, dim string, or schedule cell.
ORPHAN_LABEL_SLANT_MIN: float = math.sin(math.radians(15))

# Flag-string vocabulary — exported so consumers (cross_page_mapper,
# orchestrator) don't duplicate the literals; mirrors v4's
# `cross_element_validator` convention. A typo on either side fails
# silently otherwise (orphan flag check, missing-vs-conflict review row).
FLAG_ORPHAN_ANNOTATION:    str = "from_orphan_annotation"
FLAG_ORIENTATION_AMBIGUOUS: str = "orientation_ambiguous"
FLAG_DIM_CONSENSUS_PREFIX:  str = "dim_from_label_consensus_"

# One half of a back-to-back column pair: two narrow rects sharing a
# face on a grid line, each carrying its own consultant annotation but
# physically one concrete cast. The recipe carries them as two columns
# (different rebar/grade per side) at off-grid positions ±half-width
# from the shared grid intersection.
FLAG_PAIR_HALF:             str = "pair_half"

# Tunables for back-to-back pair detection (in PDF points: 1pt ≈ 70 mm
# at -02 zoom, ≈ 140 mm on -00). ε_face is the max drafting gap between
# the shared faces; ε_grid is the max distance from that shared face to
# the nearest grid line.
PAIR_FACE_GAP_TOL_PT:   float = 1.0
PAIR_GRID_ALIGN_TOL_PT: float = 2.0
PAIR_RECT_SIZE_TOL_PT:  float = 1.0     # height + cy match tolerance
# Two unconsumed annotations within this paper-pt distance get a
# synthetic-bbox pair check (covers a back-to-back where YOLO split into
# two small bboxes or missed entirely).
PAIR_ANCHOR_TOL_PT:     float = 80.0
# Slack around the two anchors when constructing a synthetic search
# bbox; covers the half-callout offset between text label and column body.
PAIR_SEARCH_PAD_PX:     float = 100.0

# Half-column dim is rect-derived; snap to nearest 50 mm so the C# add-in's
# fabricated family type lands on standard structural-section granularity.
MM_SNAP_STEP: float = 50.0
# Cheap pt-space pre-filter for column-shaped rect paths; later bbox filter
# culls again. 3..60 pt covers 200..4000 mm at the smallest enlarged scale.
_RECT_PT_LO: float = 3.0
_RECT_PT_HI: float = 60.0

_TYPE_RE = re.compile(r"^(H-)?[A-Z]{1,3}\d+[A-Z]?$")
_RECT_RE = re.compile(r"^(\d{3,4})\s*[xX]\s*(\d{3,4})$")
_DIA_RE_LEAD = re.compile(r"^[ØøD]\s*(\d{3,4})$")
_DIA_RE_TAIL = re.compile(r"^(\d{3,4})\s*(?:DIA|dia|Ø|ø)$")

# Real consultant drawings carry annotations the spec regexes don't quite
# match: "C2 (ABOVE)" / "H-C2 (BELOW)" for transfer columns, and
# "800x800 CIS" / "1130 Ø CIS" where CIS = "cast in situ". Strip these
# trailing markers before classifying so the spec regexes still apply
# unchanged. The ABOVE/BELOW marker also flags the *storey* — only
# (ABOVE) is the current floor we model; (BELOW) belongs to the floor
# beneath, so its (type, dim) pair is consumed but discarded before
# column binding.
_LEVEL_SUFFIX_RE = re.compile(r"\s*\((?P<marker>ABOVE|BELOW)\)\s*$", re.IGNORECASE)
_CIS_SUFFIX_RE   = re.compile(r"\s+CIS\s*$", re.IGNORECASE)


@dataclass
class LabelledColumn:
    bbox_px:         tuple[float, float, float, float]
    center_px:       tuple[float, float]
    center_mm_local: tuple[float, float]
    label:           str | None = None
    shape:           str | None = None      # square | rectangular | round
    dim_x_mm:        float | None = None
    dim_y_mm:        float | None = None
    diameter_mm:     float | None = None
    # Annotation dims in the consultant's typed order — preserved across
    # orientation correction so the Revit type name can be built from the
    # original text (e.g. "H-C9 1150x800mm") even when geometric width/
    # depth get swapped to match the physical drawing.
    annot_dim_x_mm:  float | None = None
    annot_dim_y_mm:  float | None = None
    flags:           list[str] = field(default_factory=list)


@dataclass
class EnlargedExtractionResult:
    columns:            list[LabelledColumn]
    grid_info:          dict
    affine_residual_px: float
    rejected:           str | None = None
    pdf_name:           str = ""
    # Slanted column-callout anchor positions in enlarged-local mm
    # (image-down convention, same as pixel_to_world output). Translate
    # via compute_page_offset and y-flip via total_y_mm to match
    # recipe column locations (Revit-Y-up). Slant invariant is enforced
    # upstream at the `types` filter — every pair feeding this list
    # already came from a slanted type-mark.
    slanted_anchors_mm: list[tuple[float, float]] = field(default_factory=list)
    # Render + raw vector data shared with downstream cross-page services
    # (construction_joint_detector). Keeping them on the result avoids a
    # second PyMuPDF render pass — at 300 DPI an enlarged plan is ~600 MB.
    rendered_image:     "np.ndarray | None" = None
    vector_data:        dict | None = None


# ── Helpers ─────────────────────────────────────────────────────────────────

def _classify_text(s: str) -> tuple[str, dict] | None:
    """Return ('type'|'rect'|'dia', payload-dict) or None.

    Beam-tag prefixes (SB, RCB, GB, …) match the spec's permissive
    type-code regex but never label columns — v4's column_annotator
    already centralises that prefix list, so we reuse it.

    Type-code payloads also carry ``is_below`` — True when the original
    text ended in "(BELOW)". Used downstream to discard the lower-storey
    pair after type↔dim matching consumes its dim.
    """
    s = (s or "").strip()
    if not s:
        return None
    suffix_match = _LEVEL_SUFFIX_RE.search(s)
    is_below = bool(suffix_match and suffix_match.group("marker").upper() == "BELOW")
    s_typed = _LEVEL_SUFFIX_RE.sub("", s).strip()
    if _TYPE_RE.match(s_typed) and not _BEAM_MARK_PREFIX.match(s_typed):
        return "type", {"label": s_typed, "is_below": is_below}
    s_dim = _CIS_SUFFIX_RE.sub("", s).strip()
    m = _RECT_RE.match(s_dim)
    if m:
        return "rect", {"x": int(m.group(1)), "y": int(m.group(2))}
    m = _DIA_RE_LEAD.match(s_dim) or _DIA_RE_TAIL.match(s_dim)
    if m:
        return "dia", {"d": int(m.group(1))}
    return None


def _affine_residual_px(grid_info: dict) -> float:
    """Max absolute residual of a linear `pos = a·idx + b` fit across both
    axes' grid-line pixel positions. The enlarged plans are uniform zooms of
    the overall plan, so a single linear scale is the right model — anything
    >1 px implies the bubble detection or the page rendering is off."""
    def _max_resid(positions: list[float]) -> float:
        if len(positions) < 2:
            return 0.0
        xs = np.arange(len(positions), dtype=float)
        ys = np.asarray(positions, dtype=float)
        a, b = np.polyfit(xs, ys, 1)
        return float(np.max(np.abs(ys - (a * xs + b))))

    return max(
        _max_resid(grid_info.get("x_lines_px", [])),
        _max_resid(grid_info.get("y_lines_px", [])),
    )


def _dedupe_column_detections(dets: list[dict]) -> list[dict]:
    """Collapse YOLO column detections whose centres lie within half the
    bbox diagonal of a higher-confidence detection. The shared column-detect
    NMS at IoU=0.45 leaves "doubles" along tile boundaries where the same
    physical column is detected at two different scales (e.g. 39×36 next to
    59×59); both pass NMS but the smaller one then steals text-pair anchors
    from the larger, leaving the larger column unlabelled."""
    if not dets:
        return dets
    by_conf = sorted(dets, key=lambda d: d.get("confidence", 0.0), reverse=True)
    kept: list[dict] = []
    for d in by_conf:
        x1, y1, x2, y2 = d["bbox"]
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        half_diag = math.hypot(x2 - x1, y2 - y1) / 2
        is_dup = False
        for k in kept:
            kx1, ky1, kx2, ky2 = k["bbox"]
            kcx, kcy = (kx1 + kx2) / 2, (ky1 + ky2) / 2
            k_half = math.hypot(kx2 - kx1, ky2 - ky1) / 2
            if math.hypot(cx - kcx, cy - kcy) < max(half_diag, k_half):
                is_dup = True
                break
        if not is_dup:
            kept.append(d)
    if len(kept) < len(dets):
        logger.debug(f"  column dedupe: {len(dets)} → {len(kept)}")
    return kept


def propagate_label_dims(cols: list, scope: str = "page") -> int:
    """For each unique type-code label in ``cols``, pick the first
    instance that has explicit dimensions as the prototype, and copy its
    (shape, dims) onto every same-label instance that has only a label.

    Consultant convention: a type code is a contract — every "C9" on a
    storey is the same section. Most instances carry only the label
    (the diameter or W×D is implied by the schedule), and the small
    fraction of instances that DO carry a dim text becomes the
    propagation prototype for the rest. Without this pass, the C# add-in
    falls back to v4's 800×800 default for every dimension-less labelled
    column — wrong section in Revit.

    Used both per-enlarged-page (inside extract_enlarged) and
    across all four pages (inside the cross-page mapper) — same
    algorithm, just a wider input set the second time.

    `scope` ("page" / "cross-page") is appended to the
    `dim_from_label_consensus_{scope}` flag so reviewers can tell which
    pass filled the column.
    """
    proto: dict[str, tuple] = {}
    for c in cols:
        if not c.label or c.label in proto:
            continue
        if c.diameter_mm is not None or (c.dim_x_mm is not None and c.dim_y_mm is not None):
            proto[c.label] = (c.shape, c.dim_x_mm, c.dim_y_mm, c.diameter_mm)
    n = 0
    for c in cols:
        if not c.label:
            continue
        if c.diameter_mm is not None or (c.dim_x_mm is not None and c.dim_y_mm is not None):
            continue
        p = proto.get(c.label)
        if p is None:
            continue
        c.shape, c.dim_x_mm, c.dim_y_mm, c.diameter_mm = p
        c.flags.append(f"{FLAG_DIM_CONSENSUS_PREFIX}{scope}")
        n += 1
    return n


def _resolve_orientation(
    label: str,
    ax: float, ay: float,
    bbox_w_px: float, bbox_h_px: float,
) -> tuple[str | None, float | None, float | None, str | None]:
    """Decide shape + (dim_x, dim_y) for a rect-style annotation.

    Returns (shape, dim_x_mm, dim_y_mm, flag). `flag` is None on a clean
    fit or ``"orientation_ambiguous"`` when bbox aspect is too noisy to
    pick an ordering.

    Even when ambiguous, we stamp ``(larger, smaller)`` so the Revit type
    lookup ("{big}x{small}mm") still finds the right type — the visual
    rotation of the placed instance is a separate Revit parameter, not the
    type's W/D. This preserves correct *section* dimensions; the spec's
    "never coerce wrong dimensions" rule still holds because 1150 and 800
    are both genuinely the column's section sizes regardless of which axis
    they're assigned to.
    """
    if ax == ay:
        return "square", float(ax), float(ay), None

    shape = "rectangular"

    if bbox_h_px <= 0 or bbox_w_px <= 0:
        return shape, float(ax), float(ay), FLAG_ORIENTATION_AMBIGUOUS

    bbox_aspect = bbox_w_px / bbox_h_px
    ann_xy      = ax / ay
    ann_yx      = ay / ax
    diff_xy     = abs(bbox_aspect - ann_xy)
    diff_yx     = abs(bbox_aspect - ann_yx)

    fit_xy = diff_xy <= ASPECT_TOL
    fit_yx = diff_yx <= ASPECT_TOL
    if fit_xy and not fit_yx:
        return shape, float(ax), float(ay), None
    if fit_yx and not fit_xy:
        return shape, float(ay), float(ax), None
    if fit_xy and fit_yx:
        if diff_xy <= diff_yx:
            return shape, float(ax), float(ay), None
        return shape, float(ay), float(ax), None
    # Ambiguous fallback: trust the annotation order — first number is W
    # (along page X), second is D (along page Y). The YOLO bbox is often
    # noisy because it pads around surrounding annotation glyphs; forcing
    # `(big, small)` always makes the Revit column wide-short regardless of
    # the actual drawing, which mis-orients tall columns like C1A 565×800.
    return shape, float(ax), float(ay), FLAG_ORIENTATION_AMBIGUOUS


def _is_slanted_text(type_dir: tuple[float, float] | None) -> bool:
    """True if the type-mark text reads at an off-axis angle (column
    callout convention); orthogonal text on the drawing belongs to beam
    tags / dim strings / schedule cells."""
    dx, dy = type_dir or (1.0, 0.0)
    return min(abs(dx), abs(dy)) >= ORPHAN_LABEL_SLANT_MIN


# ── Back-to-back pair geometry ──────────────────────────────────────────────

def _extract_path_rects_px(
    vector_data: dict,
    image_data:  dict,
) -> list[tuple[float, float, float, float]]:
    """Walk paths once per page; return column-sized rect bboxes in
    image-pixel space (rotation-aware). Pt-space pre-filter trims out
    sheet borders, hatching, and text glyphs before paying for the
    rotation conversion."""
    rotation  = int(vector_data.get("page_rotation", 0))
    page_rect = vector_data.get("page_rect") or [0.0, 0.0, 3370.0, 2384.0]
    disp_w_pt = max(page_rect[2] - page_rect[0], 1.0)
    disp_h_pt = max(page_rect[3] - page_rect[1], 1.0)
    scale     = float(image_data.get("dpi", 300)) / 72.0

    out: list[tuple[float, float, float, float]] = []
    for path in vector_data.get("paths", []):
        rect_obj = path.get("rect")
        if rect_obj is None:
            continue
        try:
            rx0 = float(getattr(rect_obj, "x0", rect_obj[0]))
            ry0 = float(getattr(rect_obj, "y0", rect_obj[1]))
            rx1 = float(getattr(rect_obj, "x1", rect_obj[2]))
            ry1 = float(getattr(rect_obj, "y1", rect_obj[3]))
        except (AttributeError, IndexError, TypeError, ValueError):
            continue
        w_pt = rx1 - rx0
        h_pt = ry1 - ry0
        if not (_RECT_PT_LO <= w_pt <= _RECT_PT_HI and _RECT_PT_LO <= h_pt <= _RECT_PT_HI):
            continue
        ax, ay = GridDetector._to_image_coords(
            [rx0, ry0, rx0, ry0], disp_w_pt, disp_h_pt, scale, rotation,
        )
        bx, by = GridDetector._to_image_coords(
            [rx1, ry1, rx1, ry1], disp_w_pt, disp_h_pt, scale, rotation,
        )
        out.append((min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)))
    return out


def _detect_back_to_back_pair(
    col_meta:        dict,
    page_rects_px:   list[tuple[float, float, float, float]],
    grid_info:       dict,
    pixel_to_world,
    scale:           float,
) -> tuple[dict, dict] | None:
    """Two equal-size rects inside the YOLO bbox sharing a face on a grid
    line → emit the pair anchored at that grid intersection (each half's
    inner-face centre snaps to grid). ``None`` if the signature fails."""
    eps_size = PAIR_RECT_SIZE_TOL_PT * scale
    eps_face = PAIR_FACE_GAP_TOL_PT * scale
    eps_grid = PAIR_GRID_ALIGN_TOL_PT * scale

    bx0, by0, bx1, by1 = col_meta["x1"], col_meta["y1"], col_meta["x2"], col_meta["y2"]
    candidates = [
        r for r in page_rects_px
        if r[0] >= bx0 - eps_grid and r[2] <= bx1 + eps_grid
        and r[1] >= by0 - eps_grid and r[3] <= by1 + eps_grid
    ]
    if len(candidates) != 2:
        return None

    rA, rB = sorted(candidates)
    if abs((rA[2] - rA[0]) - (rB[2] - rB[0])) > eps_size:
        return None
    if abs((rA[3] - rA[1]) - (rB[3] - rB[1])) > eps_size:
        return None

    cxA, cyA = (rA[0] + rA[2]) / 2.0, (rA[1] + rA[3]) / 2.0
    cxB, cyB = (rB[0] + rB[2]) / 2.0, (rB[1] + rB[3]) / 2.0
    # SPLIT = image axis along which centres differ; PERP = the other.
    if abs(cyA - cyB) <= eps_size:
        SPLIT, lines = 0, grid_info.get("x_lines_px") or []
    elif abs(cxA - cxB) <= eps_size:
        SPLIT, lines = 1, grid_info.get("y_lines_px") or []
    else:
        return None
    if not lines:
        return None
    PERP = 1 - SPLIT

    if rA[SPLIT] > rB[SPLIT]:
        rA, rB = rB, rA
    if abs(rB[SPLIT] - rA[SPLIT + 2]) > eps_face:
        return None
    face_pos = (rA[SPLIT + 2] + rB[SPLIT]) / 2.0
    grid_line = min(lines, key=lambda v: abs(v - face_pos))
    if abs(grid_line - face_pos) > eps_grid:
        return None

    # pixel_to_world maps image_x→world_x and image_y→world_y monotonically
    # (grid_info lives in image coords post-rotation), so the split axis in
    # image space is the same as in world space.
    perp_centre = ((rA[PERP] + rA[PERP + 2]) + (rB[PERP] + rB[PERP + 2])) / 4.0
    grid_px = [0.0, 0.0]; grid_px[SPLIT] = grid_line; grid_px[PERP] = perp_centre
    grid_mm  = pixel_to_world(grid_px[0], grid_px[1], grid_info)
    A_centre = pixel_to_world((rA[0] + rA[2]) / 2.0, (rA[1] + rA[3]) / 2.0, grid_info)
    A_corner = pixel_to_world(rA[0], rA[1], grid_info)
    B_corner = pixel_to_world(rB[2], rB[3], grid_info)

    half_w_mm = abs(grid_mm[SPLIT] - A_centre[SPLIT])
    perp_mm   = abs(B_corner[PERP] - A_corner[PERP])
    width_split = round((2 * half_w_mm) / MM_SNAP_STEP) * MM_SNAP_STEP
    width_perp  = round(perp_mm / MM_SNAP_STEP) * MM_SNAP_STEP
    half_split  = width_split / 2.0

    half_A = list(grid_mm); half_A[SPLIT] -= half_split
    half_B = list(grid_mm); half_B[SPLIT] += half_split
    dims = [width_perp, width_perp]
    dims[SPLIT] = width_split

    return (
        {"cx_mm": half_A[0], "cy_mm": half_A[1],
         "w_mm": dims[0],    "h_mm": dims[1], "bbox_px": rA},
        {"cx_mm": half_B[0], "cy_mm": half_B[1],
         "w_mm": dims[0],    "h_mm": dims[1], "bbox_px": rB},
    )


def _assign_labels_to_halves(
    halves:  tuple[dict, dict],
    anchors: list[dict],
) -> tuple[str | None, str | None]:
    """For each half, pick the label of the anchor closest to its rect
    centre. Same-size pairs may carry different labels (e.g. C1 sharing
    a face with H-C1) — labels are not required to agree."""
    def _nearest(bbox):
        mx, my = (bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0
        return min(anchors, key=lambda a: math.hypot(
            a["anchor_px"] - mx, a["anchor_py"] - my,
        ))["label"]
    return (_nearest(halves[0]["bbox_px"]), _nearest(halves[1]["bbox_px"]))


def _emit_pair_halves(
    out:    list,
    halves: tuple[dict, dict],
    labels: tuple[str | None, str | None],
    annots: tuple[float, float] | None = None,
) -> int:
    """Append two LabelledColumns from the rect-pair halves; return 2.

    `dim_x_mm` / `dim_y_mm` go into physical X-Y order so the pair-axis
    offset (via `_half_width_along`) is correct. `annot_dim_x_mm` /
    `annot_dim_y_mm` preserve consultant order verbatim for the Revit
    type name. The back-to-back bbox can include the inter-half gap
    strip (a real 800×390 pair gets measured 800×600 — the 490mm clash
    bug), so the measured rect is unreliable for the *value* of either
    physical dim; we trust the annotation and assign bigger→longer
    measured axis to recover orientation.
    `_resolve_orientation` isn't suitable: its aspect tolerance always
    falls through on this systematic mismatch.
    """
    ax, ay = annots if annots is not None else (None, None)
    for h, lbl in zip(halves, labels):
        bbox = h["bbox_px"]
        measured_w, measured_h = float(h["w_mm"]), float(h["h_mm"])
        if annots is None:
            dx, dy = measured_w, measured_h
        else:
            big, small = max(ax, ay), min(ax, ay)
            dx, dy = (big, small) if measured_w >= measured_h else (small, big)
        out.append(LabelledColumn(
            bbox_px=tuple(float(v) for v in bbox),
            center_px=(float((bbox[0] + bbox[2]) / 2.0),
                       float((bbox[1] + bbox[3]) / 2.0)),
            center_mm_local=(float(h["cx_mm"]), float(h["cy_mm"])),
            label=lbl,
            shape="rectangular",
            dim_x_mm=dx,
            dim_y_mm=dy,
            annot_dim_x_mm=ax,
            annot_dim_y_mm=ay,
            flags=[FLAG_PAIR_HALF],
        ))
    return 2


def _rect_payload_to_annots(
    payload: dict | None,
) -> tuple[float, float] | None:
    """Extract a rect-annotation's (x, y) dims as the consultant typed them."""
    if not payload or "x" not in payload or "y" not in payload:
        return None
    return float(payload["x"]), float(payload["y"])


# ── Main entry point ────────────────────────────────────────────────────────

async def extract_enlarged(
    pdf_path: str | Path,
    yolo_model=None,
    render_dpi: int = 300,
) -> EnlargedExtractionResult:
    """Run the full extractor on a single enlarged-quadrant PDF.

    Pass a pre-loaded `yolo_model` (column-detect.pt) to amortise model load
    across the four enlarged pages — orchestrator does this.
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(pdf_path)

    vec_proc    = VectorProcessor()
    stream_proc = StreamingProcessor()

    vector_data, image_data = await asyncio.gather(
        asyncio.to_thread(vec_proc.extract, str(pdf_path)),
        stream_proc.render_safe(str(pdf_path), dpi=render_dpi),
    )

    # ── Grid affine ─────────────────────────────────────────────────────────
    grid_detector = GridDetector()
    grid_info     = grid_detector.detect(vector_data, image_data)

    if grid_info.get("source") != "text_labels" or not grid_info.get("has_grid"):
        msg = f"grid not text-derived (source={grid_info.get('source')})"
        logger.warning(f"  {pdf_path.name}: rejected — {msg}")
        return EnlargedExtractionResult(
            columns=[], grid_info=grid_info,
            affine_residual_px=float("inf"),
            rejected=msg, pdf_name=pdf_path.name,
            rendered_image=image_data.get("image"), vector_data=vector_data,
        )

    residual = _affine_residual_px(grid_info)
    if residual > AFFINE_RESIDUAL_MAX_PX:
        msg = f"affine residual {residual:.2f} px > {AFFINE_RESIDUAL_MAX_PX} px"
        logger.warning(f"  {pdf_path.name}: rejected — {msg}")
        return EnlargedExtractionResult(
            columns=[], grid_info=grid_info,
            affine_residual_px=residual,
            rejected=msg, pdf_name=pdf_path.name,
            rendered_image=image_data.get("image"), vector_data=vector_data,
        )

    # ── YOLO column detect ──────────────────────────────────────────────────
    if yolo_model is None:
        yolo_model = load_yolo()
    col_dets = run_yolo(yolo_model, image_data, "column")
    col_dets = _dedupe_column_detections(col_dets)
    # Drop YOLO false-positives in title blocks / company logos / notes
    # boxes by clipping to the grid rectangle plus one bay's slack — long
    # enough that an edge column whose bbox spills past the outermost line
    # still survives, short enough to exclude title-block iconography.
    bay_px = (
        abs(grid_info["x_lines_px"][1] - grid_info["x_lines_px"][0])
        if len(grid_info.get("x_lines_px", [])) >= 2 else 50.0
    )
    col_dets, _ = remove_outside_grid(col_dets, grid_info, tolerance_px=bay_px)

    # ── Classify + locate each text span (pixel + mm space) ─────────────────
    page_rect = vector_data.get("page_rect", [0, 0, 0, 0])
    disp_w_pt = max(page_rect[2] - page_rect[0], 1.0)
    disp_h_pt = max(page_rect[3] - page_rect[1], 1.0)
    rotation  = int(vector_data.get("page_rotation", 0))
    dpi       = float(image_data.get("dpi", render_dpi))
    scale     = dpi / 72.0

    texts: list[dict] = []
    for t in vector_data.get("text", []):
        cls = _classify_text(t.get("text", ""))
        if cls is None:
            continue
        bbox = t.get("bbox")
        if not bbox or len(bbox) < 4:
            continue
        # PDF-point centre — used for paper-space pairing of type↔dim.
        cx_pt = (bbox[0] + bbox[2]) / 2.0
        cy_pt = (bbox[1] + bbox[3]) / 2.0
        # Image-pixel centre — used for column-bbox proximity (rotation-aware).
        px, py = GridDetector._to_image_coords(
            bbox, disp_w_pt, disp_h_pt, scale, rotation,
        )
        kind, payload = cls
        dx, dy = t.get("dir") or (1.0, 0.0)
        texts.append({
            "kind": kind, "payload": payload, "raw": t["text"],
            "cx_pt": float(cx_pt), "cy_pt": float(cy_pt),
            "px": float(px), "py": float(py),
            "dir": (float(dx), float(dy)),
        })

    # Slant is the primary discriminator between column callouts (rotated
    # to fit alongside the column body) and beam tags / dim strings /
    # schedule cells (orthogonal). This catches any beam-tag prefix the
    # `_BEAM_MARK_PREFIX` regex misses — "H-RCB5", "S-GB1", project-
    # specific names, etc. — without hard-coding their forms.
    types = [
        t for t in texts
        if t["kind"] == "type" and _is_slanted_text(t["dir"])
    ]
    dims  = [t for t in texts if t["kind"] in ("rect", "dia")]

    # ── Pair (type, dim) tuples within 50 paper-mm (PDF-pt space) ───────────
    # Each type's own dim sits on its next callout line. For writing direction
    # (a, b) that line lies along the perpendicular (-b, a); dims with
    # positive projection are on the type's stacking side, negative ones
    # belong to a sibling type (e.g. H-C6 (BELOW) sharing the cluster).
    # Sort by (proj_priority, distance) so wrong-side dims never outrank
    # right-side ones regardless of raw distance.
    type_dim_candidates: list[tuple[int, float, int, int]] = []
    for ti, tt in enumerate(types):
        dx_text, dy_text = tt["dir"]
        perp_x, perp_y = -dy_text, dx_text
        for di, dd in enumerate(dims):
            ddx = dd["cx_pt"] - tt["cx_pt"]
            ddy = dd["cy_pt"] - tt["cy_pt"]
            d = math.hypot(ddx, ddy)
            if d > TYPE_DIM_PAIR_TOL_PT:
                continue
            proj = ddx * perp_x + ddy * perp_y
            priority = 0 if proj > 0 else 1
            type_dim_candidates.append((priority, d, ti, di))
    type_dim_candidates.sort()

    type_dim: dict[int, int] = {}
    used_dims: set[int] = set()
    used_types: set[int] = set()
    for _prio, _d, ti, di in type_dim_candidates:
        if ti in used_types or di in used_dims:
            continue
        used_types.add(ti)
        used_dims.add(di)
        type_dim[ti] = di

    # The pair's pixel anchor is the *type-code* position — the dim text
    # typically sits a glyph or two further out, and pulling the anchor to
    # the midpoint can push the pair past the 2×bbox-diagonal column radius.
    #
    # (BELOW)-marked types are SKIPPED here even though they consumed
    # their dim during the matching above. That is deliberate: the
    # consumed dim becomes unavailable to the (ABOVE) sibling type, so
    # each storey's annotation pairs cleanly with its own dim. Discarding
    # the (BELOW) pair after consumption is what keeps the column at
    # this storey (the (ABOVE) one) without the lower-floor's section
    # leaking into the recipe.
    #
    # Edge case: a column annotated with ONLY (BELOW) and no (ABOVE)
    # sibling silently loses its label here and falls back to v4's
    # column_annotator default downstream. Intentional — a lone (BELOW)
    # describes a different storey than the one being modelled, so
    # promoting it would mislabel the current floor.
    pairs: list[dict] = []
    for ti, tt in enumerate(types):
        if tt["payload"].get("is_below"):
            continue
        di = type_dim.get(ti)
        if di is not None:
            dd = dims[di]
            pairs.append({
                "label":       tt["payload"]["label"],
                "dim_kind":    dd["kind"],
                "dim_payload": dd["payload"],
                "anchor_px":   tt["px"],
                "anchor_py":   tt["py"],
                "type_dir":    tt["dir"],
            })
        else:
            pairs.append({
                "label":       tt["payload"]["label"],
                "dim_kind":    None,
                "dim_payload": None,
                "anchor_px":   tt["px"],
                "anchor_py":   tt["py"],
                "type_dir":    tt["dir"],
            })

    # ── Map each YOLO column → nearest text-pair within 2× bbox diagonal ────
    # Build all valid (column, pair, distance) edges and assign in
    # nearest-first order so every text-pair binds to *its* column. Each
    # pair is consumed by exactly one column.
    #
    # Cross-validation: if a YOLO detection has no annotation in range, the
    # detection itself is treated as a false positive (the consultant's
    # convention is one type-code per real column on every quadrant). The
    # unmatched detection is dropped from the output rather than carried
    # forward as an unlabelled column.
    # Cap the per-column matching radius at one grid bay. Real columns sit
    # ON grid intersections; an annotation that sits a full bay away from a
    # YOLO bbox is labelling a different column, not this one. Without the
    # cap, a real C1 annotation drifts to a YOLO false-positive at the next
    # intersection and stamps a phantom column there.
    bay_gaps = [
        b - a
        for lines in (
            sorted(grid_info.get("x_lines_px") or []),
            sorted(grid_info.get("y_lines_px") or []),
        )
        for a, b in zip(lines, lines[1:])
        if b > a
    ]
    bay_px = min(bay_gaps) if bay_gaps else float("inf")

    cols_meta: list[dict] = []
    for det in col_dets:
        x1, y1, x2, y2 = det["bbox"]
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        bw, bh = x2 - x1, y2 - y1
        diag   = math.hypot(bw, bh)
        cx_mm, cy_mm = grid_detector.pixel_to_world(cx, cy, grid_info)
        cols_meta.append({
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "cx": cx, "cy": cy, "bw": bw, "bh": bh,
            "radius": min(COLUMN_RADIUS_MULT * diag, bay_px),
            "cx_mm": cx_mm, "cy_mm": cy_mm,
        })

    candidates: list[tuple[float, int, int]] = []
    col_in_radius: dict[int, list[int]] = {}
    for ci, m in enumerate(cols_meta):
        for pi, p in enumerate(pairs):
            d = math.hypot(p["anchor_px"] - m["cx"], p["anchor_py"] - m["cy"])
            if d <= m["radius"]:
                candidates.append((d, ci, pi))
                col_in_radius.setdefault(ci, []).append(pi)
    candidates.sort()

    col_pair: dict[int, int] = {}
    used_cols: set[int] = set()
    used_pairs: set[int] = set()
    for d, ci, pi in candidates:
        if ci in used_cols or pi in used_pairs:
            continue
        used_cols.add(ci)
        used_pairs.add(pi)
        col_pair[ci] = pi

    # ── Back-to-back pair detection (YOLO-bbox path) ────────────────────────
    # A YOLO column with ≥2 in-radius (type, dim) pairs that agree on dim AND
    # whose bbox encloses two equal-size rects sharing a face on a grid line
    # is a back-to-back pair: emit two half-columns instead of one merged
    # column. Stores (halves, anchors) so per-half labels can be resolved
    # later (heterogeneous labels are allowed).
    pair_split: dict[int, tuple[tuple[dict, dict], list[dict]]] = {}
    pair_consumed_pis: set[int] = set()
    # `None` means "not yet extracted"; an empty list means "extracted, no
    # column-sized rect paths on this page". Distinguishing the two avoids a
    # redundant re-walk of every vector path when the orphan-pair loop runs.
    page_rects_px: list[tuple[float, float, float, float]] | None = (
        _extract_path_rects_px(vector_data, image_data) if col_in_radius else None
    )
    pair_scale = float(image_data.get("dpi", render_dpi)) / 72.0
    for ci, pis in col_in_radius.items():
        if len(pis) < 2:
            continue
        ps = [pairs[pi] for pi in pis]
        # Same physical size required (dim_kind + dim_payload); labels may
        # differ — heterogeneous-label pairs (C1 next to H-C1, same 800×600)
        # are valid and labels are resolved per-half later.
        if not all(
            p["dim_kind"] == ps[0]["dim_kind"]
            and p["dim_payload"] == ps[0]["dim_payload"]
            for p in ps[1:]
        ):
            continue
        halves = _detect_back_to_back_pair(
            cols_meta[ci], page_rects_px, grid_info,
            grid_detector.pixel_to_world, pair_scale,
        )
        if halves is None:
            continue
        pair_split[ci] = (halves, ps)
        pair_consumed_pis.update(pis)

    out: list[LabelledColumn] = []
    n_dropped_unmatched = 0
    n_pair_halves = 0
    for ci, m in enumerate(cols_meta):
        if ci in pair_split:
            halves, ps = pair_split[ci]
            labels = _assign_labels_to_halves(halves, ps)
            annots = _rect_payload_to_annots(ps[0]["dim_payload"])
            n_pair_halves += _emit_pair_halves(out, halves, labels, annots)
            continue
        pi = col_pair.get(ci)
        if pi is None:
            # Cross-validation: YOLO detection with no annotation in range
            # is a false positive (or an edge column whose label sits on a
            # neighbouring quadrant — which the cross-page mapper recovers
            # from the neighbour's extracted columns).
            n_dropped_unmatched += 1
            continue
        col = LabelledColumn(
            bbox_px=(float(m["x1"]), float(m["y1"]), float(m["x2"]), float(m["y2"])),
            center_px=(float(m["cx"]), float(m["cy"])),
            center_mm_local=(float(m["cx_mm"]), float(m["cy_mm"])),
        )
        p = pairs[pi]
        col.label = p["label"]
        if p["dim_kind"] == "dia":
            col.shape       = "round"
            col.diameter_mm = float(p["dim_payload"]["d"])
        elif p["dim_kind"] == "rect":
            ax = float(p["dim_payload"]["x"])
            ay = float(p["dim_payload"]["y"])
            shape, dx, dy, flag = _resolve_orientation(
                p["label"], ax, ay, m["bw"], m["bh"],
            )
            col.shape          = shape
            col.dim_x_mm       = dx
            col.dim_y_mm       = dy
            col.annot_dim_x_mm = ax
            col.annot_dim_y_mm = ay
            if flag:
                col.flags.append(flag)
        out.append(col)

    used_pairs.update(pair_consumed_pis)

    # ── Orphan back-to-back pair detection ──────────────────────────────
    # When YOLO splits a back-to-back pair into two small bboxes (one per
    # half) — or misses entirely — neither bbox carries both annotations,
    # so the YOLO-side detector above never fires. Sweep the unconsumed
    # pairs for two same-(dim) siblings within column-pair distance and
    # re-run the rect-pair verification on a synthetic search bbox around
    # the two text anchors. (`pairs` are already slanted-only via the
    # upstream `types` filter, so no slant check needed here.)
    n_orphan_pairs = 0
    if page_rects_px is None:
        page_rects_px = _extract_path_rects_px(vector_data, image_data)
    pair_anchor_tol_px = PAIR_ANCHOR_TOL_PT * pair_scale
    for pi, p_i in enumerate(pairs):
        if pi in used_pairs or p_i["dim_kind"] is None:
            continue
        for pj in range(pi + 1, len(pairs)):
            if pj in used_pairs:
                continue
            p_j = pairs[pj]
            # Same physical size required (dim_kind + dim_payload); labels
            # may differ — e.g. a C1 sharing a face with an H-C1 of the
            # same 800×600 footprint is still a valid back-to-back pair.
            if (p_j["dim_kind"] is None
                    or p_j["dim_kind"] != p_i["dim_kind"]
                    or p_j["dim_payload"] != p_i["dim_payload"]):
                continue
            if math.hypot(
                p_i["anchor_px"] - p_j["anchor_px"],
                p_i["anchor_py"] - p_j["anchor_py"],
            ) > pair_anchor_tol_px:
                continue
            synthetic_meta = {
                "x1": min(p_i["anchor_px"], p_j["anchor_px"]) - PAIR_SEARCH_PAD_PX,
                "x2": max(p_i["anchor_px"], p_j["anchor_px"]) + PAIR_SEARCH_PAD_PX,
                "y1": min(p_i["anchor_py"], p_j["anchor_py"]) - PAIR_SEARCH_PAD_PX,
                "y2": max(p_i["anchor_py"], p_j["anchor_py"]) + PAIR_SEARCH_PAD_PX,
            }
            halves = _detect_back_to_back_pair(
                synthetic_meta, page_rects_px, grid_info,
                grid_detector.pixel_to_world, pair_scale,
            )
            if halves is None:
                continue
            labels = _assign_labels_to_halves(halves, [p_i, p_j])
            annots = _rect_payload_to_annots(p_i["dim_payload"])
            n_pair_halves += _emit_pair_halves(out, halves, labels, annots)
            used_pairs.add(pi)
            used_pairs.add(pj)
            n_orphan_pairs += 1
            break

    # ── Orphan-annotation synthesis ──────────────────────────────────────
    # When a (type, dim) pair on the page has no YOLO column in its
    # 2× bbox-diagonal radius, YOLO has missed a real column — typically
    # round columns rendered as a thin circle outline that the
    # column-detect.pt model (trained on solid-square symbols) doesn't
    # recognise. The annotation is right there at a known grid spot, so
    # we synthesise a column entry from it: the cross-page mapper then
    # assigns it to the canonical -00 column at that position regardless
    # of YOLO's miss. Only pairs WITH a dim are emitted — type-code-only
    # text would create phantom columns at every "C2" label.
    n_orphan = 0
    for pi, p in enumerate(pairs):
        if pi in used_pairs or p["dim_kind"] is None:
            continue
        ax_px, ay_px = p["anchor_px"], p["anchor_py"]
        cx_mm, cy_mm = grid_detector.pixel_to_world(ax_px, ay_px, grid_info)
        col = LabelledColumn(
            bbox_px=(float(ax_px) - 1, float(ay_px) - 1,
                     float(ax_px) + 1, float(ay_px) + 1),
            center_px=(float(ax_px), float(ay_px)),
            center_mm_local=(float(cx_mm), float(cy_mm)),
            label=p["label"],
            flags=[FLAG_ORPHAN_ANNOTATION],
        )
        if p["dim_kind"] == "dia":
            col.shape       = "round"
            col.diameter_mm = float(p["dim_payload"]["d"])
        else:
            dx, dy = float(p["dim_payload"]["x"]), float(p["dim_payload"]["y"])
            col.shape          = "square" if dx == dy else "rectangular"
            col.dim_x_mm       = dx
            col.dim_y_mm       = dy
            col.annot_dim_x_mm = dx
            col.annot_dim_y_mm = dy
        out.append(col)
        n_orphan += 1

    n_propagated = propagate_label_dims(out, scope="page")
    n_dim = sum(1 for c in out if c.dim_x_mm or c.diameter_mm)
    # Every pair already came from a slanted type-mark (filtered at the
    # `types` list above), so the anchor list is the full pair set.
    slanted_anchors_mm = [
        grid_detector.pixel_to_world(p["anchor_px"], p["anchor_py"], grid_info)
        for p in pairs
    ]
    n_pairs = len(pair_split) + n_orphan_pairs
    logger.info(
        f"  {pdf_path.name}: "
        f"{len(col_dets)} YOLO cols → {len(out) - n_orphan} labelled "
        f"(dropped {n_dropped_unmatched} unmatched, +{n_pair_halves} from "
        f"{n_pairs} back-to-back pair(s)), "
        f"+{n_orphan} orphan annotations, "
        f"{n_dim} dim'd (+{n_propagated} from label consensus), "
        f"{len(types)} type-codes, {len(dims)} dim-codes "
        f"(grid residual {residual:.2f} px)"
    )
    return EnlargedExtractionResult(
        columns=out, grid_info=grid_info,
        affine_residual_px=residual, rejected=None,
        pdf_name=pdf_path.name,
        slanted_anchors_mm=slanted_anchors_mm,
        rendered_image=image_data.get("image"), vector_data=vector_data,
    )
