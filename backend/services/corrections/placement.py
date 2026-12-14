"""Plan-image -> world-mm inversion for human-added elements.

The "Fix on plan" tool sends a pen-annotated image; when the user circles an
empty spot and asks to add a column, the correction engine needs a world-mm
location for it. The recipe's ``floor_plan`` overlay mesh already carries that
mapping: geometry_generator._build_floor_plan_overlay places every vertex with
the SAME ``_px_to_world`` transform the geometry uses, storing per vertex both
the normalized image coord (``uvs`` = px/W, py/H) and the world-mm position
(``vertices``). Interpolating a normalized point within that mesh inverts the
exact transform the rest of the model used -- no grid_info needed, and unequal
bays plus the Revit Y-flip come along for free.
"""
from __future__ import annotations

# Output defaults (mirror geometry_generator) for elements the user adds by hand.
DEFAULT_COLUMN_SIZE_MM = 800.0
DEFAULT_COLUMN_HEIGHT_MM = 2800.0
DEFAULT_WALL_THICKNESS_MM = 200.0
DEFAULT_WALL_HEIGHT_MM = 2800.0
DEFAULT_BEAM_WIDTH_MM = 300.0
DEFAULT_BEAM_DEPTH_MM = 600.0
DEFAULT_SLAB_THICKNESS_MM = 200.0


def world_point(x_mm: float, y_mm: float) -> dict:
    """A recipe point {x, y, z} at ground level (z=0)."""
    return {"x": float(x_mm), "y": float(y_mm), "z": 0.0}


def normalize_uv(u: float, v: float) -> tuple[float, float]:
    """Accept either fractions (0..1) or Gemini's 0..1000 box convention and
    return a clamped (u, v) in 0..1."""
    u, v = float(u), float(v)
    # A fraction only ever overshoots 1 by a little; Gemini's 0..1000 box
    # convention yields values well above that, so >1.5 means 0..1000, not a
    # fraction that ran slightly past the edge.
    if u > 1.5 or v > 1.5:
        u, v = u / 1000.0, v / 1000.0
    return (min(1.0, max(0.0, u)), min(1.0, max(0.0, v)))


def uv_to_world(floor_plan: dict | None, u: float, v: float) -> tuple[float, float] | None:
    """Map a normalized image point (u, v, origin top-left) to world (x_mm,
    y_mm) by barycentric interpolation over the floor_plan uv mesh. Returns
    None when the plan mesh is missing or degenerate. The input is clamped to
    the image, so an in-bounds point always lands in a triangle."""
    if not floor_plan:
        return None
    uvs = floor_plan.get("uvs")
    verts = floor_plan.get("vertices")
    idx = floor_plan.get("indices")
    if not uvs or not verts or not idx or len(idx) < 3:
        return None
    u, v = normalize_uv(u, v)
    for t in range(0, len(idx) - 2, 3):
        ia, ib, ic = idx[t], idx[t + 1], idx[t + 2]
        ax, ay = uvs[ia]
        bx, by = uvs[ib]
        cx, cy = uvs[ic]
        d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(d) < 1e-15:
            continue
        wa = ((by - cy) * (u - cx) + (cx - bx) * (v - cy)) / d
        wb = ((cy - ay) * (u - cx) + (ax - cx) * (v - cy)) / d
        wc = 1.0 - wa - wb
        if wa >= -1e-9 and wb >= -1e-9 and wc >= -1e-9:
            va, vb, vc = verts[ia], verts[ib], verts[ic]
            x = wa * va[0] + wb * vb[0] + wc * vc[0]
            y = wa * va[1] + wb * vb[1] + wc * vc[1]
            return (float(x), float(y))
    return None


