"""Wall↔core-wall reconciliation — the core wall wins on a clash.

The requirement: an ordinary wall must give way to a core wall wherever they
collide. This is the sibling of `wall_column_reconciler` — same machinery, but a
core wall is a filled **polygon** (a shear / lift-core region), not an
axis-aligned box, so the "covered interval" is found by clipping the wall's
centreline against the polygon instead of against a box.

Runs on the assembled recipe (Revit world mm, Y-up). Per wall, every core-wall
polygon is intersected with the wall's infinite centreline to 1-D interval(s)
along the segment; those intervals are subtracted, yielding trim / split / drop
exactly as the column pass does. Core walls are never modified; only ordinary
`walls` are edited. Idempotent: after one pass no wall overlaps a core wall, so a
re-run is a no-op. Unlike the column pass there is **no** gap-extension — a wall
yields to a core wall, it is not pulled toward one.

`kind=="arc"` walls are left untouched (they are not straight segments), matching
the column reconciler. Openings on a split host are re-pointed to the surviving
piece so recipe host references don't dangle.
"""
from __future__ import annotations

import math

from loguru import logger

# Reuse the pure interval/id helpers — they carry no column-specific logic.
from backend.services.intelligence.wall_column_reconciler import (
    _EPS,
    _subtract_intervals,
    _survivor_id,
)

Polygon = list[tuple[float, float]]   # world-mm ring, [(x, y), …] (open or closed)

_MIN_SEG_MM: float = 100.0   # survivors shorter than this are not emitted (no slivers)


def _point_in_polygon(x: float, y: float, poly: Polygon) -> bool:
    """Ray-crossing point-in-polygon (even-odd). Boundary points count as inside
    within `_EPS` is not attempted — midpoints used by the caller sit well clear
    of edges."""
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            x_cross = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_cross:
                inside = not inside
    return inside


def _line_polygon_intervals(
    sx: float, sy: float, dx: float, dy: float, length: float, poly: Polygon,
) -> list[tuple[float, float]]:
    """Param intervals [u_in, u_out] (u in mm along the unit direction) where the
    segment P(u) = (sx,sy) + u·(dx,dy), 0 ≤ u ≤ length, lies inside `poly`.

    Collect the u of every edge crossing plus the segment ends, sort, and keep
    each consecutive span whose midpoint is inside the polygon."""
    us: list[float] = [0.0, length]
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        ex, ey = bx - ax, by - ay
        # Solve (sx,sy) + u·(dx,dy) = (ax,ay) + t·(ex,ey), 0 ≤ t ≤ 1.
        denom = dx * (-ey) - dy * (-ex)
        if abs(denom) < 1e-12:
            continue                       # segment parallel to this edge
        rx, ry = ax - sx, ay - sy
        u = (rx * (-ey) - ry * (-ex)) / denom
        t = (dx * ry - dy * rx) / denom
        if -_EPS <= t <= 1.0 + _EPS and -_EPS <= u <= length + _EPS:
            us.append(min(max(u, 0.0), length))
    us.sort()

    intervals: list[tuple[float, float]] = []
    for a, b in zip(us, us[1:]):
        if b - a <= _EPS:
            continue
        mid = (a + b) / 2.0
        if _point_in_polygon(sx + mid * dx, sy + mid * dy, poly):
            if intervals and a - intervals[-1][1] <= _EPS:
                intervals[-1] = (intervals[-1][0], b)   # merge touching spans
            else:
                intervals.append((a, b))
    return intervals


