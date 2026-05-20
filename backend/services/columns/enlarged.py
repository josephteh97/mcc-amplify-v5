"""Column-specific parsers consumed by the enlarged-page extraction framework.

The framework (PDF render, YOLO inference, grid-affine residual check,
page rejection, `LabelledColumn` aggregation, `EnlargedExtractionResult`)
lives in `backend/services/enlarged_plan_extractor.py` and is intentionally
element-agnostic. Anything that interprets WHAT the detected boxes mean —
labels, dimensions, pair geometry — is column-specific and lives here.

When beam/slab/etc. element types come online with their own enlarged
extraction needs, the framework will formalize a parser `Protocol` and
this module will be one implementation; `services/beams/enlarged.py` etc.
will be the others. Until then, the framework calls these directly via
import (no Protocol abstraction yet — premature without a second
consumer).

Constants moved alongside their callers — no other code in
`enlarged_plan_extractor` references them after the parser move.
"""


# Rectangular orientation fit tolerance — how loose a fit between bbox
# aspect and annotation aspect counts as "matching" before we fall back
# to annotation-order trust.
ASPECT_TOL: float = 0.15

# Stamped on a column whose dim could be applied via label-consensus
# propagation — the `_{scope}` suffix records whether the prototype was
# found within a single enlarged page or across the cross-page batch.
FLAG_DIM_CONSENSUS_PREFIX: str = "dim_from_label_consensus_"

# Stamped on rectangular columns whose YOLO bbox aspect doesn't cleanly
# match either annotation ordering; the parser still emits (big, small)
# so the Revit type lookup works, but flags the entry for review.
FLAG_ORIENTATION_AMBIGUOUS: str = "orientation_ambiguous"

# Back-to-back-pair detection tolerances (in PDF points, scaled per page
# by the runtime `scale` argument). Each rect's width/height must match
# within `PAIR_RECT_SIZE_TOL_PT`, inner faces must abut within
# `PAIR_FACE_GAP_TOL_PT`, and the shared face must land within
# `PAIR_GRID_ALIGN_TOL_PT` of a grid line.
PAIR_RECT_SIZE_TOL_PT:  float = 1.0
PAIR_FACE_GAP_TOL_PT:   float = 1.0
PAIR_GRID_ALIGN_TOL_PT: float = 2.0

# Snap step used when rounding back-to-back pair half-widths to a sensible
# Revit type-name boundary (50 mm matches the consultants' drawing grid).
MM_SNAP_STEP: float = 50.0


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
