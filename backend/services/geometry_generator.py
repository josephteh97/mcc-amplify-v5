"""
Semantic 3D Generation
Converts 2D detected elements to Semantic 3D parameters for Revit Solid Modeling.

Coordinate system
-----------------
All pixel coordinates are converted to real-world millimetres using the
structural grid detected by GridDetector.  There is NO dependency on any
scale text printed on the floor plan — only the grid line positions and their
dimension annotations matter.

Default levels
--------------
When the number of storeys is unknown (the common case for a single floor plan),
Level 0  (Ground Floor, elevation = 0 mm)  and
Level 1  (First Floor,  elevation = DEFAULT_STOREY_HEIGHT_MM)
are always created.  Grid lines are placed at Level 0.
"""

import math
import os

import numpy as np
from typing import Dict, List, Optional, Tuple
from loguru import logger

from backend.services.grid_detector import GridDetector
from backend.services.intelligence.admittance import REJECT
from backend.services.intelligence.slab_thickness_parser import resolve_code_thickness


# Default floor-to-floor height when no storey height annotation is present.
DEFAULT_STOREY_HEIGHT_MM = 5000              # actual case: refer to arch drawing

# Defaults the pipeline uses when no project profile is saved. project_profile.py
# serves these as the profile panel's defaults, so the panel never shows a value
# the pipeline isn't using.
DEFAULT_WALL_HEIGHT_MM    = 2800
DEFAULT_WALL_THICKNESS_MM = 200
DEFAULT_SILL_HEIGHT_MM    = 900
DEFAULT_COLUMN_SIZE_MM    = 800.0   # only for columns the drawing gives no size for
# Revit refuses column families below ~200 mm (same floor as columns/sanitize.py).
MIN_COLUMN_SIZE_MM        = float(os.getenv("COL_MIN_MM", "200"))

# A wall gets the beam-clearance top offset only when a column lies on (or very
# near) its centreline — i.e. it runs along a beam line and a beam sits above it.
# Walls with no column near their line keep a flush Level 1 top (no drop). The
# tolerance is added to the column's half-size so an endpoint that stops a little
# short of, or overshoots, the column face still counts as "at the column".
WALL_COLUMN_ADJ_TOL_MM = 300.0


