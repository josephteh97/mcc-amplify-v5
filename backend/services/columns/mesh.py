"""Column glTF mesh builder.

Builds the trimesh primitives the glTF exporter writes for column entries
and routes their face colour through `placement_bucket()` — viewer shows
urgency on a continuous scale (red < 0.80 ≤ yellow < 0.98 ≤ grey).
"""

import trimesh
from loguru import logger

from backend.services.columns.scoring import (
    KEY_PLACEMENT_CONFIDENCE,
    PC_BUCKET_GREY,
    PC_BUCKET_RED,
    PC_BUCKET_YELLOW,
    placement_bucket,
)


# RGBA face colours keyed by `placement_bucket` return value.
_BUCKET_RGBA = {
    PC_BUCKET_RED:    (220,  60,  60, 255),
    PC_BUCKET_YELLOW: (240, 200,  40, 255),
    PC_BUCKET_GREY:   (150, 150, 150, 255),
}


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
) -> dict[str, int]:
    """Build a mesh per column and add it to *scene*, colouring by
    `placement_confidence` bucket. Returns a count per bucket name so the
    exporter can log the breakdown. `ColumnPipeline.run_post_processing`
    guarantees every column carries the score before export."""
    counts = {PC_BUCKET_RED: 0, PC_BUCKET_YELLOW: 0, PC_BUCKET_GREY: 0}
    for idx, col in enumerate(columns):
        m = _column_mesh(col, level_elev)
        if m is None:
            continue
        bucket = placement_bucket(col.get(KEY_PLACEMENT_CONFIDENCE))
        m.visual.face_colors = _BUCKET_RGBA[bucket]
        counts[bucket] += 1
        scene.add_geometry(m, geom_name=f"column_{idx}")
    return counts