def new_column_element(recipe: dict, x_mm: float, y_mm: float,
                       width: float = DEFAULT_COLUMN_SIZE_MM,
                       depth: float | None = None,
                       height: float = DEFAULT_COLUMN_HEIGHT_MM) -> dict:
    """Build a recipe-ready column dict for a user-placed column at world
    (x_mm, y_mm). Mirrors the detector/geometry output schema so both the glTF
    exporter (location + width/depth + level/top_level) and a later Revit
    rebuild (Parameters/Properties) consume it unchanged. Marked
    placement_confidence 1.0 (user-placed, trusted -> grey mesh)."""
    depth = width if depth is None else depth
    n = len(recipe.get("columns") or [])
    sym = f"{int(round(width))}x{int(round(depth))}mm"
    loc = {"x": float(x_mm), "y": float(y_mm), "z": 0.0}
    return {
        "id": f"column_{n}",
        "type": "column",
        "location": loc,
        "width": float(width),
        "depth": float(depth),
        "height": float(height),
        "shape": "rectangular",
        "resolved_type": "rectangular",
        "material": "Concrete",
        "level": "Level 0",
        "top_level": "Level 1",
        "type_name": sym,
        "family_type": f"RECT{sym}",
        "placement_confidence": 1.0,
        "flags": ["user_added"],
        "confidence": 1.0,
        "source": "user_add",
        "Parameters": {
            "Family": "CJY_Concrete-Rectangular-Column",
            "Level": "Level 0",
            "TopLevel": "Level 1",
            "Symbol": sym,
            "Location": {"X": loc["x"], "Y": loc["y"], "Z": 0.0},
        },
        "Properties": {"Width": float(width), "Depth": float(depth), "Material": "Concrete"},
    }


def new_wall_element(recipe: dict, start_xy, end_xy,
                     thickness: float = DEFAULT_WALL_THICKNESS_MM,
                     height: float = DEFAULT_WALL_HEIGHT_MM) -> dict:
    """A recipe-ready wall from start (x,y) to end (x,y) in world mm. Matches the
    geometry/glTF wall schema (start_point/end_point/thickness/height/level)."""
    n = len(recipe.get("walls") or [])
    return {
        "id": f"wall_{n}",
        "type": "wall",
        "start_point": world_point(start_xy[0], start_xy[1]),
        "end_point": world_point(end_xy[0], end_xy[1]),
        "thickness": float(thickness),
        "height": float(height),
        "level": "Level 0",
        "material": "Concrete",
        "function": "Interior",
        "is_structural": False,
        "flags": ["user_added"],
        "source": "user_add",
    }


def new_beam_element(recipe: dict, start_xy, end_xy,
                     width: float = DEFAULT_BEAM_WIDTH_MM,
                     depth: float = DEFAULT_BEAM_DEPTH_MM) -> dict:
    """A recipe-ready structural framing (beam) from start to end in world mm.
    Matches the structural_framing schema (start_point/end_point/width/depth)."""
    n = len(recipe.get("structural_framing") or [])
    return {
        "id": f"structural_framing_{n}",
        "type": "structural_framing",
        "start_point": world_point(start_xy[0], start_xy[1]),
        "end_point": world_point(end_xy[0], end_xy[1]),
        "width": float(width),
        "depth": float(depth),
        "level": "Level 0",
        "material": "rc",
        "family_type": f"RCBeam{int(round(width))}x{int(round(depth))}mm",
        "slab_thickness": 200.0,
        "flags": ["user_added"],
        "source": "user_add",
    }


def new_slab_element(recipe: dict, boundary_xy,
                     thickness: float = DEFAULT_SLAB_THICKNESS_MM) -> dict:
    """A recipe-ready slab from a closed boundary (list of (x,y) world mm).
    Matches the slab schema (boundary_points/thickness/elevation/level)."""
    n = len(recipe.get("slabs") or [])
    return {
        "id": f"slab_{n}",
        "type": "slab",
        "boundary_points": [{"x": float(p[0]), "y": float(p[1])} for p in boundary_xy],
        "thickness": float(thickness),
        "elevation": 0.0,
        "level": "Level 0",
        "flags": ["user_added"],
        "source": "user_add",
    }
