"""Column glTF mesh builder.

Builds the trimesh primitives the glTF exporter writes for column entries,
and applies the three-state flag-based colour palette (grey clean / red
review-required / amber dim-fallback). Review-required wins over
dim-fallback when both flags are present — position correction is the
bigger fix and the colour-precedence rule matches the EditPanel banner.
"""

import trimesh
from loguru import logger

from backend.services.columns.flags import FLAG_DIM_FALLBACK, FLAG_REVIEW_REQUIRED


# RGBA face colours. Match the mirror in `frontend/src/constants/flags.js`
# severity-to-colour mapping (red ↔ FLAG_REVIEW_REQUIRED, amber ↔
# FLAG_DIM_FALLBACK, grey clean).
_COLUMN_OK_RGBA            = (150, 150, 150, 255)
_COLUMN_REVIEW_RGBA        = (220,  60,  60, 255)
_COLUMN_DIM_FALLBACK_RGBA  = (240, 200,  40, 255)


def _column_mesh(col: dict, level_elev: dict):
    """Build a trimesh primitive (cylinder for circular, box for
    rectangular) for one column. Uses base/top-level elevations to match
    Revit, falling back to a standalone `height` field only when levels
    aren't provided. Returns `None` on degenerate input."""
    try:
        loc   = col["location"]
        width = float(col.get("width",  300))
        depth = float(col.get("depth",  300))

        # Prefer base/top-level elevations (match Revit) over standalone
        # `height` — latter is a room ceiling metric that undershoots the
        # storey. Fall back to `height` only when levels aren't provided.
        base_elev = level_elev.get(col.get("level", "Level 0"), 0.0)
        top_elev  = level_elev.get(col.get("top_level", "Level 1"))
        if top_elev is None:
            top_elev = base_elev + float(col.get("height", 2800))
        height = top_elev - base_elev
        if height <= 0:
            return None

        if col.get("shape") == "circular":
            mesh = trimesh.creation.cylinder(radius=width / 2, height=height)
        else:
            mesh = trimesh.creation.box(extents=[width, depth, height])
        T = trimesh.transformations.translation_matrix(
            [loc["x"], loc["y"], base_elev + height / 2])
        mesh.apply_transform(T)
        return mesh
    except Exception as exc:
        logger.debug(f"Column mesh skipped: {exc}")
        return None


def add_column_meshes_to_scene(
    scene: trimesh.Scene,
    columns: list[dict],
    level_elev: dict,
) -> tuple[int, int]:
    """Build a mesh per column and add it to *scene* with a flag-based
    colour. Returns ``(n_review, n_dim_fallback)`` so the exporter can
    log the breakdown.
    """
    n_review = 0
    n_dim_fallback = 0
    for idx, col in enumerate(columns):
        m = _column_mesh(col, level_elev)
        if m is None:
            continue
        # Flagged columns render in distinct colours so the human
        # inspector can spot-check them in the viewer. Review-required
        # (off-grid / pair-split) wins over dim-fallback when both
        # are present, since position correction is the bigger fix.
        col_flags = col.get("flags") or []
        if FLAG_REVIEW_REQUIRED in col_flags:
            n_review += 1
            m.visual.face_colors = _COLUMN_REVIEW_RGBA
        elif FLAG_DIM_FALLBACK in col_flags:
            n_dim_fallback += 1
            m.visual.face_colors = _COLUMN_DIM_FALLBACK_RGBA
        else:
            m.visual.face_colors = _COLUMN_OK_RGBA
        scene.add_geometry(m, geom_name=f"column_{idx}")
    return n_review, n_dim_fallback
