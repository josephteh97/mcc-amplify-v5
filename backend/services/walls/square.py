"""Axis-aware junction squaring — restores exact 0/90 after welding.

v5 ADDITION — not present in upstream wall-detector's wall_runtime. Future
re-imports of the vendored package must keep this module and its call site
in vectorize.py.

Why it exists: `regularize_segments` straightens near-axis walls to exact
0/90, but `build_traces_and_junctions` then welds endpoints to cluster
centroids — the centroid of a vertical member's endpoint and a horizontal
member's endpoint lies between them, re-tilting both walls by up to the weld
radius. Revit flags the result as "Wall is slightly off axis".

The fix keeps welded corners SHARED (a requirement for Revit wall joins)
while making every orthogonal-flagged trace exactly axis-true again. A
flagged vertical trace forces its two junctions to one x; chains of such
constraints (a junction can host several flagged members) are resolved with
union-find: junctions connected through flagged vertical traces form one
x-component and all take the component's mean member-midline x. Horizontal
traces do the same for y. An L-corner junction sits in one x-component and
one y-component, landing on (x_vertical, y_horizontal): both walls exactly
axis-true, one shared point — exact by construction, no iteration.

Diagonal (unflagged) traces are never straightened; their endpoints move
only as far as a shared junction moves (≤ the original weld drift).
"""
from __future__ import annotations

from math import hypot
from typing import Dict, List

from backend.services.walls.geometry import segment_angle_mod180
from backend.services.walls.types import JunctionPoint, WallTrace


def _is_vertical(trace: WallTrace) -> bool:
    """Nearest-axis split — flagged traces were within 1° pre-weld, so the
    45° boundary is unambiguous even after weld tilt."""
    a = segment_angle_mod180((trace.centerline[0], trace.centerline[-1]))
    return abs(a - 90.0) < 45.0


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


def square_junctions(traces: List[WallTrace], junctions: List[JunctionPoint]) -> None:
    """Square flagged traces back onto their axes, in place."""
    jmap: Dict[int, JunctionPoint] = {j.id: j for j in junctions}
    flagged = [
        t for t in traces
        if t.is_orthogonal
        and t.start_junction_id in jmap and t.end_junction_id in jmap
    ]
    if not flagged:
        return

    # Constraint components: every flagged vertical trace ties its two
    # junctions into one x-component; horizontal traces tie y-components.
    dsu_x, dsu_y = _DSU(), _DSU()
    vertical: List[WallTrace] = []
    horizontal: List[WallTrace] = []
    for t in flagged:
        if _is_vertical(t):
            vertical.append(t)
            dsu_x.union(t.start_junction_id, t.end_junction_id)
        else:
            horizontal.append(t)
            dsu_y.union(t.start_junction_id, t.end_junction_id)

    # One coordinate per component: mean of its member traces' midlines.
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

    for j in junctions:
        x, y = j.position
        if j.id in dsu_x.parent:
            x = x_of[dsu_x.find(j.id)]
        if j.id in dsu_y.parent:
            y = y_of[dsu_y.find(j.id)]
        j.position = (x, y)

    # Refresh trace geometry from final junction positions.
    for t in traces:
        j0 = jmap.get(t.start_junction_id)
        j1 = jmap.get(t.end_junction_id)
        if j0 is None or j1 is None:
            continue
        pa, pb = j0.position, j1.position
        t.centerline = [pa, pb]
        t.length_px = hypot(pb[0] - pa[0], pb[1] - pa[1])
        t.orientation_deg = segment_angle_mod180((pa, pb))
