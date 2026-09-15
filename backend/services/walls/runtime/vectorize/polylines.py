"""Trace the skeleton into maximal wall runs, cut them into solver-sized pieces, and build
the junction graph.

Flow:
  1. `trace_polylines` walks the skeleton graph into MAXIMAL runs. Passing through a node does
     not end a run: at a T the through wall stays whole and only the branch terminates. A run
     ends where the skeleton ends, or where it does not continue.
  2. `to_run_segments` simplifies each run (Douglas-Peucker) and cuts it into straight 2-point
     segments — which is the only shape the component solve can constrain onto an axis —
     while recording WHICH RUN each piece came from. A run is broken for good only at a
     genuine corner. `graph_regularize` puts the pieces back by that recorded identity, never
     by re-guessing from geometry.
  3. `build_traces_and_junctions` emits `WallTrace`s (one per segment, carrying its run id)
     and `JunctionPoint`s (one per shared vertex), so walls meeting at a junction share that
     exact endpoint.

`merge_collinear` is retired: it re-joined segments on direction alone, which is case C1 —
two walls that happen to line up at a point are two walls. It stays in this module for the
one test that still exercises it, and the pipeline no longer calls it.

Junction kind by ARM count: 1 -> endpoint, 2 -> L (corner), 3 -> T, 4+ -> cross. A run passing
through a junction contributes two arms; one terminating there contributes one.
"""

from __future__ import annotations

import math
from math import cos, radians
from typing import Dict, List, Tuple

import cv2
import numpy as np

from backend.services.walls.runtime.model_def.wall_trace import JunctionPoint, WallTrace
from backend.services.walls.runtime.vectorize.geometry import Point, Segment, segment_angle_mod180
from backend.services.walls.runtime.vectorize.junctions import neighbor_degree, neighbors


# The window along an edge that its direction is measured over, in skeleton steps. Both ends
# of the window matter and both were wrong at 8 px from the node pixel:
#
#   * a collapsed junction cluster is as wide as the walls that make it, and on a 30 px wall
#     the chamfer runs well past 8 px, so a chord starting AT the node measures the chamfer;
#   * 8 px is too short a lever for a direction — one jagged skeleton pixel swings it.
#
# Measured on the T3 sheet over 2590 three-arm nodes, by the angle of the straightest arm
# pair (180 = a wall passing straight through). p50, and the share that pair through at the
# 6 degree tolerance the pipeline uses:
#
#   chord  0-8  (was)   p50 159.4   11.8%
#   chord  0-24         p50 170.5   35.7%
#   chord  0-32         p50 171.9   40.8%
#   skip 4, to 24       p50 174.3   51.2%   <- this
#   skip 8, to 32       p50 173.5   48.8%
#   skip 16, to 48      p50 170.8   43.6%
#
# Nothing about the rule changed; the measurement it is applied to did. Longer than ~24 steps
# starts averaging in the wall's own curvature and gets worse again.
_ARM_PROBE_PX = 24
_ARM_SKIP_PX = 4


def _arm_direction(pixels: List[Tuple[int, int]], end: int) -> Tuple[float, float]:
    """Unit direction leaving `pixels` at `end` (0 = first, 1 = last), in (x, y).

    Measured over the window [`_ARM_SKIP_PX`, `_ARM_PROBE_PX`] steps from the node, so the
    junction's own chamfer is outside the chord. A short edge keeps at least a 2-step lever.
    """
    n = len(pixels)
    hi = min(n - 1, _ARM_PROBE_PX)
    lo = min(_ARM_SKIP_PX, max(0, hi - 2))
    a, b = (pixels[lo], pixels[hi]) if end == 0 else (pixels[-1 - lo], pixels[-1 - hi])
    vx, vy = float(b[1] - a[1]), float(b[0] - a[0])
    L = (vx * vx + vy * vy) ** 0.5
    return (0.0, 0.0) if L < 1e-9 else (vx / L, vy / L)