def reconcile_walls_core_walls(
    recipe: dict,
    core_wall_polys: list[Polygon],
    *,
    min_seg_mm: float = _MIN_SEG_MM,
) -> list[str]:
    """Reconcile `recipe["walls"]` against `core_wall_polys` in place; return
    action strings. Core walls are never modified. No-op when either side is
    empty — which is the case until the core-wall model is deployed."""
    walls = recipe.get("walls")
    if not walls or not core_wall_polys:
        return []

    new_walls: list[dict] = []
    actions: list[str] = []

    hosted: dict = {}
    for op in (recipe.get("doors") or []) + (recipe.get("windows") or []):
        h = op.get("host_wall_id")
        if h is not None:
            hosted.setdefault(h, []).append(op)

    # Prefilter: each polygon's AABB, so a wall only tests nearby cores.
    poly_boxes = [
        (min(p[0] for p in poly), min(p[1] for p in poly),
         max(p[0] for p in poly), max(p[1] for p in poly), poly)
        for poly in core_wall_polys if len(poly) >= 3
    ]

    for i, wall in enumerate(walls):
        if wall.get("kind") == "arc":       # curved walls are not straight segments
            new_walls.append(wall)
            continue
        sp, ep = wall.get("start_point") or {}, wall.get("end_point") or {}
        sx, sy = float(sp.get("x", 0.0)), float(sp.get("y", 0.0))
        ex, ey = float(ep.get("x", 0.0)), float(ep.get("y", 0.0))
        length = math.hypot(ex - sx, ey - sy)
        if length <= _EPS:
            new_walls.append(wall)
            continue
        dx, dy = (ex - sx) / length, (ey - sy) / length

        wx0, wx1 = min(sx, ex), max(sx, ex)
        wy0, wy1 = min(sy, ey), max(sy, ey)
        intervals: list[tuple[float, float]] = []
        for bx0, by0, bx1, by1, poly in poly_boxes:
            if bx1 < wx0 or bx0 > wx1 or by1 < wy0 or by0 > wy1:
                continue
            intervals.extend(_line_polygon_intervals(sx, sy, dx, dy, length, poly))

        if not intervals:
            new_walls.append(wall)
            continue

        survivors = _subtract_intervals(0.0, length, intervals, min_seg_mm)
        covered = length - sum(b - a for a, b in survivors)

        wid = wall.get("id")
        z = float(sp.get("z", 0.0))
        for k, (a, b) in enumerate(survivors):
            child = dict(wall)
            child["start_point"] = {"x": sx + a * dx, "y": sy + a * dy, "z": z}
            child["end_point"] = {"x": sx + b * dx, "y": sy + b * dy, "z": z}
            if wid is not None:
                child["id"] = _survivor_id(wid, k)
            new_walls.append(child)

        if wid is not None and len(survivors) >= 2 and hosted.get(wid):
            for op in hosted[wid]:
                loc = op.get("location") or {}
                u_op = (float(loc.get("x", sx)) - sx) * dx + (float(loc.get("y", sy)) - sy) * dy
                best_k, best_d = 0, math.inf
                for k, (a, b) in enumerate(survivors):
                    if a - _EPS <= u_op <= b + _EPS:
                        best_k = k
                        break
                    gap = min(abs(u_op - a), abs(u_op - b))
                    if gap < best_d:
                        best_k, best_d = k, gap
                new_host = _survivor_id(wid, best_k)
                if new_host != op.get("host_wall_id"):
                    op["host_wall_id"] = new_host
                    actions.append(
                        f"opening_rehosted: {op.get('id', '?')} → {new_host} (wall {wid} split by core wall)"
                    )

        tag = f"wall[{i}]" + (f" {wid}" if wid else "")
        if not survivors:
            actions.append(f"wall_dropped_inside_core_wall: {tag} centreline lies inside a core wall")
        elif len(survivors) >= 2:
            actions.append(f"wall_split_at_core_wall: {tag} 1 wall → {len(survivors)} segments")
        elif covered > _EPS:
            actions.append(f"wall_trim_to_core_wall: {tag} {covered:.0f}mm trimmed to core-wall face")

    recipe["walls"] = new_walls
    if actions:
        logger.info("WallCoreWallReconciler: {} wall↔core-wall fix(es) applied", len(actions))
    return actions
