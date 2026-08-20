"""Topology-first graph regularization — the single geometric-consistency
stage of the wall vectorizer.

v5 ADDITION — not present in upstream wall-detector's wall_runtime. Future
re-imports of the vendored package must keep this module and its call site
in vectorize.py. It replaces (and is the reason the v5 driver no longer
calls) the upstream pre-weld passes: `merge_collinear`, `regularize_segments`
and pre-weld orthogonality flagging — and it replaced the former v5 repair
module `square.py`.

Why this stage exists: junction welding (`build_traces_and_junctions`) is
what decides which endpoints are *the same point* — it fixes the topology.
In the upstream order every consistency pass ran BEFORE welding, so welding
invalidated each pass's invariant one by one (off-axis tilt on regularized
walls; 2° kinks between stubs whose endpoints only welding fused), and each
broken invariant spawned its own repair pass. Inverting the order ends that:
weld first, then establish every invariant exactly once on the final graph.
No pass after this stage may move junctions.

Order of operations on the welded graph:

  1. Classification — a trace within `ortho_tolerance_deg` of an axis is
     axis-constrained; everything else is diagonal and is never
     straightened.
  2. Component solve — axis-constrained vertical traces tie their junctions
     into one x-component (union-find), horizontal traces into y-components;
     each component takes the mean of its member traces' midline coordinate
     and every member junction gets exactly that value. An L-corner junction
     sits in one x- and one y-component, landing on (x_vertical,
     y_horizontal): both walls exactly axis-true, one shared point — exact
     by construction, no iteration.
     TODO(grid-snap): when v5 wires real grid lines into wall detection,
     snap component coordinates to nearby grid axes here (whole components,
     not individual segments).
  3. Chain collapse — a junction with exactly two incident traces that
     continue each other within `collinear_merge_angle_deg` is dissolved and
     the traces merged. Runs AFTER the solve because the solve is what
     creates much of the collinearity to collapse: two stubs 8° apart
     pre-solve become exactly collinear once both are solved onto the same
     axis component. A hairpin (both traces leaving the junction in the
     same direction) is never merged.

  After each collapse, short connectors are dissolved — a trace below
  `min_segment_length_px` carrying arms at BOTH ends is the chamfer the
  skeleton leaves where two thick walls turn a corner, and the min-length
  filter below would delete it, leaving both arms ending in mid-air with
  nothing shared for Revit to join to (a trimmed corner). Its two junctions
  become one instead, which the next solve squares off exactly.

  Then three trace-removing reductions run: min-length,
  phantom thickness (traces thinner than `min_thickness_px` are pen
  strokes/leaders, not walls), and parallel-duplicate dedup (two traces
  whose bodies interpenetrate beyond joint scale describe ONE wall — the
  thicker/longer survives; L/T corner contact and grazes are excluded by
  the joint-scale span test). Thickness comes from an EDT sampler the
  driver passes in (one distance transform per job).

  Then corner closure repairs weld near-misses (endpoints offset just past
  the weld radius never got a shared junction, so Revit cannot join the
  walls and the overshoot penetrates the neighbor's body): same-corner
  junction clusters within 2× the weld radius are consolidated outright,
  and remaining free ends within body+weld reach of another wall's end
  region merge onto its end junction at the true line intersection.
  Invariant on exit: no wall endpoint terminates inside another wall's
  body without sharing a junction with it.

  All of it alternates to fixpoint: a collapse can drag a near-axis trace
  into the classification band, and a removal can turn a T into a
  collinear pair for the next collapse; every step strictly reduces the
  trace count, so the loop terminates. At fixpoint every trace is either
  exactly on-axis or farther than `ortho_tolerance_deg` off it — which is
  why the recorded flag (step 4) is always truthful.

  4. Refresh — trace centerlines/length/orientation from final junction
     positions; `is_orthogonal` recorded from the final geometry at
     `ortho_classify_tol_deg`; junction degree/kind/member lists rebuilt.
"""
from __future__ import annotations

from math import hypot
from typing import Dict, List, Tuple

