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

  After each collapse, three trace-removing reductions run: min-length,
  phantom thickness (traces thinner than `min_thickness_px` are pen
  strokes/leaders, not walls), and parallel-duplicate dedup (two traces
  whose bodies interpenetrate beyond joint scale describe ONE wall — the
  thicker/longer survives; L/T corner contact and grazes are excluded by
  the joint-scale span test). Thickness comes from an EDT sampler the
  driver passes in (one distance transform per job).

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
from backend.services.walls.geometry import is_orthogonal, segment_angle_mod180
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

        if not (merged or dropped):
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
