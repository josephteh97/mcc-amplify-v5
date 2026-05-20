"""Column-only pre-export sanitization passes.

Today: minimum-size clamp (Revit rejects column families below ~200 mm
extrusion). When more column-specific sanitizers arrive (overlap, length-
zero, etc.), they slot in here. Cross-element sanitization (beam-column
overlap, slab-edge alignment) stays in `intelligence/recipe_sanitizer.py`
because it touches multiple element types.
"""

import os


# Floor for column width/depth. Revit's structural column family extrusion
# refuses sections smaller than ~200 mm; clamping here prevents silent
# Revit-import drops. Configurable via the `COL_MIN_MM` env var.
_COL_MIN_MM: float = float(os.getenv("COL_MIN_MM", "200"))


def clamp_column_min_size(recipe: dict) -> tuple[dict, list[str]]:
    """Clamp column width/depth to `_COL_MIN_MM` (Revit rejects families below 200 mm)."""
    actions: list[str] = []
    for i, col in enumerate(recipe.get("columns", [])):
        for field_name in ("width", "depth"):
            v = float(col.get(field_name, 800.0))
            if v < _COL_MIN_MM:
                col[field_name] = _COL_MIN_MM
                actions.append(
                    f"column[{i}].{field_name} clamped {v:.0f} → {_COL_MIN_MM:.0f} mm"
                )
    return recipe, actions
