"""Column-specific geometry constants, pure helpers and the recipe builder.

Lives in the columns package; consumed by:
  • columns/pair_policy.py
  • columns/annotator.py
  • columns/stamp_pass.py
  • columns/pipeline.py (Phase 6 — drives `build_column_parameters` via
    `GeometryGenerator._build_column_parameters` and runs the full
    column post-processing chain)
  • geometry_generator.py (single delegate call from `build()`)

`_nearest`/`_nearest_index`/`_x_label`/`_y_label` are NOT re-homed here
because they are used by grid-line building and wall-axis snap inside
`geometry_generator.py`, not just by column code. They stay as
cross-cutting helpers there and are imported into this module.
"""

from typing import Callable, Dict, List, Optional, Tuple

from loguru import logger

# Cross-cutting helpers — single source of truth in geometry_generator.
# Importing here so column code can call them by short names while keeping
# the grid-building / wall code unchanged.
from backend.services.geometry_generator import (  # noqa: F401
    _nearest, _nearest_index, _x_label, _y_label,
)
from backend.services.intelligence.grid_coords import grid_lines_world_mm
from backend.services.columns.flags import FLAG_REVIEW_REQUIRED, mark_review


# ── Constants ────────────────────────────────────────────────────────────

# Concrete-rectangular Revit family name. Single source of truth for the
# stamp/apply paths that emit rectangular columns — the C# add-in's
# GetOrDuplicateSizedType keys on Parameters.Family to pick the template.
RECT_COLUMN_FAMILY: str = "CJY_Concrete-Rectangular-Column"

# Tolerance for the YOLO-bbox grid-intersection containment test that drives
# the off-grid review flag. Pad absorbs minor YOLO bbox tightness drift +
# grid-detection residual.
_OFF_GRID_PAD_MM: float = 50.0

# Step 2 of the on/off-grid column policy: pad the outermost-grid-line
# pixel rectangle by this fraction before dropping YOLO detections that
# fall outside it. Catches sheet borders, schedule rows, title-block
# glyphs without losing columns that sit just past the printed grid.
_MAT_PAD_PCT: float = 0.035

# Default gap (face-to-face, full split) between two back-to-back pair halves.
# Stamped into recipe `pair_split.gap_mm`; EditPanel displays half this value
# (the per-half offset from the shared grid line — what reviewers measure on
# the drawing) and doubles user input on submit.
_PAIR_DEFAULT_GAP_MM: float = 20.0

# Standard SQUARE column section sizes (mm).
# Used as snap targets when no PDF annotation is found for square sections —
# structural engineers specify these standard sizes, so snapping eliminates
# family proliferation caused by YOLO bbox jitter (e.g. 298 → 300 mm).
STANDARD_SQUARE_COLUMN_SIZES = [200, 250, 300, 350, 400, 450, 500, 600, 700, 800, 900, 1000, 1200]

# Standard CIRCULAR column diameters (mm).
STANDARD_CIRCULAR_COLUMN_DIAMETERS = [300, 350, 400, 450, 500, 600, 700, 800, 900, 1000, 1200]

# Columns with aspect ratio within this fractional threshold are treated as square.
# 20% absorbs YOLO bbox noise (e.g. 720×880 reported for a true 800×800).
SQUARE_ASPECT_THRESHOLD = 0.20  # 20%


# ── Pure helpers ─────────────────────────────────────────────────────────

def format_column_symbol(
    shape: str,
    width_mm: float,
    depth_mm: float,
    type_mark: str = "",
) -> str:
    """Build the Revit Type name for a column from its shape and dims.

    Single source of truth for the column FamilySymbol naming used by both
    v4's geometry_generator and v5's stamp pass — the format must match
    the C# add-in's GetOrDuplicateSizedType (revit_server/RevitAddin/App.cs)
    or the type lookup will miss and the add-in will keep duplicating.

    Width and depth are written in *annotation order* (not normalised to
    big-first) so the type name encodes the column's orientation: a
    "565x800mm" type sits 565 along X / 800 along Y; "800x565mm" is the
    rotated equivalent. The C# add-in's `GetOrDuplicateSizedType` honours
    the same convention when it sets the Revit type's b/h parameters from
    the recipe's `width`/`depth`.

    `type_mark` (e.g. "C2", "H-C9") prefixes the size when set so two
    columns with identical sections but different structural labels
    produce *distinct* Revit types.
    """
    prefix = f"{type_mark} " if type_mark else ""
    if shape == "circular":
        return f"{prefix}Φ{int(width_mm)}"
    return f"{prefix}{int(width_mm)}x{int(depth_mm)}mm"


