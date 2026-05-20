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

from typing import List, Optional, Tuple

from loguru import logger

# Cross-cutting helpers — single source of truth in geometry_generator.
# Importing here so column code can call them by short names while keeping
# the grid-building / wall code unchanged.
from backend.services.geometry_generator import _nearest  # noqa: F401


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
