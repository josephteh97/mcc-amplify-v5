"""
Stage 7: glTF Exporter
Exports 3D geometry to glTF/GLB for web viewing.

Geometry exported:
  • Walls     — grey boxes oriented along wall axis
  • Columns   — grey boxes or cylinders
  • Doors     — brown thin boxes at door location
  • Windows   — light-blue thin boxes at sill height
  • Floors    — beige flat boxes from room boundary
  • Ceilings  — light-grey flat boxes at ceiling elevation
"""

import numpy as np
import trimesh
from pathlib import Path
from loguru import logger

from backend.services.columns.mesh import add_column_meshes_to_scene

# Column mesh + 3-state palette moved to columns/mesh.py (Phase 5).
# RGBA face colours for non-column geometry.
_GRID_LINE_RGBA          = (120, 140, 200, 200)   # muted blue
_GRID_LINE_THICKNESS_MM  = 50.0
# Construction joints on the floor plane — bright red so they stand out
# against the muted blue grid; sit just above z=0 so the column bases don't
# z-fight with them in the viewer.
_JOINT_LINE_RGBA         = (220,  40,  40, 230)
_JOINT_LINE_THICKNESS_MM = 80.0
_JOINT_LINE_Z_MM         = 5.0


class GltfExporter:

    async def export(self, geometry_data: dict, output_path: str) -> str:
        """Export geometry dict (from GeometryGenerator) to a .glb file."""
        logger.info(f"Exporting glTF to {output_path}")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)

        scene = trimesh.Scene()

        # Level name → elevation mm. Used so columns extend to their top-level
        # elevation (matching Revit) rather than a standalone `height` field —
        # otherwise beams placed at Level 1 elevation float above column tops.
        level_elev = {
            l["name"]: float(l.get("elevation", 0))
            for l in geometry_data.get("levels", [])
        }

        for idx, wall in enumerate(geometry_data.get("walls", [])):
            m = self._wall_mesh(wall)
            if m is not None:
                m.visual.face_colors = [200, 200, 200, 255]
                scene.add_geometry(m, geom_name=f"wall_{idx}")

        for idx, core_wall in enumerate(geometry_data.get("core_walls", [])):
            m = self._core_wall_mesh(core_wall)
            if m is not None:
                m.visual.face_colors = [110, 110, 120, 255]  # dark grey — structural core
                scene.add_geometry(m, geom_name=f"core_wall_{idx}")

        column_bucket_counts = add_column_meshes_to_scene(
            scene, geometry_data.get("columns", []), level_elev,
        )

        for idx, door in enumerate(geometry_data.get("doors", [])):
            m = self._opening_mesh(door, depth=100.0)
            if m is not None:
                m.visual.face_colors = [139, 90, 43, 255]    # brown
                scene.add_geometry(m, geom_name=f"door_{idx}")

        for idx, win in enumerate(geometry_data.get("windows", [])):
            m = self._opening_mesh(win, depth=50.0)
            if m is not None:
                m.visual.face_colors = [135, 206, 235, 200]  # sky-blue
                scene.add_geometry(m, geom_name=f"window_{idx}")

        for idx, slab in enumerate(geometry_data.get("slabs", [])):
            m = self._slab_mesh(slab)
            if m is not None:
                m.visual.face_colors = [220, 210, 190, 255]  # warm beige
                scene.add_geometry(m, geom_name=f"slab_{idx}")

        for idx, beam in enumerate(geometry_data.get("structural_framing", [])):
            m = self._beam_mesh(beam)
            if m is not None:
                m.visual.face_colors = [90, 75, 60, 255]    # dark concrete brown
                # Mesh name must match the recipe key + frontend ELEMENT_NAME_RE
                # ("structural_framing"), not "beam" — else click-to-highlight no-ops.
                scene.add_geometry(m, geom_name=f"structural_framing_{idx}")

        def _render_axis_segment(
            start, end, *, thickness_mm: float, z_mm: float,
            rgba, name: str,
        ) -> bool:
            try:
                m = self._axis_box_mesh(
                    start, end,
                    cross_w=thickness_mm, cross_h=thickness_mm, z_center=z_mm,
                )
            except Exception as exc:
                logger.debug(f"Axis-segment skipped ({name}): {exc}")
                return False
            if m is None:
                return False
            m.visual.face_colors = rgba
            scene.add_geometry(m, geom_name=name)
            return True

        # Render structural grid lines at z=0 so reviewers can place flagged
        # columns relative to grid (no need to cross-reference the PDF).
        for idx, grid in enumerate(geometry_data.get("grids", [])):
            _render_axis_segment(
                grid["start"], grid["end"],
                thickness_mm=_GRID_LINE_THICKNESS_MM, z_mm=0.0,
                rgba=_GRID_LINE_RGBA,
                name=f"grid_{grid.get('name') or idx}",
            )

        # Construction joints: each polyline → chain of thin red boxes on
        # the floor plane; one mesh per segment so L/Z bends render correctly.
        n_joint_segments = 0
        for j_idx, joint in enumerate(geometry_data.get("construction_joints", [])):
            poly = joint.get("polyline_mm") or []
            for s_idx in range(len(poly) - 1):
                if _render_axis_segment(
                    poly[s_idx], poly[s_idx + 1],
                    thickness_mm=_JOINT_LINE_THICKNESS_MM,
                    z_mm=_JOINT_LINE_Z_MM,
                    rgba=_JOINT_LINE_RGBA,
                    name=f"joint_{j_idx}_{s_idx}",
                ):
                    n_joint_segments += 1

        if len(scene.geometry) == 0:
            logger.warning("No geometry produced — adding placeholder floor plane")
            plane = trimesh.creation.box(extents=[1000, 1000, 1])
            plane.visual.face_colors = [180, 180, 180, 255]
            scene.add_geometry(plane)

        # BIM uses Z-up; glTF uses Y-up. Rotate the whole scene −90° about X
        # so columns extrude upward in viewers instead of toward the camera.
        z_up_to_y_up = trimesh.transformations.rotation_matrix(-np.pi / 2, [1, 0, 0])
        scene.apply_transform(z_up_to_y_up)

        scene.export(output_path)
        logger.info(
            f"glTF export complete — "
            f"columns:{len(geometry_data.get('columns', []))} "
            f"buckets:{column_bucket_counts} "
            f"framing:{len(geometry_data.get('structural_framing', []))} "
            f"walls:{len(geometry_data.get('walls', []))} "
            f"core-walls:{len(geometry_data.get('core_walls', []))} "
            f"slabs:{len(geometry_data.get('slabs', []))} "
            f"grids:{len(geometry_data.get('grids', []))} "
            f"joint-segments:{n_joint_segments}"
        )
        return output_path

    # ── Mesh builders ──────────────────────────────────────────────────────────

    def _axis_box_mesh(self, start: dict, end: dict, cross_w: float, cross_h: float, z_center: float):
        """Shared builder: oriented box along a start→end axis at the given z centre."""
        dx   = end["x"] - start["x"]
        dy   = end["y"] - start["y"]
        span = float(np.sqrt(dx ** 2 + dy ** 2))
        if span < 1.0:
            return None
        angle = float(np.arctan2(dy, dx))
        cx    = (start["x"] + end["x"]) / 2
        cy    = (start["y"] + end["y"]) / 2
        box   = trimesh.creation.box(extents=[span, cross_w, cross_h])
        T     = trimesh.transformations.translation_matrix([cx, cy, z_center])
        R     = trimesh.transformations.rotation_matrix(angle, [0, 0, 1])
        box.apply_transform(trimesh.transformations.concatenate_matrices(T, R))
        return box

    def _wall_mesh(self, wall: dict):
        try:
            thickness = float(wall.get("thickness", 200))
            # top_offset (mm, negative) drops the wall top to the beam soffit; the
            # preview mirrors Revit's top constraint so glTF and RVT agree.
            height    = float(wall.get("height", 2800)) + float(wall.get("top_offset", 0.0))
            height    = max(height, 100.0)
            if wall.get("kind") == "arc" and wall.get("mid_point") is not None:
                arc = self._arc_wall_mesh(wall, thickness, height)
                if arc is not None:
                    return arc  # collinear/degenerate falls through to the straight box
            return self._axis_box_mesh(
                wall["start_point"], wall["end_point"],
                thickness, height, height / 2,
            )
        except Exception as exc:
            logger.debug(f"Wall mesh skipped: {exc}")
            return None

    def _arc_wall_mesh(self, wall: dict, thickness: float, height: float):
        """Curved wall: rebuild the arc from start/end/mid (3-point) and sweep a box
        along a sampled polyline so the web preview shows the true curve, not its chord."""
        pts = self._arc_polyline(wall["start_point"], wall["end_point"], wall["mid_point"])
        if pts is None or len(pts) < 2:
            return None
        segs = []
        for (x0, y0), (x1, y1) in zip(pts[:-1], pts[1:]):
            box = self._axis_box_mesh({"x": x0, "y": y0}, {"x": x1, "y": y1},
                                      thickness, height, height / 2)
            if box is not None:
                segs.append(box)
        if not segs:
            return None
        return trimesh.util.concatenate(segs)

    def _core_wall_mesh(self, core_wall: dict):
        """Core wall (filled poché ring): sweep a box along each `edges` segment at
        the wall thickness, so the preview shows the same closed loop of walls the
        Revit add-in builds. One mesh per core wall (all edges concatenated)."""
        try:
            thickness = float(core_wall.get("thickness", 200))
            height    = float(core_wall.get("height", 2800)) + float(core_wall.get("top_offset", 0.0))
            height    = max(height, 100.0)
            segs = []
            for edge in core_wall.get("edges", []):
                box = self._axis_box_mesh(
                    edge["start_point"], edge["end_point"],
                    thickness, height, height / 2,
                )
                if box is not None:
                    segs.append(box)
            return trimesh.util.concatenate(segs) if segs else None
        except Exception as exc:
            logger.debug(f"Core-wall mesh skipped: {exc}")
            return None

    @staticmethod
    def _arc_polyline(s: dict, e: dict, m: dict, n: int = 28):
        """Sample the circle through start→mid→end into a polyline of world-mm points.

        Returns None on (near-)collinear input, so the caller draws a straight wall.
        """
        ax, ay = float(s["x"]), float(s["y"])
        bx, by = float(m["x"]), float(m["y"])
        cx_, cy_ = float(e["x"]), float(e["y"])
        d = 2.0 * (ax * (by - cy_) + bx * (cy_ - ay) + cx_ * (ay - by))
        if abs(d) < 1e-6:
            return None
        a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx_ * cx_ + cy_ * cy_
        ux = (a2 * (by - cy_) + b2 * (cy_ - ay) + c2 * (ay - by)) / d
        uy = (a2 * (cx_ - bx) + b2 * (ax - cx_) + c2 * (bx - ax)) / d
        r = float(np.hypot(ax - ux, ay - uy))
        a0 = float(np.arctan2(ay - uy, ax - ux))
        a1 = float(np.arctan2(cy_ - uy, cx_ - ux))
        am = float(np.arctan2(by - uy, bx - ux))
        two_pi = 2.0 * np.pi
        d_end = (a1 - a0) % two_pi
        d_mid = (am - a0) % two_pi
        # Sweep the way that actually passes through the mid point.
        ccw = d_mid <= d_end
        sweep = d_end if ccw else -(two_pi - d_end)
        return [(ux + r * float(np.cos(a0 + sweep * t)), uy + r * float(np.sin(a0 + sweep * t)))
                for t in np.linspace(0.0, 1.0, n + 1)]

    # `_column_mesh` moved to columns/mesh.py (Phase 5).

    def _opening_mesh(self, opening: dict, depth: float = 100.0):
        """Door or window — thin box placed at the given location."""
        try:
            loc    = opening["location"]
            width  = float(opening.get("width",  900))
            height = float(opening.get("height", 2100))
            z      = float(loc.get("z", 0))
            box    = trimesh.creation.box(extents=[width, depth, height])
            T = trimesh.transformations.translation_matrix([loc["x"], loc["y"], z + height / 2])
            box.apply_transform(T)
            return box
        except Exception as exc:
            logger.debug(f"Opening mesh skipped: {exc}")
            return None

    def _slab_mesh(self, slab: dict):
        """Floor or ceiling slab — flat box from boundary bounding rect.

        Convention: `elevation` is the slab TOP elevation (matches Revit's
        Floor.Create default, which extrudes the body downward from the
        boundary). The mesh therefore centres at elevation - thickness/2 so
        the preview shows the slab top flush with Level 0 (and flush with
        the beam top), body hanging into the foundation zone below.
        """
        try:
            pts = slab.get("boundary_points", [])
            if len(pts) < 3:
                return None
            xs  = [p["x"] for p in pts]
            ys  = [p["y"] for p in pts]
            w   = max(xs) - min(xs)
            d   = max(ys) - min(ys)
            if w < 1.0 or d < 1.0:
                return None
            cx        = (min(xs) + max(xs)) / 2
            cy        = (min(ys) + max(ys)) / 2
            thickness = float(slab.get("thickness", 200))
            elevation = float(slab.get("elevation", 0))
            mesh = trimesh.creation.box(extents=[w, d, thickness])
            T = trimesh.transformations.translation_matrix([cx, cy, elevation - thickness / 2])
            mesh.apply_transform(T)
            return mesh
        except Exception as exc:
            logger.debug(f"Slab mesh skipped: {exc}")
            return None

    def _beam_mesh(self, beam: dict):
        """Structural beam — box extruded along the start→end axis."""
        try:
            width = float(beam.get("width", 200))
            depth = float(beam.get("depth", 800))
            z     = float(beam["start_point"].get("z", 0.0))
            return self._axis_box_mesh(
                beam["start_point"], beam["end_point"],
                width, depth, z - depth / 2,
            )
        except Exception as exc:
            logger.debug(f"Beam mesh skipped: {exc}")
            return None