def rect_type_name(
    width_mm: float,
    depth_mm: float,
    type_mark: str,
    annot_x: float | None = None,
    annot_y: float | None = None,
) -> str:
    """Rectangular type name with consultant annotation order preferred —
    "C1 390x800mm" stays verbatim even when physical width-along-X is 800.
    Falls back to physical width × depth when no annotation is captured."""
    tx = float(annot_x) if annot_x is not None else float(width_mm)
    ty = float(annot_y) if annot_y is not None else float(depth_mm)
    return format_column_symbol("rectangular", tx, ty, type_mark)


def normalize_column_dimensions(
    width_mm: float,
    depth_mm: float,
    column_shape: str = "rectangular",
    annotated_dimensions: Optional[Tuple[float, float]] = None,
) -> Tuple[float, float, str]:
    """Normalize column dimensions with shape-specific validation.

    Returns:
        (width_mm, depth_mm, family_suffix)
    """
    # ── Shape-specific validation of annotations ─────────────────────────────
    if annotated_dimensions is not None:
        ann_w, ann_d = annotated_dimensions

        if column_shape == "circular":
            diameter = max(ann_w, ann_d)
            nearest = _nearest(diameter, STANDARD_CIRCULAR_COLUMN_DIAMETERS)
            annotated_dimensions = (float(nearest), float(nearest))
            if nearest != diameter:
                logger.debug(f"[CIRCULAR] diameter={diameter} → snapped to {nearest}")

        elif column_shape == "square":
            if ann_w != ann_d:
                avg = (ann_w + ann_d) / 2
                nearest = _nearest(avg, STANDARD_SQUARE_COLUMN_SIZES)
                annotated_dimensions = (float(nearest), float(nearest))
                logger.debug(f"[SQUARE] {ann_w}x{ann_d} mismatch → corrected to {nearest}x{nearest}")
            else:
                nearest = _nearest(ann_w, STANDARD_SQUARE_COLUMN_SIZES)
                annotated_dimensions = (float(nearest), float(nearest))

        elif column_shape == "rectangular":
            diff = abs(ann_w - ann_d)
            if diff == 0:
                nearest = _nearest(ann_w, STANDARD_SQUARE_COLUMN_SIZES)
                annotated_dimensions = (float(nearest), float(nearest))
                if nearest != ann_w:
                    logger.debug(f"[RECT→SQUARE] {ann_w}x{ann_d} → {nearest}x{nearest}")
            elif diff <= 100:
                avg = (ann_w + ann_d) / 2
                nearest = _nearest(avg, STANDARD_SQUARE_COLUMN_SIZES)
                annotated_dimensions = (float(nearest), float(nearest))
                logger.debug(f"[RECT→SQUARE] {ann_w}x{ann_d} diff={diff}mm → {nearest}x{nearest}")
            else:
                w_rounded = round(ann_w / 50) * 50
                d_rounded = round(ann_d / 50) * 50
                annotated_dimensions = (float(w_rounded), float(d_rounded))
                if w_rounded != ann_w or d_rounded != ann_d:
                    logger.debug(f"[RECTANGULAR] {ann_w}x{ann_d} → {w_rounded}x{d_rounded}")

    # Priority 1: validated annotated dimensions
    if annotated_dimensions is not None:
        ann_w, ann_d = annotated_dimensions
        if ann_w > 0 and ann_d > 0:
            if abs(ann_w - ann_d) < 10:
                size = max(ann_w, ann_d)
                return float(size), float(size), f"RECT{int(size)}x{int(size)}mm"
            return float(ann_w), float(ann_d), f"RECT{int(min(ann_w, ann_d))}x{int(max(ann_w, ann_d))}mm"

    # Priority 2: circular
    if column_shape == "circular":
        diameter = max(width_mm, depth_mm)
        nearest = _nearest(diameter, STANDARD_CIRCULAR_COLUMN_DIAMETERS)
        return float(nearest), float(nearest), f"CIRC{int(nearest)}"

    # Priority 3: square by aspect ratio
    if width_mm > 0 and depth_mm > 0:
        aspect = min(width_mm, depth_mm) / max(width_mm, depth_mm)
    else:
        aspect = 1.0
    if column_shape == "square" or (1.0 - aspect) <= SQUARE_ASPECT_THRESHOLD:
        avg = (width_mm + depth_mm) / 2
        nearest = _nearest(avg, STANDARD_SQUARE_COLUMN_SIZES)
        return float(nearest), float(nearest), f"RECT{int(nearest)}x{int(nearest)}mm"

    # Priority 4: rectangular — round to nearest 50 mm
    w_rounded = round(width_mm / 50) * 50
    d_rounded = round(depth_mm / 50) * 50
    return (
        float(w_rounded),
        float(d_rounded),
        f"RECT{int(min(w_rounded, d_rounded))}x{int(max(w_rounded, d_rounded))}mm",
    )


