"""Wall↔column reconciliation — column wins on a clash, no gap within reach.

Runs on the assembled recipe (Revit world mm, Y-up) where walls are centreline
segments (`start_point`/`end_point` + `thickness`) and columns are axis-aligned
rectangles (`location` + `width`×`depth`).  The wall UNet traces centrelines
continuously through junctions, so wall centrelines overrun into, pass through,
or stop just short of column footprints; the Revit add-in then builds walls from
raw centrelines with no join or column-cut, so those clashes/gaps reach the model
verbatim.  This pass resolves them in the recipe: the column always wins (its
footprint is never moved or resized) and only wall geometry is edited.

One mechanism handles every case.  Per wall, each nearby column is intersected
with the wall's infinite centreline (slab method) to a 1-D interval along the
segment; free endpoints are extended to a column face within `gap_close_mm`; then
the column intervals are subtracted from the (possibly extended) segment.  The
surviving sub-intervals are the reconciled walls — which yields trim (endpoint
interval removed → butts the face), split (interior interval removed → two
pieces), drop (whole segment covered → no survivors) and multi-column handling,
and is idempotent (after one pass nothing overlaps, so a re-run is a no-op).

Openings (doors/windows) carrying a `host_wall_id` are re-pointed to the
surviving piece they sit on when their host wall splits, so the recipe's host
references don't dangle in Revit (the glTF preview places openings by their own
`location`, so it is unaffected either way).
"""
from __future__ import annotations

import math

from loguru import logger

# Policy parameters (see the wall-column-reconciliation design). Tunable here.
_GAP_CLOSE_MM: float = 300.0   # max under-run an endpoint may have and still be extended to the face
_MIN_SEG_MM:   float = 100.0   # survivors shorter than this are not emitted (no slivers); matches _validate_recipe floor

# Geometric epsilon in mm — comfortably above double-precision error at ~1e5 mm
# coordinates, comfortably below the gap/min-segment scales. Keeps the pass
# idempotent: an endpoint already sitting on a face is not re-extended.
_EPS: float = 1e-3

# AABB column rect as packed by recipe_sanitizer._col_centers.
ColumnRect = tuple[float, float, float, float]   # (cx, cy, half_w, half_d)


def _line_box_interval(
    sx: float, sy: float, dx: float, dy: float,
    cx: float, cy: float, hw: float, hd: float,
) -> tuple[float, float] | None:
    """Slab method: param interval [u_in, u_out] where the infinite line
    P(u) = (sx,sy) + u·(dx,dy) (unit direction → u is mm) lies inside the
    axis-aligned column box, or None when the line misses the box."""
    lo, hi = -math.inf, math.inf
    for s, d, c, half in ((sx, dx, cx, hw), (sy, dy, cy, hd)):
        bmin, bmax = c - half, c + half
        if abs(d) < _EPS:                       # line parallel to this slab
            if s < bmin or s > bmax:
                return None                     # outside the slab → never enters
            continue                            # inside the slab for all u
        t1, t2 = (bmin - s) / d, (bmax - s) / d
        if t1 > t2:
            t1, t2 = t2, t1
        lo, hi = max(lo, t1), min(hi, t2)
    if hi - lo <= _EPS:                          # miss or tangent → no real penetration
        return None
    return lo, hi


def _subtract_intervals(
    lo: float, hi: float,
    covered: list[tuple[float, float]],
    min_len: float,
) -> list[tuple[float, float]]:
    """Return the maximal sub-intervals of [lo, hi] not covered by `covered`,
    dropping any shorter than `min_len`."""
    clipped = []
    for a, b in covered:
        a, b = max(a, lo), min(b, hi)
        if b - a > _EPS:
            clipped.append((a, b))
    if not clipped:
        survivors = [(lo, hi)]
    else:
        clipped.sort()
        merged = [list(clipped[0])]
        for a, b in clipped[1:]:
            if a <= merged[-1][1] + _EPS:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        survivors = []
        cur = lo
        for a, b in merged:
            if a - cur > _EPS:
                survivors.append((cur, a))
            cur = max(cur, b)
        if hi - cur > _EPS:
            survivors.append((cur, hi))
    return [(a, b) for a, b in survivors if (b - a) >= min_len]


def _survivor_id(wid, k: int):
    """Id for the k-th survivor of a split wall: piece 0 keeps the original id,
    later pieces get `{wid}__s{k+1}`. Single source for the child-id + opening
    re-host paths so the two never drift."""
    return wid if k == 0 else f"{wid}__s{k + 1}"


