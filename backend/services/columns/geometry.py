"""Column-specific geometry constants and pure helpers.

Lives in the columns package; consumed by:
  • columns/pair_policy.py
  • columns/annotator.py
  • geometry_generator.py (the GeometryGenerator class methods that build
    column entries — they import and call these functions)
  • columns/stamp_pass.py (Phase 3+)

The non-pure column builders that depend on `GeometryGenerator` instance
state (`_snap_or_flag_off_grid`, `_build_pair_entries`,
`_build_column_parameters`) remain class methods for now; Phase 2b will
move them here as module-level functions with explicit dependency
parameters.

`_nearest`/`_nearest_index`/`_x_label`/`_y_label` are NOT re-homed here
because they are used by grid-line building (lines 486/500 of
geometry_generator.py) and the wall-axis snap (line 554), not just by
column code. They stay as cross-cutting helpers in geometry_generator
and are imported into this module.
"""

from typing import Callable, Dict, List, Optional, Tuple

from loguru import logger

# Cross-cutting helpers — single source of truth in geometry_generator.
# Importing here so column code can call them by short names while keeping
# the grid-building / wall code unchanged.
from backend.services.geometry_generator import _nearest, _nearest_index  # noqa: F401
from backend.services.columns.flags import FLAG_REVIEW_REQUIRED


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