# ── Stateless column builders (called by GeometryGenerator delegate methods) ─

def snap_or_flag_off_grid(
    cx_mm:   float,
    cy_mm:   float,
    bbox_mm: Tuple[float, float, float, float],
    x_grid:  List[float],
    y_grid:  List[float],
) -> Tuple[float, float, bool]:
    """Silhouette-aware snap. Tests whether the YOLO bbox (Revit-Y-up
    mm) inscribes the nearest grid intersection with `_OFF_GRID_PAD_MM`
    tolerance.

      • Inscribes → on-grid: snap to that intersection.
      • Doesn't  → off-grid: keep YOLO position, return off_grid=True
                             so the recipe can flag for human review.
    """
    if not x_grid or not y_grid:
        return cx_mm, cy_mm, False

    gx = _nearest(cx_mm, x_grid)
    gy = _nearest(cy_mm, y_grid)

    xmin, ymin, xmax, ymax = bbox_mm
    contains = (xmin - _OFF_GRID_PAD_MM <= gx <= xmax + _OFF_GRID_PAD_MM
                and ymin - _OFF_GRID_PAD_MM <= gy <= ymax + _OFF_GRID_PAD_MM)
    if contains:
        return gx, gy, False
    logger.debug(
        f"Off-grid column kept at YOLO mm ({cx_mm:.0f}, {cy_mm:.0f}); "
        f"nearest grid ({gx:.0f}, {gy:.0f}) not inside bbox "
        f"[{xmin:.0f}..{xmax:.0f}, {ymin:.0f}..{ymax:.0f}]"
    )
    return cx_mm, cy_mm, True