def reconcile_walls_columns(
    recipe: dict,
    columns: list[ColumnRect],
    *,
    gap_close_mm: float = _GAP_CLOSE_MM,
    min_seg_mm: float = _MIN_SEG_MM,
) -> list[str]:
    """Reconcile `recipe["walls"]` against `columns` in place; return action strings.

    `columns` are axis-aligned (cx, cy, half_w, half_d) rects in recipe mm
    (reuse recipe_sanitizer._col_centers). Columns are never modified.
    """
    walls = recipe.get("walls")
    if not walls or not columns:
        return []

    new_walls: list[dict] = []
    actions: list[str] = []

    # Index openings by the wall they're hosted on, so a split can re-point them.
    hosted: dict = {}
    for op in (recipe.get("doors") or []) + (recipe.get("windows") or []):
        h = op.get("host_wall_id")
        if h is not None:
            hosted.setdefault(h, []).append(op)

    for i, wall in enumerate(walls):
        if wall.get("kind") == "arc":       # curved walls are not straight segments — untouched
            new_walls.append(wall)
            continue
        sp, ep = wall.get("start_point") or {}, wall.get("end_point") or {}
        sx, sy = float(sp.get("x", 0.0)), float(sp.get("y", 0.0))
        ex, ey = float(ep.get("x", 0.0)), float(ep.get("y", 0.0))
        length = math.hypot(ex - sx, ey - sy)
        if length <= _EPS:                       # degenerate; leave untouched
            new_walls.append(wall)
            continue
        dx, dy = (ex - sx) / length, (ey - sy) / length

        # bbox prefilter: only columns within the wall's reach-expanded bbox
        wx0, wx1 = min(sx, ex) - gap_close_mm, max(sx, ex) + gap_close_mm
        wy0, wy1 = min(sy, ey) - gap_close_mm, max(sy, ey) + gap_close_mm
        intervals: list[tuple[float, float]] = []
        for cx, cy, hw, hd in columns:
            if cx + hw < wx0 or cx - hw > wx1 or cy + hd < wy0 or cy - hd > wy1:
                continue
            iv = _line_box_interval(sx, sy, dx, dy, cx, cy, hw, hd)
            if iv is not None:
                intervals.append(iv)

        if not intervals:
            new_walls.append(wall)
            continue

        # Gap extension: pull a free endpoint onto the nearest column face within reach.
        seg_hi = min((u_in for u_in, _ in intervals if length + _EPS < u_in <= length + gap_close_mm), default=length)
        seg_lo = max((u_out for _, u_out in intervals if -gap_close_mm <= u_out < -_EPS), default=0.0)

        survivors = _subtract_intervals(seg_lo, seg_hi, intervals, min_seg_mm)
        covered = (seg_hi - seg_lo) - sum(b - a for a, b in survivors)

        wid = wall.get("id")
        z = float(sp.get("z", 0.0))
        for k, (a, b) in enumerate(survivors):
            child = dict(wall)
            child["start_point"] = {"x": sx + a * dx, "y": sy + a * dy, "z": z}
            child["end_point"] = {"x": sx + b * dx, "y": sy + b * dy, "z": z}
            if wid is not None:
                child["id"] = _survivor_id(wid, k)
            new_walls.append(child)

        # Re-host openings onto the surviving piece they sit on. Only needed on a
        # split (≥2 survivors); a single survivor keeps the original id, so its
        # hosts stay valid. A dropped wall (0 survivors) leaves hosts as-is —
        # re-hosting across walls is out of scope.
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
                        f"opening_rehosted: {op.get('id', '?')} → {new_host} (wall {wid} split)"
                    )

        tag = f"wall[{i}]" + (f" {wid}" if wid else "")
        if seg_lo < -_EPS:
            actions.append(f"wall_gap_closed: {tag} start extended {-seg_lo:.0f}mm to column face")
        if seg_hi > length + _EPS:
            actions.append(f"wall_gap_closed: {tag} end extended {seg_hi - length:.0f}mm to column face")
        if not survivors:
            actions.append(f"wall_dropped_inside_column: {tag} centreline lies inside a column")
        elif len(survivors) >= 2:
            actions.append(f"wall_split_at_column: {tag} 1 wall → {len(survivors)} segments")
        elif covered > _EPS:
            actions.append(f"wall_trim_to_column: {tag} {covered:.0f}mm trimmed to column face")

    recipe["walls"] = new_walls
    if actions:
        logger.info("WallColumnReconciler: {} wall↔column fix(es) applied", len(actions))
    return actions
