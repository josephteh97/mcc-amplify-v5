"""Trace the skeleton into polylines, split into straight wall segments, and
build the junction graph.

Vendored from wall-detector's wall_runtime/vectorize/polylines.py. Flow:
  1. `trace_polylines` walks the skeleton graph, cutting at every
     junction/endpoint pixel so no polyline runs through a T/cross.
  2. `to_segments` simplifies each polyline (Douglas-Peucker) and splits it
     into straight 2-point segments at every corner vertex.
  3. `merge_collinear` re-joins segments that meet at a degree-2 node and are
     nearly straight (undoing over-splitting of straight walls).
  4. `build_traces_and_junctions` emits `WallTrace`s (one per segment) and
     `JunctionPoint`s (one per shared vertex), so walls meeting at a junction
     share that exact endpoint.

Junction kind by incident-segment count: 1 -> endpoint, 2 -> L (corner),
3 -> T, 4+ -> cross.
"""
from __future__ import annotations

import math
from typing import Dict, List, Tuple

import cv2
import numpy as np

from backend.services.walls.geometry import segment_angle_mod180
from backend.services.walls.junctions import neighbor_degree, neighbors
from backend.services.walls.types import JunctionPoint, Point, Segment, WallTrace


def trace_polylines(skel: np.ndarray) -> List[List[Point]]:
    """Walk the skeleton into polylines, split at junctions/endpoints. Points are (x, y).

    Connected degree>=3 pixels are collapsed into a single node at the cluster
    centroid, so a fat intersection becomes one shared junction point (no spray
    of tiny intra-cluster edges).
    """
    s = (skel > 0).astype(np.uint8)
    deg = neighbor_degree(s)

    junc = ((deg >= 3) & (s > 0)).astype(np.uint8)
    # WithStats returns every cluster centroid in one image pass; a per-cluster
    # np.where scan is quadratic on full-plan masks (hours at 140 MP).
    n_clusters, labels, _, cents = cv2.connectedComponentsWithStats(junc, connectivity=8)
    centroids: Dict[int, Point] = {
        cid: (float(cents[cid][0]), float(cents[cid][1])) for cid in range(1, n_clusters)
    }

    def cluster_of(y: int, x: int) -> int:
        return int(labels[y, x]) if junc[y, x] else 0

    def rep(y: int, x: int) -> Point:
        c = cluster_of(y, x)
        return centroids[c] if c else (float(x), float(y))

    is_node = (s > 0) & (deg != 2)
    visited_edges = set()
    used = np.zeros_like(s, dtype=bool)
    polylines: List[List[Point]] = []

    for y, x in zip(*np.where(is_node)):
        y, x = int(y), int(x)
        cy = cluster_of(y, x)
        for n1 in neighbors(s, y, x):
            if cy and cluster_of(*n1) == cy:  # skip intra-cluster edges
                continue
            if ((y, x), n1) in visited_edges:
                continue
            pixels = [(y, x), n1]
            prev, cur = (y, x), n1
            visited_edges.add(((y, x), n1))
            while not is_node[cur]:
                nb = [n for n in neighbors(s, *cur) if n != prev]
                if not nb:
                    break
                prev, cur = cur, nb[0]
                pixels.append(cur)
            visited_edges.add((cur, prev))  # mark the far node's outgoing edge
            for py, px in pixels:
                used[py, px] = True
            polylines.append([rep(py, px) for (py, px) in pixels])

    # Closed loops with no node pixel (all degree 2): trace each component once.
    loop_seed = (s > 0) & (deg == 2) & (~used)
    seen = set()
    for y, x in zip(*np.where(loop_seed)):
        y, x = int(y), int(x)
        if (y, x) in seen:
            continue
        pixels = [(y, x)]
        seen.add((y, x))
        prev, cur = None, (y, x)
        while True:
            nb = [n for n in neighbors(s, *cur) if n != prev and n not in seen]
            if not nb:
                break
            seen.add(nb[0])
            pixels.append(nb[0])
            prev, cur = cur, nb[0]
        polylines.append([(float(px), float(py)) for (py, px) in pixels])

    return polylines


def _simplify(pl: List[Point], eps: float) -> List[Point]:
    if len(pl) <= 2:
        return pl
    arr = np.asarray(pl, dtype=np.float32).reshape(-1, 1, 2)
    out = cv2.approxPolyDP(arr, eps, closed=False).reshape(-1, 2)
    return [(float(x), float(y)) for x, y in out]


def to_segments(polylines: List[List[Point]], eps: float) -> List[Segment]:
    """Simplify polylines and split into straight 2-point segments at each vertex."""
    segments: List[Segment] = []
    for pl in polylines:
        simp = _simplify(pl, eps)
        for a, b in zip(simp[:-1], simp[1:]):
            if a != b:
                segments.append((a, b))
    return segments