def build_pair_entries(
    col:        Dict,
    grid_info:  Dict,
    x_grid_mm:  List[float],
    y_grid_mm:  List[float],
    x_labels:   List[str],
    y_labels:   List[str],
    *,
    px_to_world:         Callable[[float, float, Dict], Tuple[float, float]],
    min_column_mm:       float,
    default_wall_height: float,
    pair_gap_mm:         float = _PAIR_DEFAULT_GAP_MM,
) -> List[Dict]:
    """Split a paired YOLO bbox into two recipe column entries straddling
    the shared grid line. The shared line is the V- or H-line nearest the
    bbox centre on the *pair_axis* — `_attach_pair_annotations` already
    sorted the two annotations in increasing position along that axis.

    Each entry uses ONLY its own annotation's dimensions; the bbox is
    consulted just for centre position and which side of the shared
    grid line the column sits on. Returns a list of two recipe entries
    ready to append to `column_params`.
    """
    annotations = col.get("pair_annotations") or []
    if len(annotations) < 2:
        return []

    center = col.get("center") or [0.0, 0.0]
    cx_mm, cy_mm = px_to_world(center[0], center[1], grid_info)
    gap = pair_gap_mm
    pair_axis = col.get("pair_axis", "x")

    # The shared grid line bisects the gap. For an x-axis pair the
    # bbox spans horizontally, so a V-line (constant x) sits between
    # the two columns; the pair's Y is snapped to the nearest H-line.
    if pair_axis == "x":
        shared_x = _nearest(cx_mm, x_grid_mm) if x_grid_mm else cx_mm
        shared_y = _nearest(cy_mm, y_grid_mm) if y_grid_mm else cy_mm
        shared_line_label = (
            x_labels[_nearest_index(cx_mm, x_grid_mm)]
            if x_grid_mm and _nearest_index(cx_mm, x_grid_mm) < len(x_labels)
            else None
        )
    else:
        shared_x = _nearest(cx_mm, x_grid_mm) if x_grid_mm else cx_mm
        shared_y = _nearest(cy_mm, y_grid_mm) if y_grid_mm else cy_mm
        shared_line_label = (
            y_labels[_nearest_index(cy_mm, y_grid_mm)]
            if y_grid_mm and _nearest_index(cy_mm, y_grid_mm) < len(y_labels)
            else None
        )

    entries = []
    for side_idx, ann in enumerate(annotations[:2]):
        # side 0 = lower coord (west / south of the shared line);
        # side 1 = higher coord. annotation order already matches.
        a_mm = float(ann.get("width_mm")  or min_column_mm)
        b_mm = float(ann.get("depth_mm")  or min_column_mm)
        is_circ = bool(ann.get("is_circular"))
        mark = ann.get("type_mark")

        # Consultants can type "565x800" or "800x565" — neither order
        # tells us which axis is which. For a circular column the
        # two numbers agree. For a rectangular pair the dim along the
        # pair axis is needed to compute the per-column offset, so we
        # assign the SMALLER number along the pair axis (it's the
        # face that abuts the gap) and the LARGER as the depth that
        # extends away from the grid line. Reviewer can swap via the
        # EditPanel width/depth fields if a project ever inverts this.
        along, across = (a_mm, b_mm) if a_mm <= b_mm else (b_mm, a_mm)
        if is_circ:
            along = across = a_mm
        offset = gap / 2.0 + along / 2.0
        sign   = -1.0 if side_idx == 0 else 1.0

        if pair_axis == "x":
            col_cx = shared_x + sign * offset
            col_cy = shared_y
            width_mm, depth_mm = along, across
        else:
            col_cx = shared_x
            col_cy = shared_y + sign * offset
            width_mm, depth_mm = across, along

        shape = "circular" if is_circ else "rectangular"
        width_n, depth_n, family_suffix = normalize_column_dimensions(
            width_mm, depth_mm, column_shape=shape,
            annotated_dimensions=(width_mm, depth_mm),
        )
        family_name = ("CJY_RC Round Column" if shape == "circular"
                       else RECT_COLUMN_FAMILY)
        symbol_name = format_column_symbol(shape, width_n, depth_n, mark or "")
        width_r = round(width_n, 1)
        depth_r = round(depth_n, 1)

        entry = {
            "id":          f"{col.get('id', 'pair')}_p{side_idx}",
            "type_mark":   mark,
            "type_name":   symbol_name,
            "Parameters": {
                "Family":   family_name,
                "Symbol":   symbol_name,
                "Location": {"X": col_cx, "Y": col_cy, "Z": 0.0},
                "Level":    "Level 0",
                "TopLevel": "Level 1",
            },
            "Properties": {
                "Width":    width_r,
                "Depth":    depth_r,
                "Material": col.get("material", "Concrete"),
            },
            "family_type": family_suffix,
            "location":    {"x": col_cx, "y": col_cy, "z": 0.0},
            "width":       width_r,
            "depth":       depth_r,
            "height":      col.get("ceiling_height", default_wall_height),
            "shape":       shape,
            "material":    col.get("material", "Concrete"),
            "level":       "Level 0",
            "top_level":   "Level 1",
            "flags":       [FLAG_REVIEW_REQUIRED],
            "pair_split": {
                "axis":         pair_axis,          # "x" → straddles V-line
                "side":         "neg" if sign < 0 else "pos",
                "shared_line":  shared_line_label,
                "gap_mm":       gap,
            },
        }
        entries.append(entry)
    return entries


# ── Column drop filters (called before the main build loop) ──────────────

def _off_mat_column_ids(
    columns_2d: List[Dict], grid_info: Dict,
) -> set:
    """Ids of YOLO bboxes outside the outermost-grid-line pixel
    rectangle (padded by `_MAT_PAD_PCT`). Caller drops these — sheet
    borders, schedule rows, and title-block glyphs are not columns."""
    x_lines_px = grid_info.get("x_lines_px") or []
    y_lines_px = grid_info.get("y_lines_px") or []
    if not x_lines_px or not y_lines_px:
        return set()
    x0, x1 = min(x_lines_px), max(x_lines_px)
    y0, y1 = min(y_lines_px), max(y_lines_px)
    px = (x1 - x0) * _MAT_PAD_PCT
    py = (y1 - y0) * _MAT_PAD_PCT
    mat_x0, mat_x1 = x0 - px, x1 + px
    mat_y0, mat_y1 = y0 - py, y1 + py

    dropped = set()
    for col in columns_2d:
        bbox = col.get("bbox")
        if not bbox or len(bbox) < 4:
            continue
        bx0, by0, bx1, by1 = bbox[0], bbox[1], bbox[2], bbox[3]
        if not (mat_x0 <= bx0 and bx1 <= mat_x1
                and mat_y0 <= by0 and by1 <= mat_y1):
            dropped.add(col.get("id"))
    if dropped:
        logger.info(
            f"Column drop (off-mat, +{_MAT_PAD_PCT*100:.1f}% pad): "
            f"{len(dropped)} dropped"
        )
    return dropped


