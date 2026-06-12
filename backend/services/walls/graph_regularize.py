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

  Steps 1–3 alternate to fixpoint: a collapse can drag a near-axis trace
  into the classification band, needing one more solve; every collapse
  strictly reduces the trace count, so the loop terminates. At fixpoint
  every trace is either exactly on-axis or farther than
  `ortho_tolerance_deg` off it — which is why the recorded flag (step 4)
  is always truthful.

  4. Refresh — trace centerlines/length/orientation from final junction
     positions; `is_orthogonal` recorded from the final geometry at
     `ortho_classify_tol_deg`; junction degree/kind/member lists rebuilt.
"""
from __future__ import annotations

from math import hypot
from typing import Dict, List, Tuple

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


def graph_regularize(
    traces: List[WallTrace],
    junctions: List[JunctionPoint],
    config: WallConfig,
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

        # Min-length filter INSIDE the loop: removing a short stub can turn a
        # T into a collinear continuation pair, which the next collapse must
        # absorb — a filter after the stage would re-create the very kinks
        # this stage exists to remove. Collapse runs first each iteration so
        # short stubs in chains are rescued into longer walls before
        # filtering. Strictly reducing, so the loop still terminates.
        kept = [
            t for t in traces
            if hypot(t.centerline[-1][0] - t.centerline[0][0],
                     t.centerline[-1][1] - t.centerline[0][1])
            >= config.min_segment_length_px
        ]
        dropped = len(kept) != len(traces)
        if dropped:
            traces = kept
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