from loguru import logger

from backend.services.walls.config import WallConfig
from backend.services.walls.geometry import (
    is_orthogonal,
    line_intersection,
    segment_angle_mod180,
)
from backend.services.walls.types import JunctionPoint, Point, WallTrace


class _DSU:
    """Minimal union-find over junction ids."""

    def __init__(self):
        self.parent: Dict[int, int] = {}

    def find(self, a: int) -> int:
        self.parent.setdefault(a, a)
        root = a
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[a] != root:  # path compression
            self.parent[a], a = root, self.parent[a]
        return root

    def union(self, a: int, b: int) -> None:
        self.parent[self.find(a)] = self.find(b)


def _trace_dir_diff(t1: WallTrace, t2: WallTrace) -> float:
    """Line-direction difference of two traces in degrees, mod 180."""
    d = abs(segment_angle_mod180((t1.centerline[0], t1.centerline[-1]))
            - segment_angle_mod180((t2.centerline[0], t2.centerline[-1]))) % 180.0
    return min(d, 180.0 - d)


def _other_end(t: WallTrace, jid: int) -> int:
    return t.end_junction_id if t.start_junction_id == jid else t.start_junction_id


def _classify_kind(degree: int) -> str:
    if degree <= 1:
        return "endpoint"
    if degree == 2:
        return "L"
    if degree == 3:
        return "T"
    return "cross"


def _collapse_chains(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    tol_deg: float,
) -> Tuple[List[WallTrace], Dict[int, JunctionPoint], bool]:
    """Merge near-collinear continuations through two-trace junctions.

    Iterates full passes until stable; every merge strictly reduces the
    trace count, so it terminates. Returns (traces, jmap, merged_anything).
    """
    merged_total = False
    alive = {t.id: t for t in traces}
    while True:
        incident: Dict[int, List[int]] = {}
        for tid, t in alive.items():
            incident.setdefault(t.start_junction_id, []).append(tid)
            incident.setdefault(t.end_junction_id, []).append(tid)

        merged_any = False
        for jid, tids in incident.items():
            if len(tids) != 2 or tids[0] == tids[1]:
                continue  # not a two-trace junction (or a self-loop)
            t1, t2 = alive.get(tids[0]), alive.get(tids[1])
            if t1 is None or t2 is None:
                continue  # consumed earlier this pass
            a = _other_end(t1, jid)
            b = _other_end(t2, jid)
            if a == b or a == jid or b == jid:
                continue  # would create a self-loop / degenerate 2-gon
            if _trace_dir_diff(t1, t2) >= tol_deg:
                continue  # genuine corner
            # Hairpin guard: the traces must CONTINUE through the junction,
            # i.e. leave it in opposite directions, not double back.
            pj, pa, pb = jmap[jid].position, jmap[a].position, jmap[b].position
            va = (pa[0] - pj[0], pa[1] - pj[1])
            vb = (pb[0] - pj[0], pb[1] - pj[1])
            if va[0] * vb[0] + va[1] * vb[1] >= 0:
                continue

            t1.start_junction_id, t1.end_junction_id = a, b
            t1.centerline = [pa, pb]
            del alive[t2.id]
            del jmap[jid]
            merged_any = merged_total = True

        if not merged_any:
            return list(alive.values()), jmap, merged_total