def compute_path_centroids_mm(
    vector_data: Dict,
    grid_info:   Dict,
    image_data:  Dict,
) -> List[Tuple[float, float]]:
    """Precompute every PDF vector path's centroid in Revit-Y-up mm.

    Feeds `_no_vector_column_ids`: a YOLO column bbox that contains
    none of these centroids is a model hallucination (CAD-exported
    columns always have some vector geometry vouching for them).

    The conversion uses `intelligence.recipe_sanitizer._make_pt_to_mm`
    — the same affine the sanitizer uses for beam-endpoint snapping —
    so column drops and beam snaps share one source of truth.
    """
    from backend.services.intelligence.recipe_sanitizer import _make_pt_to_mm
    pt_to_mm = _make_pt_to_mm(grid_info, vector_data, image_data)
    centroids: List[Tuple[float, float]] = []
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
        centroids.append(((ax_mm + bx_mm) / 2, (ay_mm + by_mm) / 2))
    return centroids


def _no_vector_column_ids(
    columns_2d: List[Dict],
    grid_info: Dict,
    path_centroids_mm: List[Tuple[float, float]],
    *,
    px_to_world: Callable[[float, float, Dict], Tuple[float, float]],
) -> set:
    """Ids of YOLO bboxes that contain no PDF vector path centroid.
    Caller drops these — CAD-exported columns always have some vector
    geometry; a bbox enclosing zero paths is a YOLO hallucination."""
    dropped = set()
    for col in columns_2d:
        bbox = col.get("bbox")
        if not bbox or len(bbox) < 4:
            continue
        ax, ay = px_to_world(bbox[0], bbox[1], grid_info)
        bx, by = px_to_world(bbox[2], bbox[3], grid_info)
        yx0, yx1 = min(ax, bx), max(ax, bx)
        yy0, yy1 = min(ay, by), max(ay, by)
        if not any(yx0 <= cx <= yx1 and yy0 <= cy <= yy1
                   for cx, cy in path_centroids_mm):
            dropped.add(col.get("id"))
    if dropped:
        logger.info(
            f"Column drop (no-vector hallucination): "
            f"{len(dropped)} dropped"
        )
    return dropped


# Fallback bay tolerance for the half-bay snap below when grid spacings are
# unavailable. 5000 mm matches the legacy DEFAULT_STOREY_HEIGHT_MM constant
# in geometry_generator.py — picked as a "any positive tolerance" floor.
_FALLBACK_BAY_TOL_MM: float = 5000.0


def _snap_to_nearest_grid(
    x_mm: float, y_mm: float, grid_info: Dict,
) -> Tuple[float, float]:
    """Snap world coordinates to the nearest grid intersection within a
    half-bay tolerance. Used as a fallback when no YOLO bbox is available
    to drive the silhouette-aware `snap_or_flag_off_grid`."""
    x_grid, y_grid, _, _ = grid_lines_world_mm(grid_info)
    if not x_grid or not y_grid:
        return x_mm, y_mm

    x_sp = grid_info.get("x_spacings_mm", []) or []
    y_sp = grid_info.get("y_spacings_mm", []) or []
    all_sp = x_sp + y_sp
    min_bay = min(all_sp) if all_sp else _FALLBACK_BAY_TOL_MM
    tol = min_bay / 2.0

    snapped_x = _nearest(x_mm, x_grid)
    snapped_y = _nearest(y_mm, y_grid)

    new_x = snapped_x if abs(snapped_x - x_mm) <= tol else x_mm
    new_y = snapped_y if abs(snapped_y - y_mm) <= tol else y_mm

    if new_x != x_mm or new_y != y_mm:
        logger.debug(
            f"Column grid snap: ({x_mm:.0f}, {y_mm:.0f}) → ({new_x:.0f}, {new_y:.0f}) mm"
        )
    return new_x, new_y


