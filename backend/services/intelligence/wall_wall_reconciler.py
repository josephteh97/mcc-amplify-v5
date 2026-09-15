"""Wall↔wall reconciliation — collinear overlaps merge, near-miss corners weld.

Runs on the assembled recipe (Revit world mm, Y-up) beside
`wall_column_reconciler`, and BEFORE it, so the column pass has the last word on
geometry and nothing can bridge a cut it made.

Two Revit complaints come from one root and neither had a pass.  The wall UNet
traces every wall independently, so one physical wall arrives as several
overlapping centrelines and a corner arrives as two ends that miss each other by
a few mm.  Revit reports the first as *"Highlighted walls overlap. One of them
may be ignored when Revit finds room boundaries"* and the second as *"Can't keep
elements joined"* — 18 and 28 elements on job `4ab002dd`.

`WallUtils.AllowWallJoinAtEnd`, which the add-in already calls on every wall,
only PERMITS a join; it cannot make one when the endpoints do not coincide.  And
the vectoriser does weld and close corners — but in PIXEL space
(`walls/graph_regularize.py`).  The recipe is mm after grid interpolation, which
reintroduces near-misses that pixel-space welding never saw.

**Merge only on a genuine overlap.**  Collinear walls that merely abut, or miss
by a hair, are left to the weld pass.  Bridging a gap is a claim that there is
wall in it; a merge of two overlapping walls only ever spans the UNION of ground
one of them already claimed.

Thickness of a survivor is the THICKEST of its inputs.  The inputs describe one
wall, and the thin reading is the one that lost pixels — `min_thickness_px`
already drops pen strokes upstream, so a survivor here is never a stroke.
"""
from __future__ import annotations

import math
from collections import defaultdict

from loguru import logger

# Policy parameters. Collinearity is deliberately tight: walls reach here after
# orthogonal regularization, so anything further apart than this is two walls.
_ANGLE_TOL_DEG: float = 2.0     # parallel to within this to be the same wall
_OFFSET_FLOOR_MM: float = 50.0  # ...and centrelines at least this close, plus
                                # half the thinner wall, so a corridor's two
                                # sides can never merge into one.

# An endpoint pair closer than this is one corner that missed. Half a typical
# 200 mm wall: big enough for interpolation error, small enough that two genuine
# wall ends a door apart are never welded together.
_WELD_MM: float = 100.0

# Merge and weld feed each other (see reconcile_walls_walls). Measured on job
# 4ab002dd the cascade settles in 3 rounds; 8 leaves room without letting a
# pathological recipe spin.
_MAX_PASSES: int = 8

_EPS: float = 1e-3


def _axis(wall: dict):
    """(sx, sy, dx, dy, length) with the direction canonicalised into the upper
    half-plane, so two walls drawn in opposite senses share one angle and one
    signed perpendicular offset."""
    sp, ep = wall.get("start_point") or {}, wall.get("end_point") or {}
    sx, sy = float(sp.get("x", 0.0)), float(sp.get("y", 0.0))
    ex, ey = float(ep.get("x", 0.0)), float(ep.get("y", 0.0))
    length = math.hypot(ex - sx, ey - sy)
    if length <= _EPS:
        return None
    dx, dy = (ex - sx) / length, (ey - sy) / length
    if dy < -_EPS or (abs(dy) <= _EPS and dx < 0.0):
        # Flipping the direction moves the origin to the other end with it. Keep
        # the drawn start and the wall spans [-length, 0] instead of [0, length],
        # which reads as a wall somewhere it is not — the projection arithmetic
        # below assumes the origin is the low end.
        dx, dy, sx, sy = -dx, -dy, ex, ey
    return sx, sy, dx, dy, length


def _angle_deg(dx: float, dy: float) -> float:
    return math.degrees(math.atan2(dy, dx)) % 180.0


def _angle_gap(a: float, b: float) -> float:
    """Separation of two mod-180 angles — 179.5° and 0.5° are 1° apart."""
    d = abs(a - b) % 180.0
    return min(d, 180.0 - d)


def _perp_offset(sx: float, sy: float, dx: float, dy: float) -> float:
    """Signed distance from the origin to the wall's infinite centreline."""
    return sx * -dy + sy * dx