def _collinear(a: Segment, b: Segment, angle_deg: float) -> bool:
    """True if directions of a and b are parallel within angle_deg (mod 180)."""
    diff = abs(segment_angle_mod180(a) - segment_angle_mod180(b)) % 180.0
    diff = min(diff, 180.0 - diff)
    return diff <= angle_deg


def _key(p: Point) -> Tuple[int, int]:
    return (int(round(p[0])), int(round(p[1])))


def merge_collinear(segments: List[Segment], angle_deg: float) -> List[Segment]:
    """Merge segments meeting at a degree-2 node when they are nearly collinear."""
    segs = list(segments)
    changed = True
    while changed:
        changed = False
        incidence: Dict[Tuple[int, int], List[int]] = {}
        for i, (a, b) in enumerate(segs):
            incidence.setdefault(_key(a), []).append(i)
            incidence.setdefault(_key(b), []).append(i)
        for node, idxs in incidence.items():
            idxs = [i for i in idxs if i < len(segs) and segs[i] is not None]
            if len(idxs) != 2:
                continue
            i, j = idxs
            si, sj = segs[i], segs[j]
            if not _collinear(si, sj, angle_deg):
                continue
            # Build merged segment using the two endpoints that are NOT the shared node.
            pts = [p for p in si if _key(p) != node] + [p for p in sj if _key(p) != node]
            if len(pts) != 2:
                continue
            segs[i] = (pts[0], pts[1])
            segs[j] = None
            changed = True
        segs = [s for s in segs if s is not None]
    return segs


def _seg_length(seg: Segment) -> float:
    (x0, y0), (x1, y1) = seg
    return math.hypot(x1 - x0, y1 - y0)


def _classify(degree: int) -> str:
    if degree <= 1:
        return "endpoint"
    if degree == 2:
        return "L"
    if degree == 3:
        return "T"
    return "cross"


def _weld_endpoints(endpoints: List[Point], radius: float) -> Tuple[List[int], List[Point]]:
    """Greedily cluster endpoints within `radius` px. Returns (node_id per endpoint, centroids)."""
    node_of: List[int] = [-1] * len(endpoints)
    centroids: List[Point] = []
    members: List[List[int]] = []
    for i, p in enumerate(endpoints):
        assigned = -1
        for nid, c in enumerate(centroids):
            if math.hypot(p[0] - c[0], p[1] - c[1]) <= radius:
                assigned = nid
                break
        if assigned < 0:
            assigned = len(centroids)
            centroids.append(p)
            members.append([])
        node_of[i] = assigned
        members[assigned].append(i)
        pts = [endpoints[k] for k in members[assigned]]
        centroids[assigned] = (sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts))
    return node_of, centroids


def build_traces_and_junctions(
    segments: List[Segment], ortho_flags: List[bool] | None = None, *, weld_radius: float = 0.0
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Emit WallTraces (one per segment) and JunctionPoints (one per shared vertex).

    Segment endpoints within `weld_radius` px are welded into one junction so
    walls meeting at a corner/T/cross share that exact point (and skeleton
    corner-chamfer wobble is absorbed).
    """
    # Endpoint list: 2 per segment, in order (seg0.a, seg0.b, seg1.a, ...).
    endpoints: List[Point] = []
    for a, b in segments:
        endpoints.append(a)
        endpoints.append(b)
    node_of, centroids = _weld_endpoints(endpoints, weld_radius)

    node_segments: Dict[int, List[int]] = {}
    traces: List[WallTrace] = []
    for tid, seg in enumerate(segments):
        na, nb = node_of[2 * tid], node_of[2 * tid + 1]
        pa, pb = centroids[na], centroids[nb]
        node_segments.setdefault(na, []).append(tid)
        node_segments.setdefault(nb, []).append(tid)
        traces.append(
            WallTrace(
                id=tid,
                centerline=[pa, pb],
                thickness_px=0.0,  # filled by the thickness stage
                length_px=_seg_length((pa, pb)),
                orientation_deg=segment_angle_mod180((pa, pb)),
                is_orthogonal=bool(ortho_flags[tid]) if ortho_flags is not None else False,
                start_junction_id=na,
                end_junction_id=nb,
            )
        )

    junctions: List[JunctionPoint] = []
    for nid, tids in sorted(node_segments.items()):
        degree = len(tids)
        junctions.append(
            JunctionPoint(
                id=nid,
                position=centroids[nid],
                kind=_classify(degree),
                degree=degree,
                member_trace_ids=sorted(set(tids)),
            )
        )

    return traces, junctions