# ── Recipe builder ────────────────────────────────────────────────────────

def build_column_parameters(
    columns_2d: List[Dict],
    grid_info: Dict,
    path_centroids_mm: Optional[List[Tuple[float, float]]] = None,
    *,
    px_to_world:         Callable[[float, float, Dict], Tuple[float, float]],
    min_column_mm:       float,
    default_wall_height: float,
    pair_gap_mm:         float = _PAIR_DEFAULT_GAP_MM,
) -> List[Dict]:
    """Build Revit Column recipe entries from YOLO+annotation column dicts.

    Drives the on/off-grid column policy (off-mat + no-vector drops, pair
    split, silhouette-aware snap, dimension priority, grid-offset payload
    for the reviewer). All callers go through this single entrypoint —
    `GeometryGenerator._build_column_parameters` is now a thin delegate
    that threads instance state through as kwargs.
    """
    # ── On/off-grid column policy steps 2 & 3 — drop ───────────────────
    # Off-mat YOLO bboxes are sheet-border / schedule-row / title-block
    # false positives; no-vector bboxes are YOLO hallucinations with no
    # PDF geometry vouching for them. Neither merits human review.
    drop_ids = _off_mat_column_ids(columns_2d, grid_info) | (
        _no_vector_column_ids(
            columns_2d, grid_info, path_centroids_mm,
            px_to_world=px_to_world,
        ) if path_centroids_mm else set()
    )
    columns_2d = [c for c in columns_2d if c.get("id") not in drop_ids]

    column_params: List[Dict] = []
    # Compute grid line positions once — shared by every off-grid check
    # below, avoids per-column O(n²) cumsum recomputation.
    x_grid_mm, y_grid_mm, _, _ = grid_lines_world_mm(grid_info)
    x_labels = grid_info.get("x_labels") or []
    y_labels = grid_info.get("y_labels") or []

    # ── Pair-split pass ───────────────────────────────────────────────
    # Columns flagged by column_annotator with `pair_annotations` are
    # two abutting columns on the same grid line that YOLO collapsed
    # into one bbox. Emit two entries straddling the shared grid line,
    # each FLAG_REVIEW_REQUIRED so the reviewer can adjust the gap.
    # Non-paired columns flow through the regular loop unchanged.
    regular: List[Dict] = []
    for col in columns_2d:
        if col.get("pair_annotations"):
            entries = build_pair_entries(
                col, grid_info, x_grid_mm, y_grid_mm, x_labels, y_labels,
                px_to_world=px_to_world,
                min_column_mm=min_column_mm,
                default_wall_height=default_wall_height,
                pair_gap_mm=pair_gap_mm,
            )
            column_params.extend(entries)
        else:
            regular.append(col)
    columns_2d = regular

    for col in columns_2d:
        center = col.get("center")
        if not center or (center[0] == 0.0 and center[1] == 0.0):
            logger.warning(
                f"Column {col.get('id', '?')}: 'center' field missing or at origin — "
                "placing at (0, 0). Check YOLO detection or fusion output."
            )
            center = center or [0.0, 0.0]
        cx_mm, cy_mm = px_to_world(center[0], center[1], grid_info)

        # px_to_world Y-flips, so y0/y1 invert; min/max re-canonicalises.
        bbox_px = col.get("bbox")
        if bbox_px and len(bbox_px) >= 4:
            ax, ay = px_to_world(bbox_px[0], bbox_px[1], grid_info)
            bx, by = px_to_world(bbox_px[2], bbox_px[3], grid_info)
            bbox_mm = (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
            cx_mm, cy_mm, is_off_grid = snap_or_flag_off_grid(
                cx_mm, cy_mm, bbox_mm, x_grid_mm, y_grid_mm,
            )
        else:
            # No bbox available — fall back to legacy half-bay snap.
            cx_mm, cy_mm = _snap_to_nearest_grid(cx_mm, cy_mm, grid_info)
            is_off_grid = False

        # NB: off-grid YOLO columns are not dropped here even when
        # `type_mark` is missing — the v5 stamp pass runs the cross-page
        # mapper, which may attach an enlarged-quadrant label. The
        # final "flagged + no label anywhere → drop" decision is
        # enforced in columns/stamp_pass.apply_stamp_pass.

        # Prefer annotation-extractor key ("column_shape") over LLM key
        # ("shape") so precise PDF text reads aren't overridden by
        # vaguer visual classification.
        shape = (
            "circular" if col.get("is_circular")
            else col.get("column_shape") or col.get("shape", "rectangular")
        )

        # ── Dimension source priority ──────────────────────────────────
        # 1. Circular annotation  (Ø200 → diameter_mm)
        # 2. Rectangular/square annotation  (C1 800×800 → width_mm/depth_mm)
        # 3. No annotation → safe structural default (min_column_mm)
        # Circular columns always snap to STANDARD_CIRCULAR_COLUMN_DIAMETERS
        # regardless of annotated value; annotated_dims stays None so Priority 2
        # fires inside normalize_column_dimensions.
        annotated_dims: Optional[Tuple[float, float]] = None
        has_rect_annotation = False
        if col.get("is_circular") and col.get("diameter_mm"):
            diam     = float(col["diameter_mm"])
            width_mm = diam
            depth_mm = diam
        elif col.get("width_mm") and col.get("depth_mm"):
            width_mm = float(col["width_mm"])
            depth_mm = float(col["depth_mm"])
            has_rect_annotation = True
        else:
            # No PDF annotation found — use safe structural default.
            # YOLO pixel bboxes are too noisy for dimension extraction.
            width_mm = min_column_mm
            depth_mm = min_column_mm

        # Enforce minimum — prevents Revit family extrusion errors
        width_mm = max(width_mm, min_column_mm)
        depth_mm = max(depth_mm, min_column_mm)

        if has_rect_annotation:
            annotated_dims = (width_mm, depth_mm)

        width_mm, depth_mm, family_suffix = normalize_column_dimensions(
            width_mm, depth_mm,
            column_shape=shape,
            annotated_dimensions=annotated_dims,
        )

        family_name = ("CJY_RC Round Column" if shape == "circular"
                       else RECT_COLUMN_FAMILY)
        symbol_name = format_column_symbol(shape, width_mm, depth_mm)

        width_r   = round(width_mm, 1)
        depth_r   = round(depth_mm, 1)
        material  = col.get("material", "Concrete")

        # Propagate annotator-level flags (e.g. FLAG_DIM_FALLBACK from
        # Pass 5) so the operator sees them downstream. Fresh list so
        # later mutations on `entry["flags"]` don't leak back into `col`.
        entry_flags = list(col.get("flags", []))

        entry = {
            "id":          col.get("id"),
            "confidence":  col.get("confidence"),
            "type_mark":   col.get("type_mark"),
            # Consultant-annotation-ordered Revit type name (e.g.
            # "H-C9 1150x800mm"); the C# add-in uses it verbatim
            # when present. Falls back to width × depth otherwise.
            "type_name":   col.get("type_name") or symbol_name,
            "Parameters": {
                "Family":   family_name,
                "Symbol":   symbol_name,
                "Location": {"X": cx_mm, "Y": cy_mm, "Z": 0.0},
                "Level":    "Level 0",
                "TopLevel": "Level 1",
            },
            "Properties": {
                "Width":    width_r,
                "Depth":    depth_r,
                "Material": material,
            },
            "family_type": family_suffix,
            "location":    {"x": cx_mm, "y": cy_mm, "z": 0.0},
            "width":       width_r,
            "depth":       depth_r,
            "height":      col.get("ceiling_height", default_wall_height),
            "shape":       shape,
            "material":    material,
            "level":       "Level 0",
            "top_level":   "Level 1",
        }
        if entry_flags:
            entry["flags"] = entry_flags
        if is_off_grid:
            mark_review(entry)
            # Payload the EditPanel reads so the reviewer can dimension
            # the column's position by typing signed offsets from the
            # nearest V/H grid line, rather than guessing absolute mm.
            x_idx = _nearest_index(cx_mm, x_grid_mm)
            y_idx = _nearest_index(cy_mm, y_grid_mm)
            entry["grid_offset"] = {
                "x_line":      _x_label(x_idx, x_labels),
                "x_offset_mm": round(cx_mm - x_grid_mm[x_idx], 1),
                "y_line":      _y_label(y_idx, y_labels),
                "y_offset_mm": round(cy_mm - y_grid_mm[y_idx], 1),
            }
        column_params.append(entry)

    return column_params