class _Union:
    """Smallest union-find that does the job — clusters are wall indices."""

    def __init__(self, n: int):
        self._parent = list(range(n))

    def find(self, a: int) -> int:
        while self._parent[a] != a:
            self._parent[a] = self._parent[self._parent[a]]
            a = self._parent[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[rb] = ra

    def groups(self) -> dict:
        out: dict = defaultdict(list)
        for i in range(len(self._parent)):
            out[self.find(i)].append(i)
        return out


def _hosted_openings(recipe: dict) -> dict:
    hosted: dict = defaultdict(list)
    for op in (recipe.get("doors") or []) + (recipe.get("windows") or []):
        h = op.get("host_wall_id")
        if h is not None:
            hosted[h].append(op)
    return hosted


def _merge_collinear(recipe: dict, walls: list[dict]) -> tuple[list[dict], list[str]]:
    """Union collinear walls whose bodies genuinely overlap; one survivor each."""
    axes = [_axis(w) for w in walls]
    live = [i for i, a in enumerate(axes) if a is not None]

    # Bucket by angle so the pairwise test only runs on plausible partners. The
    # neighbouring bucket is checked too (with wraparound), or a pair either side
    # of a bucket edge would never be compared.
    buckets: dict = defaultdict(list)
    n_buckets = max(1, int(180.0 // _ANGLE_TOL_DEG))
    for i in live:
        sx, sy, dx, dy, _ = axes[i]
        buckets[int(_angle_deg(dx, dy) // _ANGLE_TOL_DEG) % n_buckets].append(i)

    union = _Union(len(walls))
    for key, members in buckets.items():
        near = members + buckets.get((key + 1) % n_buckets, [])
        for pos, i in enumerate(members):
            sxi, syi, dxi, dyi, li = axes[i]
            ai, oi = _angle_deg(dxi, dyi), _perp_offset(sxi, syi, dxi, dyi)
            ti = float(walls[i].get("thickness") or 0.0)
            for j in near[pos + 1:]:
                if j == i:
                    continue
                sxj, syj, dxj, dyj, lj = axes[j]
                if _angle_gap(ai, _angle_deg(dxj, dyj)) > _ANGLE_TOL_DEG:
                    continue
                tj = float(walls[j].get("thickness") or 0.0)
                reach = max(_OFFSET_FLOOR_MM, 0.5 * min(ti, tj)) if ti and tj else _OFFSET_FLOOR_MM
                if abs(oi - _perp_offset(sxj, syj, dxj, dyj)) > reach:
                    continue
                # Both projected onto i's direction; overlap must be real, not a touch.
                ui = (0.0, li)
                a = (sxj - sxi) * dxi + (syj - syi) * dyi
                uj = tuple(sorted((a, a + lj * (dxj * dxi + dyj * dyi))))
                if min(ui[1], uj[1]) - max(ui[0], uj[0]) > _EPS:
                    union.union(i, j)

    hosted = _hosted_openings(recipe)
    out: list[dict] = []
    actions: list[str] = []
    for members in union.groups().values():
        # Only walls with a direction are ever unioned, so a group larger than one
        # is all real. A zero-length wall is a singleton and passes through
        # untouched rather than being filtered out of the recipe.
        if len(members) == 1:
            out.append(walls[members[0]])
            continue

        # The longest member carries the survivor's identity and direction; the
        # others are absorbed into it.
        keep = max(members, key=lambda m: axes[m][4])
        sx, sy, dx, dy, _ = axes[keep]
        lo = hi = 0.0
        for m in members:
            mx, my, mdx, mdy, ml = axes[m]
            a = (mx - sx) * dx + (my - sy) * dy
            b = a + ml * (mdx * dx + mdy * dy)
            lo, hi = min(lo, a, b), max(hi, a, b)

        survivor = dict(walls[keep])
        z = float((walls[keep].get("start_point") or {}).get("z", 0.0))
        survivor["start_point"] = {"x": sx + lo * dx, "y": sy + lo * dy, "z": z}
        survivor["end_point"] = {"x": sx + hi * dx, "y": sy + hi * dy, "z": z}
        thickest = max((float(walls[m].get("thickness") or 0.0) for m in members), default=0.0)
        if thickest > 0.0:
            survivor["thickness"] = thickest
        out.append(survivor)

        kept_id = walls[keep].get("id")
        for m in members:
            if m == keep:
                continue
            for op in hosted.get(walls[m].get("id"), []):
                op["host_wall_id"] = kept_id
        actions.append(
            f"wall_merge_collinear: {len(members)} overlapping walls -> {kept_id} "
            f"({hi - lo:.0f} mm, thickness {thickest:.0f} mm)"
        )
    return out, actions


def _weld_corners(walls: list[dict], weld_mm: float) -> list[str]:
    """Snap each cluster of near-miss endpoints onto ONE point, in place.

    BY CLUSTER, NOT BY PAIR. Three walls meeting at a corner give three ends, and
    welding them two at a time never converges: the pair that goes first lands on
    a point the third is not on, the next round moves it to meet the third, and
    the round after moves it back. Measured — the pairwise version was still
    changing the recipe after eight passes on a three-wall fixture.

    A cluster of exactly two non-parallel walls goes to their centrelines'
    intersection, which is the true corner and where Revit expects both to end.
    Anything else goes to the cluster's centroid: three or more walls have no one
    intersection, and parallel ends (a butt gap) have none at all.
    """
    ends: list[tuple[int, str]] = [(i, k) for i in range(len(walls))
                                   for k in ("start_point", "end_point")]

    def pt(e: tuple[int, str]) -> tuple[float, float]:
        p = walls[e[0]].get(e[1]) or {}
        return float(p.get("x", 0.0)), float(p.get("y", 0.0))

    # Cell size = weld reach, so a 3×3 sweep covers every pair within it.
    cells: dict = defaultdict(list)
    for idx, e in enumerate(ends):
        x, y = pt(e)
        cells[(int(x // weld_mm), int(y // weld_mm))].append(idx)

    union = _Union(len(ends))
    for (cx, cy), members in cells.items():
        near: list = []
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                near.extend(cells.get((gx, gy), ()))
        for a in members:
            xa, ya = pt(ends[a])
            for b in near:
                if b <= a:
                    continue
                xb, yb = pt(ends[b])
                if math.hypot(xb - xa, yb - ya) <= weld_mm:
                    union.union(a, b)

    welded = 0
    for group in union.groups().values():
        if len(group) < 2:
            continue
        pts = [pt(ends[g]) for g in group]
        spread = max(math.dist(p, q) for p in pts for q in pts)
        if spread <= _EPS:
            continue                    # already one point; welding it reports a no-op
        # Proximity is transitive, so a line of ends each just inside the reach
        # chains into one cluster spanning far more than it. Anything that wide is
        # not one corner and is left exactly as it is.
        if spread > 2.0 * weld_mm:
            continue
        target = None
        if len(group) == 2:
            (i, _), (j, _) = ends[group[0]], ends[group[1]]
            if i != j:
                corner = _corner_of(walls[i], walls[j])
                if corner and all(math.dist(corner, p) <= weld_mm for p in pts):
                    target = corner
        if target is None:
            target = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        for g in group:
            i, k = ends[g]
            p = dict(walls[i].get(k) or {})
            p["x"], p["y"] = target
            walls[i][k] = p
        welded += 1

    return [f"wall_weld_corner: {welded} corner(s) closed within {weld_mm:.0f} mm"] if welded else []


def _corner_of(a: dict, b: dict) -> tuple[float, float] | None:
    """Where two non-parallel wall centrelines cross, or None if they are parallel."""
    aa, ba = _axis(a), _axis(b)
    if aa is None or ba is None:
        return None
    ax, ay, adx, ady, _ = aa
    bx, by, bdx, bdy, _ = ba
    det = adx * -bdy - ady * -bdx
    if abs(det) < 1e-6:                     # parallel: no single corner
        return None
    rx, ry = bx - ax, by - ay
    t = (rx * -bdy - ry * -bdx) / det
    return ax + t * adx, ay + t * ady


def reconcile_walls_walls(
    recipe: dict,
    *,
    weld_mm: float = _WELD_MM,
) -> list[str]:
    """Merge overlapping collinear walls and weld near-miss corners, in place.

    ONE PASS IS NOT ENOUGH, and the unit fixtures could not show it — measured on
    job `4ab002dd`, a second call still found five things to do. Welding moves
    endpoints, and two collinear walls that merely abutted before can overlap
    after, which is a merge the first pass could not see. Same cascade
    `graph_regularize` already loops over, for the same reason.

    Merging strictly reduces the wall count; welding does not strictly reduce
    anything (closing one corner can bring a third end into reach), so the cap is
    load-bearing rather than defensive. Reaching it is logged, never silent.
    """
    all_walls = recipe.get("walls")
    if not all_walls or len(all_walls) < 2:
        return []

    # Curved walls are not straight segments: keep them out of collinear-merge / corner-weld
    # and re-append untouched. Merging an arc against a line by its chord would delete it.
    arcs = [w for w in all_walls if w.get("kind") == "arc"]
    walls = [w for w in all_walls if w.get("kind") != "arc"]
    if len(walls) < 2:
        return []
    recipe["walls"] = walls

    before = len(walls)
    actions: list[str] = []
    for _ in range(_MAX_PASSES):
        merged, round_actions = _merge_collinear(recipe, recipe["walls"])
        recipe["walls"] = merged
        round_actions += _weld_corners(merged, weld_mm)
        if not round_actions:
            break
        actions += round_actions
    else:
        logger.warning("wall↔wall: still changing after {} passes — stopping here, "
                       "the recipe is usable but not settled", _MAX_PASSES)

    if before != len(recipe["walls"]):
        logger.info("wall↔wall: {} wall(s) merged away ({} -> {})",
                    before - len(recipe["walls"]), before, len(recipe["walls"]))
    if arcs:
        recipe["walls"] = recipe["walls"] + arcs
    return actions