def _pair_arms_through(
    arms: List[Tuple[int, int, Tuple[float, float]]], max_turn_deg: float,
) -> List[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """Pair the arms at one node that CONTINUE each other, straightest first.

    Two arms continue each other when they leave the node in nearly opposite directions —
    a run passing through. Everything else terminates at the node: a branch meeting a wall,
    or two walls meeting at a corner. Straightest-first with each arm used once makes the
    pairing independent of the order the arms happened to be traced in.
    """
    cos_max = cos(radians(180.0 - max_turn_deg))
    cands = []
    for i in range(len(arms)):
        for j in range(i + 1, len(arms)):
            (_e1, _n1, d1), (_e2, _n2, d2) = arms[i], arms[j]
            dot = d1[0] * d2[0] + d1[1] * d2[1]
            if dot <= cos_max:  # <= because cos is decreasing: -1 is dead straight
                cands.append((dot, i, j))
    cands.sort()
    used: set = set()
    out = []
    for _dot, i, j in cands:
        if i in used or j in used:
            continue
        used.add(i)
        used.add(j)
        out.append(((arms[i][0], arms[i][1]), (arms[j][0], arms[j][1])))
    return out


def trace_polylines(skel: np.ndarray, through_max_turn_deg: float = 6.0) -> List[List[Point]]:
    """Walk the skeleton into MAXIMAL runs. Points are (x, y).

    A run ends only where the skeleton itself ends, or where it genuinely terminates into
    something else. Passing *through* a node does not end it: at a T the through wall stays
    one run and only the branch terminates, and at a crossing two runs pass through each
    other. This is the no-cut rule at its source — a wall that arrives as one piece never has
    to be guessed back together from geometry afterwards, and the ordering, thickness
    continuity and arc sign that a cut discards are never lost in the first place.

    Connected degree>=3 pixels are collapsed into a single node at the cluster centroid, so a
    fat intersection becomes one shared junction point (no spray of tiny intra-cluster edges).

    `through_max_turn_deg` is how far from straight two arms may be and still be one run
    through the node. It is deliberately the same tolerance the rest of the pipeline uses for
    "these two continue each other"; a wider one would start joining a wall to the partition
    that happens to run into it.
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

    def node_key(y: int, x: int):
        c = cluster_of(y, x)
        return ("c", c) if c else ("p", y, x)

    is_node = (s > 0) & (deg != 2)
    visited_edges = set()
    used = np.zeros_like(s, dtype=bool)

    # Pass 1 — the edges between nodes, exactly as before, but remembering which node each
    # end touches so they can be chained back through.
    edges: List[List[Tuple[int, int]]] = []
    edge_nodes: List[Tuple[object, object]] = []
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
            edges.append(pixels)
            edge_nodes.append((node_key(*pixels[0]), node_key(*pixels[-1])))

    # Pass 2 — chain edges through the nodes where a run continues.
    at_node: Dict[object, List[Tuple[int, int, Tuple[float, float]]]] = {}
    for ei, pixels in enumerate(edges):
        for end in (0, 1):
            at_node.setdefault(edge_nodes[ei][end], []).append(
                (ei, end, _arm_direction(pixels, end))
            )

    link: Dict[Tuple[int, int], Tuple[int, int]] = {}
    for key, arms in at_node.items():
        if len(arms) < 2:
            continue
        for a, b in _pair_arms_through(arms, through_max_turn_deg):
            if a[0] == b[0]:
                continue  # an edge's own two ends: chaining it to itself gains nothing
            link[a] = b
            link[b] = a

    polylines: List[List[Point]] = []
    consumed: set = set()

    def walk(start_edge: int, start_end: int) -> List[Tuple[int, int]]:
        """Follow links from one port, collecting pixels in run order."""
        out: List[Tuple[int, int]] = []
        ei, end = start_edge, start_end
        while True:
            consumed.add(ei)
            px = edges[ei] if end == 0 else edges[ei][::-1]
            out += px if not out else px[1:]
            nxt = link.get((ei, 1 - end))
            if nxt is None or nxt[0] in consumed:
                return out
            ei, end = nxt[0], nxt[1]

    # Start from every port that is NOT linked, so each open run is walked once end to end.
    for ei in range(len(edges)):
        for end in (0, 1):
            if ei in consumed or (ei, end) in link:
                continue
            polylines.append([rep(py, px) for (py, px) in walk(ei, end)])
    # Whatever is left is a closed chain of linked edges; start it anywhere.
    for ei in range(len(edges)):
        if ei not in consumed:
            polylines.append([rep(py, px) for (py, px) in walk(ei, 0)])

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
    return to_run_segments(polylines, eps)[0]


def to_run_segments(
    polylines: List[List[Point]], eps: float, corner_turn_deg: float = 180.0,
    *, curve_band_deg: Tuple[float, float] | None = None,
) -> Tuple[List[Segment], List[int], List[bool]]:
    """Simplify runs into 2-point segments, and say which RUN each segment came from.

    The solver wants straight 2-point segments — that is how it can constrain a wall onto an
    axis at all — but a wall must come back out of it as one trace. So identity is recorded
    here, once, by the only stage that ever knew it, and the segments of a run are rejoined
    later by that recorded identity rather than re-guessed from geometry.

    A run is broken at a vertex whose turn exceeds `corner_turn_deg`, and only there: that is
    a genuine corner, where the taxonomy says two walls meet and both terminate. Shallower
    vertices — a shallow bend, the sampling of a curve — stay inside the run.
    """
    segments: List[Segment] = []
    run_ids: List[int] = []
    curved: List[bool] = []
    run = 0
    for pl in polylines:
        simp = _simplify(pl, eps)
        # A run that comes back to where it started — an outer wall ring is one, now that the
        # tracer passes through nodes — arrives with its first and last point identical.
        # approxPolyDP does not preserve that, and dropping the closing segment leaves the
        # ring with two free ends and a hole where no wall is missing.
        if len(pl) > 2 and pl[0] == pl[-1] and len(simp) > 2 and simp[0] != simp[-1]:
            simp = list(simp) + [simp[0]]
        # Detected, but NOT re-simplified more finely. Tried at eps/3, on the theory that a
        # curve needs more vertices than the straight-wall tolerance leaves it: it sampled the
        # skeleton's jaggedness instead of the curve, and the 90-degree fixture came back with
        # turns of +15, -22, +14, -16 where eps had given a clean +10, +12, +12, +10. The
        # simplifier's tolerance is what separates the curve from the noise; below it there is
        # only noise. What the flag is for is keeping the SOLVE off a curved run.
        is_curved = curve_band_deg is not None and _looks_curved(simp, *curve_band_deg)
        run += 1
        for i, (a, b) in enumerate(zip(simp[:-1], simp[1:])):
            if a == b:
                continue
            # A curve has no corners: a sharp vertex inside one is the skeleton being
            # jagged, and breaking the run there hands the arc fitter three fragments and
            # no arc.
            if i > 0 and not is_curved and _turn_deg(simp[i - 1], a, b) > corner_turn_deg:
                run += 1
            segments.append((a, b))
            run_ids.append(run)
            curved.append(is_curved)
    return segments, run_ids, curved


# A skeletonized arc is jagged, and Douglas-Peucker turns some of that jaggedness into a
# vertex that turns more sharply than the arc does. Demanding that EVERY turn sit in the band
# disqualified real curves on one bad vertex — the synthetic 90-degree arc fixture among them.
_CURVE_MIN_IN_BAND = 0.7


def _looks_curved(simp: List[Point], lo_deg: float, hi_deg: float) -> bool:
    """Do these vertices turn steadily in one direction, the way a curve does?"""
    if len(simp) < 4:
        return False
    turns = [_signed_turn_deg(simp[i - 1], simp[i], simp[i + 1])
             for i in range(1, len(simp) - 1)]
    in_band = [d for d in turns if lo_deg <= abs(d) <= hi_deg]
    if len(in_band) < max(2, int(_CURVE_MIN_IN_BAND * len(turns))):
        return False
    # One direction throughout: an S-curve is two curves, and noise alternates.
    positive = sum(1 for d in in_band if d > 0)
    return positive == len(in_band) or positive == 0


def _signed_turn_deg(a: Point, b: Point, c: Point) -> float:
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = c[0] - b[0], c[1] - b[1]
    return math.degrees(math.atan2(ux * vy - uy * vx, ux * vx + uy * vy))


def _turn_deg(a: Point, b: Point, c: Point) -> float:
    """Turn at `b` between incoming a->b and outgoing b->c, in degrees (0 = straight on)."""
    d = abs(segment_angle_mod180((a, b)) - segment_angle_mod180((b, c))) % 180.0
    return min(d, 180.0 - d)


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


def classify_junction_kind(degree: int) -> str:
    """Junction kind by incident-trace count: 1 endpoint, 2 L, 3 T, 4+ cross."""
    if degree <= 1:
        return "endpoint"
    if degree == 2:
        return "L"
    if degree == 3:
        return "T"
    return "cross"


def _weld_endpoints(endpoints: List[Point], radius: float) -> Tuple[List[int], List[Point]]:
    """Greedily cluster endpoints within `radius` px. Returns (node_id per endpoint, centroids).

    Spatially hashed, not a linear scan over every cluster so far: the T3 sheet reaches ~27k
    endpoints and ~14k clusters, and scanning all of them made welding the single slowest
    stage (measured 177s at 54k endpoints, versus 0.13s here). Buckets are `radius`-sized, so
    any centroid within `radius` of a point lies in the 3x3 cells around it.

    Behaviour is unchanged: a point joins the LOWEST-numbered cluster within `radius` (the same
    cluster the old first-match-wins scan found, since it walked clusters in creation order),
    and a cluster's centroid stays the mean of its members -- kept as a running sum so adding a
    member is O(1) rather than a re-sum of the whole cluster.
    """
    node_of: List[int] = [-1] * len(endpoints)
    centroids: List[Point] = []
    sums: List[Tuple[float, float, int]] = []          # x-sum, y-sum, count per cluster
    cell = max(radius, 1e-9)
    bins: Dict[Tuple[int, int], List[int]] = {}
    cell_of: List[Tuple[int, int]] = []                # which bucket each centroid sits in

    def key(pt: Point) -> Tuple[int, int]:
        return (int(pt[0] // cell), int(pt[1] // cell))

    for i, p in enumerate(endpoints):
        cx, cy = key(p)
        assigned = -1
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for nid in bins.get((cx + dx, cy + dy), ()):
                    c = centroids[nid]
                    if math.hypot(p[0] - c[0], p[1] - c[1]) <= radius:
                        if assigned < 0 or nid < assigned:
                            assigned = nid          # lowest id wins, as the old scan did
        if assigned < 0:
            assigned = len(centroids)
            centroids.append(p)
            sums.append((p[0], p[1], 1))
            k = key(p)
            cell_of.append(k)
            bins.setdefault(k, []).append(assigned)
            node_of[i] = assigned
            continue

        sx, sy, n = sums[assigned]
        sx, sy, n = sx + p[0], sy + p[1], n + 1
        sums[assigned] = (sx, sy, n)
        moved = (sx / n, sy / n)
        centroids[assigned] = moved
        k = key(moved)
        if k != cell_of[assigned]:                  # the mean drifted into another bucket
            bins[cell_of[assigned]].remove(assigned)
            bins.setdefault(k, []).append(assigned)
            cell_of[assigned] = k
        node_of[i] = assigned
    return node_of, centroids


def build_traces_and_junctions(
    segments: List[Segment], ortho_flags: List[bool] | None = None, *,
    weld_radius: float = 0.0, run_ids: List[int] | None = None,
    curved_runs: List[bool] | None = None,
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Emit WallTraces (one per segment) and JunctionPoints (one per shared vertex).

    Segment endpoints within `weld_radius` px are welded into one junction so walls meeting at
    a corner/T/cross share that exact point (and skeleton corner-chamfer wobble is absorbed).

    `run_ids` carries each segment's traced run through to the trace, so the pieces can be
    rejoined later by recorded identity rather than by guessing from geometry.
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
                traced_orientation_deg=segment_angle_mod180((pa, pb)),
                is_orthogonal=bool(ortho_flags[tid]) if ortho_flags is not None else False,
                start_junction_id=na,
                end_junction_id=nb,
                run_id=run_ids[tid] if run_ids is not None else None,
                curved_run=bool(curved_runs[tid]) if curved_runs is not None else False,
            )
        )

    junctions: List[JunctionPoint] = []
    for nid, tids in sorted(node_segments.items()):
        degree = len(tids)
        junctions.append(
            JunctionPoint(
                id=nid,
                position=centroids[nid],
                kind=classify_junction_kind(degree),
                degree=degree,
                member_trace_ids=sorted(set(tids)),
            )
        )

    return traces, junctions