def _dedup_parallel(
    traces: List[WallTrace],
    thick,  # Callable[[WallTrace], float], memoized per iteration
    config: WallConfig,
) -> List[WallTrace]:
    """Drop near-parallel duplicates whose bodies interpenetrate beyond joint scale.

    A pair qualifies when: directions within the collinear tolerance,
    perpendicular separation < (t1+t2)/2 (bodies overlap), longitudinal span
    overlap > max(t1, t2) (more than an L/T corner region or a graze), and
    the smaller trace is shadowed over ≥ `dedup_min_shadow_frac` of its
    length. The dominant trace (thicker, then longer) survives.
    """
    from math import cos, hypot as _hyp, radians, sin

    tol = config.collinear_merge_angle_deg
    n_buckets = max(1, int(round(180.0 / tol)))

    # Precompute per-trace geometry once.
    recs = []
    for t in traces:
        (x0, y0), (x1, y1) = t.centerline[0], t.centerline[-1]
        ang = segment_angle_mod180(((x0, y0), (x1, y1)))
        recs.append((t, ang, x0, y0, x1, y1, _hyp(x1 - x0, y1 - y0)))

    buckets: Dict[int, List] = {}
    for r in recs:
        buckets.setdefault(int(r[1] // tol) % n_buckets, []).append(r)

    losers: set = set()
    for b in buckets:
        # Same bucket + the next one (wrapping) covers all pairs within tol.
        group = buckets[b] + buckets.get((b + 1) % n_buckets, [] if n_buckets > 1 else [])
        if len(group) < 2:
            continue
        # Project against the bucket's reference direction; sort by
        # perpendicular offset so only nearby lines are compared.
        ref = radians((b + 0.5) * tol)
        ux, uy = cos(ref), sin(ref)
        proj = []
        for t, ang, x0, y0, x1, y1, length in group:
            o = ((x0 + x1) / 2.0) * (-uy) + ((y0 + y1) / 2.0) * ux
            lo, hi = sorted((x0 * ux + y0 * uy, x1 * ux + y1 * uy))
            proj.append((o, lo, hi, t, ang, length))
        proj.sort(key=lambda p: p[0])

        for i in range(len(proj)):
            o1, lo1, hi1, t1, a1, L1 = proj[i]
            if t1.id in losers:
                continue
            for j in range(i + 1, len(proj)):
                o2, lo2, hi2, t2, a2, L2 = proj[j]
                if o2 - o1 > 60.0:   # generous max plausible (t1+t2)/2 in px
                    break
                if t2.id in losers or t1.id == t2.id:
                    continue
                d = abs(a1 - a2) % 180.0
                if min(d, 180.0 - d) >= tol:
                    continue
                th1, th2 = thick(t1), thick(t2)
                if o2 - o1 >= (th1 + th2) / 2.0:
                    continue                       # bodies don't interpenetrate
                overlap = min(hi1, hi2) - max(lo1, lo2)
                if overlap <= max(th1, th2):
                    continue                       # joint-scale contact only
                if overlap < config.dedup_min_shadow_frac * min(L1, L2):
                    continue                       # partial overlap — keep both
                loser = t1 if (th1, L1) < (th2, L2) else t2
                losers.add(loser.id)
                if loser is t1:
                    break

    if losers:
        logger.debug("graph_regularize: {} parallel duplicate(s) dropped", len(losers))
        return [t for t in traces if t.id not in losers]
    return traces


def _consolidate_junctions(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    radius: float,
) -> int:
    """Merge junction pairs within `radius` px — the same physical corner
    split in two by a weld near-miss (observed: clusters 4.4 px apart with a
    3 px weld radius, leaving Revit unable to join the walls). Position of
    the merged junction is the midpoint; the next solve iteration re-squares
    axis members through it exactly. Degenerate traces created by a merge
    (start == end) collapse to zero length and die in the min-length filter.
    Strictly decreases junction count. Returns the number of merges.
    """
    cell = max(radius, 1.0)
    bins: Dict[Tuple[int, int], List[int]] = {}
    for jid, j in jmap.items():
        key = (int(j.position[0] // cell), int(j.position[1] // cell))
        bins.setdefault(key, []).append(jid)

    dsu = _DSU()  # path-compressed remapping of merged ids

    merged = 0
    for (cx, cy), ids in list(bins.items()):
        neighborhood: List[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                neighborhood.extend(bins.get((cx + dx, cy + dy), []))
        for raw_a in ids:
            a = dsu.find(raw_a)
            if a not in jmap:
                continue
            for raw_b in neighborhood:
                b = dsu.find(raw_b)
                if b == a or b not in jmap:
                    continue
                pa, pb = jmap[a].position, jmap[b].position
                if hypot(pa[0] - pb[0], pa[1] - pb[1]) <= radius:
                    jmap[a].position = ((pa[0] + pb[0]) / 2.0,
                                        (pa[1] + pb[1]) / 2.0)
                    dsu.parent[b] = a  # merge b into a (a stays the root)
                    del jmap[b]
                    merged += 1

    if merged:
        for t in traces:
            t.start_junction_id = dsu.find(t.start_junction_id)
            t.end_junction_id = dsu.find(t.end_junction_id)
    return merged


def _dissolve_short_connectors(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    max_len: float,
) -> int:
    """Collapse a short trace that CARRIES OTHER TRACES AT BOTH ENDS into one junction.

    The min-length filter below deletes short traces. That is right for a
    stub and wrong for a corner. Skeletonizing an L where two thick walls
    meet leaves a short chamfer trace between the two arms; the chain
    collapse refuses to merge it (the arms genuinely turn, which is the
    whole point of a corner); the filter then deletes it and both arms are
    left ending in mid-air, near each other, sharing nothing — which is
    what Revit shows as a trimmed corner and cannot join.

    Measured on job 4ab002dd: of the 5720 traces the filter removed, 4478
    (78.3%) had degree >= 2 at BOTH ends — each one a hole punched in the
    graph — and 4398 of those were thicker than `min_thickness_px`, i.e.
    solidly inside a wall body rather than a pen stroke. Nor could the
    corner closure below repair them: it scans free ends, and the junctions
    a deleted connector leaves behind still carry their arms, so they are
    degree >= 2 and it never looks at them.

    Dissolving keeps the corner instead: both arms end on one shared
    junction, and the next component solve lands that junction on
    (x_vertical, y_horizontal) exactly. Strictly decreases the junction
    count, and every dissolved trace becomes zero-length so the filter that
    follows removes it — so the loop still shrinks and still terminates.

    A run of short traces is NOT swallowed whole: merging moves a junction
    to the midpoint, so without a bound each merge drags the cluster toward
    the next vertex and it walks the entire chain. A merge is refused once
    the cluster it would create spans more than `max_len`, the same length
    that defines "short". That bound is per pass — the loop calls this stage
    again with a fresh cluster map — which is enough in practice: dropping
    it costs job 4ab002dd 327 junctions and 5.7 kpx of wall length.
    """
    if not traces:
        return 0

    degree: Dict[int, int] = {}
    for t in traces:
        degree[t.start_junction_id] = degree.get(t.start_junction_id, 0) + 1
        degree[t.end_junction_id] = degree.get(t.end_junction_id, 0) + 1

    dsu = _DSU()
    # Every original junction position merged into each cluster, so the
    # cluster's own span can veto the next merge.
    extent: Dict[int, List[Point]] = {}

    def span_of(pts: List[Point]) -> float:
        return max(
            (hypot(a[0] - b[0], a[1] - b[1]) for i, a in enumerate(pts)
             for b in pts[i + 1:]),
            default=0.0,
        )

    dissolved = 0
    for t in traces:
        if degree.get(t.start_junction_id, 0) < 2:
            continue  # a free end — the min-length filter's own business
        if degree.get(t.end_junction_id, 0) < 2:
            continue
        a, b = dsu.find(t.start_junction_id), dsu.find(t.end_junction_id)
        if a == b or a not in jmap or b not in jmap:
            continue
        pa, pb = jmap[a].position, jmap[b].position
        # One rule for "this is a corner, not a wall and not a whole run":
        # every point the merged cluster would hold — the two current
        # positions, plus every original position already merged into
        # either side — has to fit inside `max_len`. For two untouched
        # junctions that reduces exactly to "the connector is shorter than
        # max_len", which is what separates a chamfer from a wall. Once a
        # cluster has drifted toward what it already ate, the same test is
        # what stops it walking the rest of the chain.
        pts = extent.setdefault(a, [pa]) + extent.setdefault(b, [pb])
        if span_of(pts + [pa, pb]) > max_len:
            continue
        jmap[a].position = ((pa[0] + pb[0]) / 2.0, (pa[1] + pb[1]) / 2.0)
        extent[a] = pts
        extent.pop(b, None)
        dsu.parent[b] = a
        del jmap[b]
        dissolved += 1

    if dissolved:
        for t in traces:
            t.start_junction_id = dsu.find(t.start_junction_id)
            t.end_junction_id = dsu.find(t.end_junction_id)
            j0, j1 = jmap.get(t.start_junction_id), jmap.get(t.end_junction_id)
            if j0 is not None and j1 is not None:
                # Resync: the filter that follows measures the CENTERLINE,
                # and a dissolved trace only reads as zero-length here.
                t.centerline = [j0.position, j1.position]
        logger.debug(
            "graph_regularize: {} short connector(s) dissolved", dissolved
        )
    return dissolved


def _close_corners(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    thick,  # Callable[[WallTrace], float], memoized per iteration
    config: WallConfig,
) -> bool:
    """Merge free wall ends into nearby walls' end junctions (corner closure).

    A corner whose endpoints are offset by more than the weld radius never got
    a shared junction, so Revit cannot join the walls and the overshooting end
    penetrates the neighbor's body ("Highlighted walls overlap"). For each
    free (degree-1) endpoint within body+weld reach of a non-collinear trace's
    END REGION, merge it into that trace's end junction, positioned at the two
    lines' intersection — the true corner. Mid-span hits (T-splitting) are out
    of scope. Each closure removes one junction → strictly decreasing →
    terminates. Returns whether anything was closed.
    """
    # First: same-corner junction clusters split by a weld near-miss — merge
    # them outright (degree-independent; handles deg-2-to-deg-2 cases the
    # free-end scan below cannot see).
    closed = _consolidate_junctions(
        traces, jmap, 2.0 * config.junction_weld_radius
    )

    incident: Dict[int, List[WallTrace]] = {}
    for t in traces:
        incident.setdefault(t.start_junction_id, []).append(t)
        incident.setdefault(t.end_junction_id, []).append(t)
    # Live degrees: a closure earlier in this pass can retarget a trace onto
    # a junction that the stale incidence still shows as free — deleting it
    # then would orphan that trace's reference.
    live_deg: Dict[int, int] = {jid: len(ts) for jid, ts in incident.items()}

    # Spatial index over junctions: a free end can only close onto a wall
    # whose END junction is nearby (≤ ~1.7·thickness + weld), so candidate
    # walls come from junctions in the surrounding cells instead of an
    # O(free_ends × all_traces) scan. 64 px cells with a 3×3 sweep cover
    # wall thicknesses up to ~33 px (≈ double the thickest observed wall).
    _CELL = 64.0
    jbins: Dict[Tuple[int, int], List[int]] = {}
    for jid2, j2 in jmap.items():
        key = (int(j2.position[0] // _CELL), int(j2.position[1] // _CELL))
        jbins.setdefault(key, []).append(jid2)
    for jid, ts in list(incident.items()):
        if len(ts) != 1 or live_deg.get(jid, 0) != 1 or jid not in jmap:
            continue  # only (still-)free endpoints
        A = ts[0]
        if A.start_junction_id == A.end_junction_id:
            continue
        P = jmap[jid].position
        ccx, ccy = int(P[0] // _CELL), int(P[1] // _CELL)
        seen_ids: set = set()
        candidates: List[WallTrace] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for jid2 in jbins.get((ccx + dx, ccy + dy), ()):
                    for cand in incident.get(jid2, ()):
                        if cand.id not in seen_ids:
                            seen_ids.add(cand.id)
                            candidates.append(cand)

        best = None
        for B in candidates:
            if B is A:
                continue
            jb0, jb1 = jmap.get(B.start_junction_id), jmap.get(B.end_junction_id)
            if jb0 is None or jb1 is None:
                continue
            p2, q2 = jb0.position, jb1.position
            Lb = hypot(q2[0] - p2[0], q2[1] - p2[1])
            if Lb < 1e-6:
                continue
            # No angle gate: corners AND collinear butt-gaps both close here —
            # collapse can only merge pairs that already share a junction, so
            # junction-less collinear gaps are this pass's job too. After the
            # merge, the next collapse iteration may absorb the pair entirely.
            ux, uy = (q2[0] - p2[0]) / Lb, (q2[1] - p2[1]) / Lb
            s    = (P[0] - p2[0]) * ux + (P[1] - p2[1]) * uy
            perp = abs((P[0] - p2[0]) * (-uy) + (P[1] - p2[1]) * ux)
            reach = thick(B) / 2.0 + config.junction_weld_radius
            if perp >= reach:
                continue
            end_reach = thick(B) + config.junction_weld_radius
            if -config.junction_weld_radius <= s <= end_reach:
                target = B.start_junction_id
            elif Lb - end_reach <= s <= Lb + config.junction_weld_radius:
                target = B.end_junction_id
            else:
                continue  # mid-span T — out of scope
            if target == jid:
                continue
            if best is None or perp < best[0]:
                best = (perp, B, target)

        if best is None:
            continue
        _, B, target_jid = best
        tj = jmap.get(target_jid)
        if tj is None:
            continue
        a_other_jid = (A.end_junction_id if A.start_junction_id == jid
                       else A.start_junction_id)
        if target_jid == a_other_jid:
            continue  # would collapse A into a self-loop
        inter = line_intersection(
            jmap[a_other_jid].position, P,
            jmap[B.start_junction_id].position, jmap[B.end_junction_id].position,
        )
        if inter is not None:
            tj.position = inter
        if A.start_junction_id == jid:
            A.start_junction_id = target_jid
        else:
            A.end_junction_id = target_jid
        del jmap[jid]
        live_deg[jid] = 0
        live_deg[target_jid] = live_deg.get(target_jid, 0) + 1
        closed += 1

    if closed:
        # Junction positions moved / merged — resync every centerline so the
        # next iteration's classify/collapse see current geometry.
        for t in traces:
            j0, j1 = jmap.get(t.start_junction_id), jmap.get(t.end_junction_id)
            if j0 is not None and j1 is not None:
                t.centerline = [j0.position, j1.position]
        logger.debug("graph_regularize: {} corner(s) closed", closed)
    return bool(closed)


def graph_regularize(
    traces: List[WallTrace],
    junctions: List[JunctionPoint],
    config: WallConfig,
    thickness_of,  # Callable[[WallTrace], float] — EDT sampler from the driver
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Regularize the welded wall graph; returns the surviving traces/junctions."""
    jmap: Dict[int, JunctionPoint] = {j.id: j for j in junctions}

    # Alternate (classify → solve) and chain collapse to fixpoint. The solve
    # creates collinearity for the collapse (stubs solved onto one axis
    # component); a collapse can in turn drag a near-axis trace into the
    # classification band, needing one more solve. Terminates because every
    # collapse strictly reduces the trace count. At fixpoint every trace is
    # either exactly on-axis or farther than `ortho_tolerance_deg` off it.
    while True:
        # classify on current directions
        vertical: List[WallTrace] = []
        horizontal: List[WallTrace] = []
        for t in traces:
            a = segment_angle_mod180((t.centerline[0], t.centerline[-1]))
            if abs(a - 90.0) <= config.ortho_tolerance_deg:
                vertical.append(t)
            elif min(a, 180.0 - a) <= config.ortho_tolerance_deg:
                horizontal.append(t)

        # component solve: one exact coordinate per constraint component
        dsu_x, dsu_y = _DSU(), _DSU()
        for t in vertical:
            dsu_x.union(t.start_junction_id, t.end_junction_id)
        for t in horizontal:
            dsu_y.union(t.start_junction_id, t.end_junction_id)

        def component_values(dsu: _DSU, members: List[WallTrace], coord: int) -> Dict[int, float]:
            sums: Dict[int, float] = {}
            counts: Dict[int, int] = {}
            for t in members:
                mid = (t.centerline[0][coord] + t.centerline[-1][coord]) / 2.0
                root = dsu.find(t.start_junction_id)
                sums[root] = sums.get(root, 0.0) + mid
                counts[root] = counts.get(root, 0) + 1
            return {root: sums[root] / counts[root] for root in sums}

        x_of = component_values(dsu_x, vertical, 0)
        y_of = component_values(dsu_y, horizontal, 1)
        for j in jmap.values():
            x, y = j.position
            if j.id in dsu_x.parent:
                x = x_of[dsu_x.find(j.id)]
            if j.id in dsu_y.parent:
                y = y_of[dsu_y.find(j.id)]
            j.position = (x, y)
        # TODO(grid-snap): snap component coordinates to detected grid axes here.

        # sync centerlines so the collapse's direction test sees solved geometry
        for t in traces:
            t.centerline = [jmap[t.start_junction_id].position,
                            jmap[t.end_junction_id].position]

        traces, jmap, merged = _collapse_chains(
            traces, jmap, config.collinear_merge_angle_deg
        )

        # Trace-removing reductions INSIDE the loop: removing a trace changes
        # junction degrees and can turn a T into a collinear continuation
        # pair, which the next collapse must absorb — any of these after the
        # stage would re-create the very kinks it exists to remove. Collapse
        # runs first each iteration so short stubs in chains are rescued into
        # longer walls before filtering. All strictly reducing → terminates.
        before = len(traces)

        # 0) dissolve short connectors BEFORE the min-length filter can
        #    delete them: a short trace carrying arms at both ends is a
        #    corner, and deleting a corner is what leaves two walls ending
        #    near each other with nothing shared to join.
        _dissolve_short_connectors(
            traces, jmap, config.min_segment_length_px
        )

        # 1) min length
        traces = [
            t for t in traces
            if hypot(t.centerline[-1][0] - t.centerline[0][0],
                     t.centerline[-1][1] - t.centerline[0][1])
            >= config.min_segment_length_px
        ]

        # 2) phantom thickness — pen strokes/leaders/slivers are not walls
        #    (thickness memoized per iteration; centerlines just synced)
        _th_cache: Dict[int, float] = {}

        def thick(t: WallTrace) -> float:
            if t.id not in _th_cache:
                _th_cache[t.id] = thickness_of(t)
            return _th_cache[t.id]

        traces = [t for t in traces if thick(t) >= config.min_thickness_px]

        # 3) parallel duplicates — two traces describing one wall
        traces = _dedup_parallel(traces, thick, config)

        dropped = len(traces) != before
        if dropped:
            referenced = {t.start_junction_id for t in traces} | {
                t.end_junction_id for t in traces
            }
            jmap = {jid: j for jid, j in jmap.items() if jid in referenced}

        # 4) corner closure — free ends offset beyond the weld radius never
        #    got a shared corner junction; merge them onto the neighboring
        #    wall's end at the true line intersection so Revit can join.
        closed = _close_corners(traces, jmap, thick, config)

        if not (merged or dropped or closed):
            break

    # Refresh geometry, truthful flags, junction metadata
    members: Dict[int, List[int]] = {}
    for t in traces:
        pa: Point = jmap[t.start_junction_id].position
        pb: Point = jmap[t.end_junction_id].position
        t.centerline = [pa, pb]
        t.length_px = hypot(pb[0] - pa[0], pb[1] - pa[1])
        t.orientation_deg = segment_angle_mod180((pa, pb))
        t.is_orthogonal = is_orthogonal((pa, pb), config.ortho_classify_tol_deg)
        members.setdefault(t.start_junction_id, []).append(t.id)
        members.setdefault(t.end_junction_id, []).append(t.id)

    surviving: List[JunctionPoint] = []
    for jid, j in jmap.items():
        tids = members.get(jid, [])
        j.member_trace_ids = sorted(set(tids))
        j.degree = len(tids)
        j.kind = _classify_kind(j.degree)
        surviving.append(j)

    return traces, surviving