def _point_segment_distance(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    """Shortest distance from point (px, py) to segment a→b, same units in/out."""
    dx, dy = bx - ax, by - ay
    seg_sq = dx * dx + dy * dy
    if seg_sq == 0.0:                       # degenerate segment → point-to-point
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / seg_sq
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _wall_is_column_adjacent(
    sx: float, sy: float, ex: float, ey: float,
    column_footprints: List[Tuple[float, float, float]],
) -> bool:
    """True when any column centre lies within its reach of the wall centreline."""
    return any(
        _point_segment_distance(cx, cy, sx, sy, ex, ey) <= reach
        for cx, cy, reach in column_footprints
    )


def _nearest(v: float, candidates: List[float]) -> float:
    """Return the element of *candidates* closest to *v* by absolute difference."""
    return float(min(candidates, key=lambda c: abs(c - v)))


def _nearest_index(v: float, candidates: List[float]) -> int:
    """Return the index of the element of *candidates* closest to *v*."""
    return min(range(len(candidates)), key=lambda i: abs(candidates[i] - v))


def _x_label(idx: int, labels: List[str]) -> str:
    """V-line label by index — numeric ("1", "2", …) when the labels list
    is missing or short."""
    return labels[idx] if idx < len(labels) else str(idx + 1)


def _y_label(idx: int, labels: List[str]) -> str:
    """H-line label by index — alphabetic ("A", "B", …) when the labels
    list is missing or short."""
    return labels[idx] if idx < len(labels) else chr(65 + idx)


def _point_in_polygon(x: float, y: float, polygon: List[Dict]) -> bool:
    """Ray-casting PIP. *polygon* is [{"x": mm, "y": mm}, ...]."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]["x"], polygon[i]["y"]
        xj, yj = polygon[j]["x"], polygon[j]["y"]
        if ((yi > y) != (yj > y)) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def level_elevation(levels: List[Dict], name: str, default: float = 0.0) -> float:
    """Return the elevation (mm) of the level named *name*, or *default* if not found."""
    return next(
        (float(l["elevation"]) for l in levels if l.get("name") == name),
        float(default),
    )


class GeometryGenerator:
    """Build Semantic 3D parameters for native Revit solid objects."""

    def __init__(self):
        self.grid_detector = GridDetector()

        # Default architectural standards (mm) — overridable via apply_profile()
        self.default_wall_height      = DEFAULT_WALL_HEIGHT_MM
        self.default_wall_thickness   = DEFAULT_WALL_THICKNESS_MM
        self.default_door_height      = 2100
        self.default_window_height    = 1500
        self.default_sill_height      = DEFAULT_SILL_HEIGHT_MM
        self.default_floor_thickness  = 200
        self._storey_height_override  = None   # set by apply_profile()
        # Floor applied to every column (Revit extrusion limit) vs the size used
        # only when the drawing prints none. Instance attributes so
        # apply_profile() can change them per job without touching the class.
        self._min_column_mm           = MIN_COLUMN_SIZE_MM
        self._default_column_mm       = DEFAULT_COLUMN_SIZE_MM
        # Default beam cross-section dimensions — 800×800 matches column default.
        # We do NOT derive beam section from the YOLO bbox short-side: the bbox's
        # on-plan short side is a drafting-line thickness, not a structural section,
        # and trusting it produces hallucinated type names like "1050x800mm".
        self.default_beam_width       = float(os.getenv("DEFAULT_BEAM_WIDTH_MM", "800"))
        self.default_beam_depth       = float(os.getenv("DEFAULT_BEAM_DEPTH_MM", "800"))
        # Beam clearance (OFF by default). When enabled, a wall that carries a beam
        # (a column sits on its centreline) has its TOP dropped below Level 1 by one
        # beam depth so it stops at the beam soffit. Most schemes don't want this —
        # the wall simply rises to the same Level 1 top as the columns — but some
        # designs do, so it stays a flexible per-project switch (env WALL_BEAM_CLEARANCE=1
        # or profile "wall_beam_clearance": true) rather than being hard-wired on.
        self.enable_beam_clearance    = os.getenv("WALL_BEAM_CLEARANCE", "0").lower() in ("1", "true", "yes")

    def apply_profile(self, profile: dict) -> None:
        """
        Override per-instance dimension defaults from a project profile dict.
        Called by the orchestrator once per run if data/project_profile.json exists.

        Recognised keys (all in mm, all optional):
            typical_wall_height_mm      → default_wall_height
            typical_wall_thickness_mm   → default_wall_thickness
            typical_sill_height_mm      → default_sill_height
            floor_to_floor_height_mm    → Level 1 elevation (storey height)
            typical_column_size_mm      → size for columns with no printed size
            wall_beam_clearance         → enable_beam_clearance (bool)
        """
        _map = {
            "typical_wall_height_mm":    "default_wall_height",
            "typical_wall_thickness_mm": "default_wall_thickness",
            "typical_sill_height_mm":    "default_sill_height",
        }
        for profile_key, attr in _map.items():
            v = profile.get(profile_key)
            if v and isinstance(v, (int, float)) and v > 0:
                setattr(self, attr, float(v))

        fth = profile.get("floor_to_floor_height_mm")
        if fth and isinstance(fth, (int, float)) and 2000 <= fth <= 8000:
            self._storey_height_override = float(fth)

        col_sz = profile.get("typical_column_size_mm")
        if col_sz and isinstance(col_sz, (int, float)) and col_sz >= self._min_column_mm:
            # A typical size must not become a floor: that would enlarge every
            # column whose printed size is smaller.
            self._default_column_mm = float(col_sz)
            logger.info(f"apply_profile: unannotated column size {self._default_column_mm:.0f} mm")

        bc = profile.get("wall_beam_clearance")
        if isinstance(bc, bool):
            self.enable_beam_clearance = bc
            logger.info(f"apply_profile: wall beam clearance {'ON' if bc else 'OFF'}")

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def build(
        self,
        enriched_data: Dict,
        grid_info: Dict,
        zone_labels_mm: Optional[List[Tuple[str, float, float]]] = None,
        slab_legend: Optional[Dict[str, float]] = None,
        path_centroids_mm: Optional[List[Tuple[float, float]]] = None,
        plan_image_size: Optional[Tuple[int, int]] = None,
    ) -> Dict:
        """
        Build Semantic 3D parameters from enriched analysis data.

        Args:
            enriched_data  : data from Claude/Gemini analysis merged with YOLO
            grid_info      : grid_info dict from GridDetector.detect()
            zone_labels_mm : optional [(code, x_mm, y_mm)] zone labels placed
                             on the plan (not in a NOTES block). Used to look
                             up per-slab thickness.
            slab_legend    : optional {CODE: thickness_mm} from the NOTES block.

        Returns:
            Dict matching the RevitTransaction JSON schema consumed by
            ModelBuilder.cs on the Windows Revit server.
        """
        logger.info("Generating Semantic 3D parameters for Revit (grid-based)…")

        levels = self._build_default_levels(enriched_data)
        level0_elev = level_elevation(levels, "Level 0", 0.0)
        # Walls (and core walls) rise to the storey height — the same Level 1 top
        # the columns bind to — instead of a fixed default, so wall tops meet
        # column tops. Falls back to default_wall_height only if Level 1 is absent.
        storey_height = level_elevation(levels, "Level 1", self.default_wall_height) - level0_elev

        # Build slabs first so structural_framing can attach the per-beam
        # OCR'd slab thickness (resolved from NSP/CIS zone codes) onto each
        # beam recipe entry.
        slabs_built = self._build_slab_parameters(
            enriched_data.get("slabs", []), grid_info,
            zone_labels_mm=zone_labels_mm, slab_legend=slab_legend,
        )

        framing_built = self._build_structural_framing_parameters(
            enriched_data.get("structural_framing", []),
            grid_info, level0_elev, slab_regions=slabs_built,
        )
        # Beam clearance. By DEFAULT walls rise to the same Level 1 top as the
        # columns (clearance 0 → no drop) — the common case. Only when the project
        # enables it (self.enable_beam_clearance) is a wall's top dropped below
        # Level 1 by one beam depth (the deepest placed beam, else the default) to
        # clear the structural framing. The drop is still gated per wall by column
        # adjacency below, so even when on it touches only beam-carrying walls.
        beam_clearance_mm = (
            max((b["depth"] for b in framing_built), default=self.default_beam_depth)
            if self.enable_beam_clearance else 0.0
        )

        # Columns built before walls so the (optional) wall top drop can be gated
        # on column adjacency: only walls whose centreline carries a column (a beam
        # runs along them) drop to the beam soffit; every other wall keeps a flush
        # Level 1 top. Footprint = (centre x, centre y, half-size + tolerance).
        # Only built when the clearance feature is on — on the default path there is
        # no drop, so the per-column scan would be wasted work.
        columns_built = self._build_column_parameters(
            enriched_data.get("columns", []), grid_info,
            path_centroids_mm=path_centroids_mm)
        column_footprints = [
            (c["location"]["x"], c["location"]["y"],
             max(c.get("width", 0.0), c.get("depth", 0.0)) / 2.0 + WALL_COLUMN_ADJ_TOL_MM)
            for c in columns_built
        ] if self.enable_beam_clearance else []

        geometry = {
            "levels":   levels,
            "grids":    self._build_grid_commands(grid_info),
            # Viewer-only: a textured ground plane placed by the SAME px->world
            # transform as every element, so the web preview can lay the source
            # floor plan flat under the model. The C# add-in ignores this key.
            "floor_plan": self._build_floor_plan_overlay(grid_info, plan_image_size),

            # ── Structural elements ────────────────────────────────────
            "columns":            columns_built,
            "walls":              self._build_wall_parameters(
                                      enriched_data.get("walls", []), grid_info,
                                      storey_height, beam_clearance_mm,
                                      column_footprints=column_footprints),
            "core_walls":         self._build_core_wall_parameters(
                                      enriched_data.get("core_walls", []), grid_info,
                                      storey_height, beam_clearance_mm),
            "structural_framing": framing_built,
            "stairs":             self._build_stairs_parameters(
                                      enriched_data.get("stairs", [])),
            "lifts":              self._build_lift_parameters(
                                      enriched_data.get("lifts", [])),
            "slabs":  slabs_built,

            "metadata": enriched_data.get("metadata", {}),
        }

        logger.info(
            f"Generated: {len(geometry['columns'])} columns, "
            f"{len(geometry['structural_framing'])} framing, "
            f"{len(geometry['walls'])} walls, "
            f"{len(geometry['core_walls'])} core walls, "
            f"{len(geometry['stairs'])} stairs, "
            f"{len(geometry['lifts'])} lifts, "
            f"{len(geometry['slabs'])} slabs, "
            f"{len(geometry['grids'])} grid lines, "
            f"levels: {[l['name'] for l in geometry['levels']]}"
        )
        return geometry

    # ------------------------------------------------------------------
    # Levels
    # ------------------------------------------------------------------

    def _build_default_levels(self, enriched_data: Dict) -> List[Dict]:
        """
        Always create Level 0 (Ground Floor) and Level 1 (First Floor).
        Priority for storey height:
          1. project profile override (apply_profile was called)
          2. semantic analysis (room ceiling_height)
          3. DEFAULT_STOREY_HEIGHT_MM
        """
        # 1. Project profile override
        if self._storey_height_override:
            return [
                {"name": "Level 0", "elevation": 0},
                {"name": "Level 1", "elevation": int(self._storey_height_override)},
            ]

        # 2. Try to read storey height from semantic metadata
        ceiling_h = DEFAULT_STOREY_HEIGHT_MM
        for room in enriched_data.get("rooms", []):
            h = room.get("ceiling_height") or room.get("target_height")
            if h and isinstance(h, (int, float)) and 2000 <= h <= 6000:
                ceiling_h = int(h)
                break

        return [
            {"name": "Level 0", "elevation": 0},
            {"name": "Level 1", "elevation": ceiling_h},
        ]

    # ------------------------------------------------------------------
    # Structural grid
    # ------------------------------------------------------------------

    def _build_grid_commands(self, grid_info: Dict) -> List[Dict]:
        """
        Build Revit Grid creation commands from the detected grid.

        Vertical grid lines (constant X) use the numeric labels (1, 2, 3…).
        Horizontal grid lines (constant Y) use alphabetic labels (A, B, C…).
        Both extend the full width/height of the drawing.
        """
        grids = []

        x_lines   = grid_info.get("x_lines_px", [])
        y_lines   = grid_info.get("y_lines_px", [])
        x_labels  = grid_info.get("x_labels", [])
        y_labels  = grid_info.get("y_labels", [])
        x_sp      = grid_info.get("x_spacings_mm", [])
        y_sp      = grid_info.get("y_spacings_mm", [])

        # Total drawing extents in mm
        if x_sp:
            total_x_mm = sum(x_sp)
        else:
            total_x_mm = DEFAULT_STOREY_HEIGHT_MM * 4
            logger.warning(
                "Grid X spacings are empty — cannot determine real drawing width. "
                f"Falling back to {total_x_mm:.0f} mm. "
                "All grid lines will stack at x=0; geometry will be misaligned. "
                "Check that dimension annotations exist between grid lines."
            )
        if y_sp:
            total_y_mm = sum(y_sp)
        else:
            total_y_mm = DEFAULT_STOREY_HEIGHT_MM * 4
            logger.warning(
                "Grid Y spacings are empty — cannot determine real drawing height. "
                f"Falling back to {total_y_mm:.0f} mm. "
                "All grid lines will stack at y=0; geometry will be misaligned. "
                "Check that dimension annotations exist between grid lines."
            )

        # Vertical grid lines — run full height (Y direction).
        # `axis: "V"` is an explicit hint for downstream consumers (e.g.
        # `_apply_grid_offset` in the PATCH handler) so they don't have to
        # geometrically infer V vs H from start/end coords.
        for i, _ in enumerate(x_lines):
            x_mm  = sum(x_sp[:i])
            grids.append({
                "name":  _x_label(i, x_labels),
                "axis":  "V",
                "start": {"x": x_mm, "y": -10000,        "z": 0.0},
                "end":   {"x": x_mm, "y": total_y_mm + 10000, "z": 0.0},
            })

        # Horizontal grid lines — run full width (X direction).
        # y_lines_px[0] is the topmost line in the image (smallest pixel Y).
        # Image Y increases downward; Revit Y increases upward — the topmost
        # architectural line must therefore receive the LARGEST Revit Y, so
        # the accumulation order is always flipped regardless of page rotation.
        for i, _ in enumerate(y_lines):
            y_mm = total_y_mm - sum(y_sp[:i])
            grids.append({
                "name":  _y_label(i, y_labels),
                "axis":  "H",
                "start": {"x": -10000,     "y": y_mm, "z": 0.0},
                "end":   {"x": total_x_mm, "y": y_mm, "z": 0.0},
            })

        return grids

    # ------------------------------------------------------------------
    # Element placement (all coordinates via grid)
    # ------------------------------------------------------------------

    def _px_to_world(self, px: float, py: float, grid_info: Dict) -> Tuple[float, float]:
        """Convert pixel coords to real-world mm with Y-axis inversion.

        pixel_to_world returns raw_y_mm increasing downward (image origin = top-left).
        Revit's Y axis increases upward, so flip: revit_y = total_y_mm - raw_y_mm.
        """
        x_mm, raw_y_mm = self.grid_detector.pixel_to_world(px, py, grid_info)
        total_y_mm = sum(grid_info.get("y_spacings_mm", []))
        return x_mm, total_y_mm - raw_y_mm

    def _build_floor_plan_overlay(
        self, grid_info: Dict, plan_image_size: Optional[Tuple[int, int]] = None
    ) -> Optional[Dict]:
        """Viewer-only ground-plane mesh carrying the source floor plan.

        Subdivides a plane at the grid lines and places every vertex with the SAME
        `_px_to_world` transform the geometry uses, so the textured plan aligns with the
        model at every grid intersection (unequal bays and the Y-flip included). UVs are
        the normalized pixel coords, so the served texture may be downscaled freely.
        Returns None when the grid has no lines to anchor to, or the image size is unknown.
        """
        x_lines = grid_info.get("x_lines_px") or []
        y_lines = grid_info.get("y_lines_px") or []
        if not x_lines or not y_lines or not plan_image_size:
            return None
        W, H = float(plan_image_size[0]), float(plan_image_size[1])
        if W <= 0 or H <= 0:
            return None

        # Subdivide at the grid lines (+ image borders); dedup + sort.
        xs = sorted({0.0, W, *(float(x) for x in x_lines)})
        ys = sorted({0.0, H, *(float(y) for y in y_lines)})

        vertices: List[List[float]] = []
        uvs: List[List[float]] = []
        for py in ys:
            for px in xs:
                x_mm, y_mm = self._px_to_world(px, py, grid_info)
                vertices.append([x_mm, y_mm, 0.0])
                uvs.append([px / W, py / H])

        nx = len(xs)
        indices: List[int] = []
        for r in range(len(ys) - 1):
            for c in range(nx - 1):
                a = r * nx + c
                b, d, e = a + 1, a + nx, a + nx + 1
                indices.extend([a, d, b, b, d, e])   # two triangles per cell

        return {
            "vertices": vertices,
            "uvs": uvs,
            "indices": indices,
            "size_px": [int(W), int(H)],
        }

    def pt_to_world(
        self, x_pt: float, y_pt: float, grid_info: Dict, image_dpi: float,
    ) -> Tuple[float, float]:
        """Convert a PDF-point coordinate to Revit world mm (Y-flipped)."""
        s = image_dpi / 72.0
        return self._px_to_world(x_pt * s, y_pt * s, grid_info)

    def _build_wall_parameters(
        self, walls_2d: List[Dict], grid_info: Dict,
        wall_height_mm: float | None = None, beam_clearance_mm: float = 0.0,
        column_footprints: List[Tuple[float, float, float]] | None = None,
    ) -> List[Dict]:
        """Generate parameters for Revit Wall.Create (Solid Modeling). Every wall is
        top-constrained to Level 1 (like columns). A wall that runs along a beam line —
        one whose centreline carries a column — also gets a downward `top_offset` of one
        beam depth so its top sits at the beam soffit; walls with no column on their line
        keep a flush Level 1 top (`top_offset` 0). `height` is kept as a fallback (the
        storey height) for add-ins that don't honour the top constraint yet."""
        default_h = wall_height_mm if wall_height_mm is not None else self.default_wall_height
        beam_top_offset = -round(float(beam_clearance_mm), 1)
        footprints = column_footprints or []
        walls_params = []
        for wall in walls_2d:
            endpoints = wall.get("endpoints", [[0, 0], [0, 0]])
            s0, s1 = endpoints[0], endpoints[1]

            sx_mm, sy_mm = self._px_to_world(s0[0], s0[1], grid_info)
            ex_mm, ey_mm = self._px_to_world(s1[0], s1[1], grid_info)

            # Drop only walls that carry a column on their line (beam above);
            # others stay flush to Level 1.
            top_offset = (beam_top_offset
                          if _wall_is_column_adjacent(sx_mm, sy_mm, ex_mm, ey_mm, footprints)
                          else 0.0)

            # Convert pixel thickness to mm using average px/mm
            px_per_mm = grid_info.get("pixels_per_mm", 1.0)
            if px_per_mm > 0:
                thickness_mm = wall.get("thickness", self.default_wall_thickness * px_per_mm) / px_per_mm
            else:
                thickness_mm = self.default_wall_thickness

            params = {
                "id":            wall.get("id"),
                "start_point":   {"x": sx_mm, "y": sy_mm, "z": 0.0},
                "end_point":     {"x": ex_mm, "y": ey_mm, "z": 0.0},
                "thickness":     round(thickness_mm, 1),
                "height":        wall.get("ceiling_height", default_h),
                "material":      wall.get("material", "Concrete"),
                "is_structural": wall.get("structural", False),
                "function":      wall.get("wall_function", "Interior"),
                "level":         "Level 0",
                "top_level":     "Level 1",
                "top_offset":    top_offset,   # mm, negative → drop below Level 1 by one beam depth
            }
            # Curved wall: carry a third point ON the arc so the add-in can rebuild it via
            # Arc.Create(start, end, mid). Same px->world+Y-flip as the endpoints — no angle
            # math crosses the language boundary. Absent/`line` stays a straight Line.CreateBound.
            arc_mid = wall.get("arc_mid")
            if wall.get("kind") == "arc" and arc_mid is not None:
                mx_mm, my_mm = self._px_to_world(arc_mid[0], arc_mid[1], grid_info)
                params["kind"] = "arc"
                params["mid_point"] = {"x": mx_mm, "y": my_mm, "z": 0.0}
            walls_params.append(params)
        return walls_params

    def _build_core_wall_parameters(
        self, core_walls_2d: List[Dict], grid_info: Dict,
        wall_height_mm: float | None = None, beam_clearance_mm: float = 0.0,
    ) -> List[Dict]:
        """A core wall is a filled poché region. Convert its pixel `outline` to a
        world-mm ring and emit `edges` (consecutive world point pairs, closing the
        loop) so the Revit add-in builds one wall per edge — plus the `outline`
        itself for the glTF prism. Same px->world + Y-flip as ordinary walls, so
        core walls and walls can never mirror relative to each other."""
        DEFAULT_CORE_WALL_THICKNESS_MM = 200.0
        out: List[Dict] = []
        for cw in core_walls_2d:
            raw = cw.get("outline") or cw.get("polygon") or cw.get("points") or []
            world_pts: List[Dict] = []
            for p in raw:
                px, py = (p.get("x"), p.get("y")) if isinstance(p, dict) else (p[0], p[1])
                x_mm, y_mm = self._px_to_world(float(px), float(py), grid_info)
                world_pts.append({"x": x_mm, "y": y_mm, "z": 0.0})
            if len(world_pts) < 3:
                continue
            edges = [
                {"start_point": world_pts[i], "end_point": world_pts[(i + 1) % len(world_pts)]}
                for i in range(len(world_pts))
            ]
            # Core walls (lift/stair poché rings) always clear the full beam depth
            # when the clearance feature is on — unlike ordinary walls they are closed
            # loops, not centrelines, so the per-column adjacency gate doesn't map, and
            # a structural core almost always carries floor framing. The `else 0.0`
            # keeps a clean 0.0 (not -0.0) when clearance is off.
            core_top_offset = -round(float(beam_clearance_mm), 1) if beam_clearance_mm else 0.0
            out.append({
                "id":        cw.get("id"),
                "outline":   world_pts,
                "edges":     edges,
                "thickness": cw.get("thickness", DEFAULT_CORE_WALL_THICKNESS_MM),
                "height":    cw.get("height", wall_height_mm if wall_height_mm is not None else self.default_wall_height),
                "material":  cw.get("material", "Concrete"),
                "level":     "Level 0",
                "top_level":  "Level 1",
                "top_offset": core_top_offset,
            })
        return out

    def _build_opening_parameters(
        self, openings_2d: List[Dict], grid_info: Dict, o_type: str
    ) -> List[Dict]:
        """Generate parameters for FamilyInstance creation (Doors / Windows)."""
        opening_params = []
        for op in openings_2d:
            center = op.get("center", [0.0, 0.0])
            cx_mm, cy_mm = self._px_to_world(center[0], center[1], grid_info)

            # Width / height from pixel bbox, converted via px_per_mm
            px_per_mm = grid_info.get("pixels_per_mm", 1.0)
            bbox = op.get("bbox", [0, 0, 0, 0])
            w_px = abs(bbox[2] - bbox[0]) if len(bbox) >= 4 else 0.0
            h_px = abs(bbox[3] - bbox[1]) if len(bbox) >= 4 else 0.0
            width_mm  = (w_px / px_per_mm) if px_per_mm > 0 else (900 if o_type == "door" else 1200)
            height_mm = (h_px / px_per_mm) if px_per_mm > 0 else (self.default_door_height if o_type == "door" else self.default_window_height)

            param = {
                "id":           op.get("id"),
                "location":     {
                    "x": cx_mm,
                    "y": cy_mm,
                    "z": 0.0 if o_type == "door" else self.default_sill_height,
                },
                "width":        round(max(width_mm,  200.0), 1),
                "height":       round(max(height_mm, 400.0), 1),
                "type_name":    op.get("door_type" if o_type == "door" else "window_type", "Standard"),
                "host_wall_id": op.get("host_wall_id"),
                "level":        "Level 0",
            }
            if o_type == "door":
                param["swing_direction"] = op.get("swing_direction", "Right")
            opening_params.append(param)
        return opening_params

    def _build_column_parameters(
        self,
        columns_2d: List[Dict],
        grid_info: Dict,
        path_centroids_mm: Optional[List[Tuple[float, float]]] = None,
    ) -> List[Dict]:
        """Thin delegate to `columns.geometry.build_column_parameters`.

        Threads `GeometryGenerator` instance state (px_to_world, the
        minimum column section floor, default wall height) through as
        explicit kwargs so the column package can be unit-tested without
        instantiating this whole class."""
        from backend.services.columns.geometry import build_column_parameters
        return build_column_parameters(
            columns_2d, grid_info, path_centroids_mm,
            px_to_world=self._px_to_world,
            min_column_mm=self._min_column_mm,
            default_wall_height=self.default_wall_height,
            default_column_mm=self._default_column_mm,
        )

    # ------------------------------------------------------------------
    # Structural element stubs — populated once detection agents are trained
    # ------------------------------------------------------------------

    def _build_structural_framing_parameters(
        self,
        elements: List[Dict],
        grid_info: Dict,
        level0_elev: float,
        slab_regions: Optional[List[Dict]] = None,
    ) -> List[Dict]:
        """Convert detected beam bboxes to Revit StructuralFraming recipe entries.

        The YOLO bbox is used ONLY for the beam's centre-line (long axis + span).
        The cross-section is the project default (DEFAULT_BEAM_WIDTH_MM ×
        DEFAULT_BEAM_DEPTH_MM, 800×800 for concrete to match the column default)
        unless the admittance layer supplies `section_width_mm` / `section_depth_mm`
        from a parsed annotation label — we never infer the section from the
        bbox short side (it's a drafting-line thickness, not a structural size,
        and produces hallucinated type names like "1050x800mm").

        Z convention: the insertion Z is the beam TOP elevation (NOT the
        centroid). The beam top AND the slab top both sit exactly on the
        Level 0 line — the two are flush. Both bodies hang downward from
        Level 0: the beam by depth_mm, the slab by slab_thickness, into
        the foundation zone below.

        The per-beam slab_thickness (resolved by `_beam_slab_thickness`
        from OCR'd NSP/CIS zone codes via point-in-polygon against the
        slab regions) is attached to each beam entry as metadata for
        downstream consumers.

            z_mm = Level0     # = beam top elevation, on the Level 0 line

        Empirical note: the Add-in leaves Z_JUSTIFICATION=Center (1), but
        for the project's RC framing family the insertion curve actually
        lands at the beam TOP in the rendered model — the family's
        internal reference plane is top-referenced. If the family is ever
        swapped (e.g. for steel), re-verify that this still holds and
        adjust either this formula or the Z_JUSTIFICATION value.
        """
        params: List[Dict] = []

        for elem in elements:
            # Admittance layer may have rejected this element; orchestrator
            # usually filters those, but guard here too.
            decision = elem.get("admittance_decision") or {}
            if decision.get("action") == REJECT:
                continue
            bbox = elem.get("bbox")
            if not bbox or len(bbox) < 4:
                continue

            x1_px, y1_px, x2_px, y2_px = bbox[0], bbox[1], bbox[2], bbox[3]

            x1_mm, y1_mm = self._px_to_world(x1_px, y1_px, grid_info)
            x2_mm, y2_mm = self._px_to_world(x2_px, y2_px, grid_info)

            dx = abs(x2_mm - x1_mm)
            dy = abs(y2_mm - y1_mm)
            mid_x = (x1_mm + x2_mm) / 2.0
            mid_y = (y1_mm + y2_mm) / 2.0

            metadata = elem.get("admittance_metadata") or {}
            width_mm = float(metadata.get("section_width_mm") or self.default_beam_width)
            depth_mm = float(metadata.get("section_depth_mm") or self.default_beam_depth)

            slab_thickness = self._beam_slab_thickness(mid_x, mid_y, slab_regions)
            z_mm = level0_elev      # beam top level is right at Level 0 elevation

            if dx >= dy:
                start = {"x": min(x1_mm, x2_mm), "y": mid_y, "z": z_mm}
                end   = {"x": max(x1_mm, x2_mm), "y": mid_y, "z": z_mm}
            else:
                start = {"x": mid_x, "y": min(y1_mm, y2_mm), "z": z_mm}
                end   = {"x": mid_x, "y": max(y1_mm, y2_mm), "z": z_mm}

            span = abs(end["x"] - start["x"]) + abs(end["y"] - start["y"])
            if span < 10.0:   # skip degenerate detections (< 10 mm span)
                continue

            max_dim = max(width_mm, depth_mm)
            min_dim = min(width_mm, depth_mm)

            # Default to concrete (RC): CJY_RC Structural Framing is the project's
            # standard beam family. Only switch to steel when the admittance layer
            # explicitly identified the material as steel.
            material = metadata.get("material") or "rc"
            family_prefix = {"rc": "RCBeam", "steel": "SteelBeam"}.get(material, "RCBeam")
            entry = {
                "id":          elem.get("id"),
                "start_point": start,
                "end_point":   end,
                "width":       round(width_mm, 1),
                "depth":       round(depth_mm, 1),
                "level":       "Level 0",
                "family_type": f"{family_prefix}{int(max_dim)}x{int(min_dim)}mm",
                "slab_thickness": round(slab_thickness, 1),
            }
            if material:
                entry["material"] = material
            params.append(entry)

        return params

    def _build_stairs_parameters(self, elements: List[Dict]) -> List[Dict]:
        return []

    def _build_lift_parameters(self, elements: List[Dict]) -> List[Dict]:
        return []

    def _build_slab_parameters(
        self,
        slabs_2d: List[Dict],
        grid_info: Dict,
        zone_labels_mm: Optional[List[Tuple[str, float, float]]] = None,
        slab_legend: Optional[Dict[str, float]] = None,
    ) -> List[Dict]:
        """Generate Revit slab parameters from SlabDetectionAgent output.

        Each detected slab bbox becomes a flat boundary polygon. Thickness is
        resolved from a containing zone label (if any) via NOTES legend or a
        self-describing code; otherwise falls back to default_floor_thickness.

        Z convention: `elevation = 0.0` means the slab TOP sits on the
        Level 0 line — flush with the beam top. Revit's Floor.Create
        extrudes the body downward from the boundary curve, so the slab
        body hangs slab_thickness below Level 0 into the foundation zone.
        """
        params: List[Dict] = []
        for i, slab in enumerate(slabs_2d):
            bbox = slab.get("bbox")
            if not bbox or len(bbox) < 4:
                continue
            x1, y1, x2, y2 = bbox[0], bbox[1], bbox[2], bbox[3]
            boundary_mm = [
                {"x": xm, "y": ym}
                for xm, ym in (
                    self._px_to_world(pt[0], pt[1], grid_info)
                    for pt in [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
                )
            ]
            thickness = self._resolve_slab_thickness(
                boundary_mm, zone_labels_mm, slab_legend,
            )
            params.append({
                "id":              slab.get("id", f"slab_{i}"),
                "boundary_points": boundary_mm,
                "thickness":       thickness,
                "elevation":       0.0,
                "level":           "Level 0",
            })
        return params

    # ------------------------------------------------------------------
    # Per-region slab thickness resolution
    # ------------------------------------------------------------------

    def _resolve_slab_thickness(
        self,
        region_polygon_mm: List[Dict],
        zone_labels_mm: Optional[List[Tuple[str, float, float]]],
        legend: Optional[Dict[str, float]],
    ) -> float:
        """Return slab thickness for *region_polygon_mm* in mm.

        Tests each zone label's centre against the region polygon (ray-cast
        PIP). The first containing label is resolved via
        slab_thickness_parser.resolve_code_thickness; falls through to
        self.default_floor_thickness on any miss.
        """
        if not zone_labels_mm or len(region_polygon_mm) < 3:
            return float(self.default_floor_thickness)
        for code, lx, ly in zone_labels_mm:
            if not _point_in_polygon(lx, ly, region_polygon_mm):
                continue
            t = resolve_code_thickness(code, legend)
            if t is not None:
                return t
        return float(self.default_floor_thickness)

    def _beam_slab_thickness(
        self,
        mid_x: float,
        mid_y: float,
        slab_regions: Optional[List[Dict]],
    ) -> float:
        """Return thickness of the first slab region containing (mid_x, mid_y),
        or the uniform default when no region matches.

        Slab regions carry per-zone thicknesses parsed from the drawing's
        OCR'd NSP/CIS legend codes (see `_resolve_slab_thickness`); this
        lookup lets each beam carry the thickness of the slab above it.
        """
        if not slab_regions:
            return float(self.default_floor_thickness)
        for slab in slab_regions:
            poly = slab.get("boundary_points") or []
            if len(poly) >= 3 and _point_in_polygon(mid_x, mid_y, poly):
                return float(slab.get("thickness", self.default_floor_thickness))
        return float(self.default_floor_thickness)
