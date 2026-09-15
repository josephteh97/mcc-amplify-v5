"""Topology-first graph regularization — the single geometric-consistency
stage of the wall vectorizer.

Ported from the downstream consumer's hardened copy of this runtime, which
proved the design against live Revit builds of the T3 sheet; this module is
now the upstream source of truth and replaces the retired pre-weld pipeline
passes (`merge_collinear`, `regularize_segments` and pre-weld orthogonality
flagging — those functions stay in their modules but the pipeline no longer
calls them).

Why this stage exists: junction welding (`build_traces_and_junctions`) is
what decides which endpoints are *the same point* — it fixes the topology.
In the old order every consistency pass ran BEFORE welding, so welding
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
     by construction, no iteration. When a detected grid axis lies within
     `ortho_snap_max_dist` of a component's mean coordinate, the component
     snaps onto that axis (whole components, not individual segments — the
     structural grid is the coordinate system in construction).
  3. Run rejoining — a junction with exactly two incident traces that came
     from the SAME traced run is dissolved and the two merged. The tracer is
     the only stage that ever knew a wall was one wall; direction is not
     evidence of it (case C1), which is why this asks for identity and
     nothing else. A hairpin (both traces leaving the junction in the same
     direction) is never merged, and neither is a thickness step (T3).

  After each collapse, three trace-removing reductions run: min-length,
  phantom thickness (traces thinner than `min_thickness_px` are pen
  strokes/leaders, not walls), and parallel-duplicate dedup (two traces
  whose bodies interpenetrate beyond joint scale describe ONE wall — the
  thicker/longer survives; L/T corner contact and grazes are excluded by
  the joint-scale span test). Thickness comes from an EDT sampler the
  driver passes in (one distance transform per plan).

  Then corner closure repairs weld near-misses (endpoints offset just past
  the weld radius never got a shared junction, so the consumer cannot join
  the walls and the overshoot penetrates the neighbor's body): same-corner
  junction clusters within 2× the weld radius are consolidated outright,
  and remaining free ends within body+weld reach of another wall's end
  region merge onto its end junction at the true line intersection.
  Invariant on exit: no wall endpoint terminates inside another wall's
  body without sharing a junction with it.

  Then two passes that add connections rather than remove geometry:
  bridging (E2) joins two facing free ends when there is evidence a wall
  belongs between them, and mid-span attachment (E3) gives a free end that
  dies inside another wall's body a junction both walls belong to, without
  cutting the host.

  All of it alternates to fixpoint: a collapse can drag a near-axis trace
  into the classification band, and a removal can turn a T into a
  collinear pair for the next collapse. The decreasing measure is
  (traces + junctions + unattached free ends): a collapse and a bridge each
  strictly reduce the trace count, a closure reduces the junction count, and
  an attachment reduces the number of free ends that are not yet attached
  (a junction it has attached is never offered again). Anchor freezing adds
  no step of its own — it only suppresses motion, so it cannot keep the loop
  alive. Any future reduction step must shrink one of the three.

  At fixpoint every trace is either exactly on-axis or farther than
  `ortho_tolerance_deg` off it — which is why the recorded flag (step 4) is
  always truthful.

  4. Refresh — trace centerlines/length/orientation from final junction
     positions; `is_orthogonal` recorded from the final geometry at
     `ortho_classify_tol_deg`; junction degree/kind/member lists rebuilt.
"""

from __future__ import annotations

from math import acos, atan2, cos, degrees, hypot, radians
from typing import Callable, Dict, List, Optional, Tuple

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.model_def.wall_trace import JunctionPoint, OpeningSpan, WallTrace
from backend.services.walls.runtime.vectorize.arcs import extract_arcs, find_arc_chains
from backend.services.walls.runtime.vectorize.compat import thickness_compatible
from backend.services.walls.runtime.vectorize.openings import GapEvidenceFn
from backend.services.walls.runtime.vectorize.geometry import (
    Point,
    is_orthogonal,
    line_intersection,
    nearest_on_polyline,
    other_end,
    segment_angle_mod180,
)
from backend.services.walls.runtime.vectorize.polylines import classify_junction_kind
from backend.services.walls.runtime.vectorize.taxonomy import (
    arm_count,
    facing_ends,
    case_histogram,
    classify_all,
    flag_histogram,
)

GridAxes = Dict[str, List[float]]
ThicknessFn = Callable[[WallTrace], float]

# Runaway guard for the fixpoint below, not a tunable -- nobody re-runs a plan at 61 to get
# better walls, so it does not belong in RuntimeConfig beside infer_threshold.
_MAX_SWEEPS = 60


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


def _snap_to_grid(value: float, lines: List[float], max_dist: float) -> float:
    """Nearest grid axis within `max_dist`, else the value unchanged."""
    if not lines:
        return value
    best = min(lines, key=lambda c: abs(c - value))
    return best if abs(best - value) <= max_dist else value


Point = Tuple[float, float]


def _chord_bow(pts: List[Point]) -> float:
    """How far the interior of a centreline bows off the chord between its two ends."""
    (x0, y0), (x1, y1) = pts[0], pts[-1]
    L = hypot(x1 - x0, y1 - y0)
    if L < 1e-9 or len(pts) < 3:
        return 0.0
    ux, uy = (x1 - x0) / L, (y1 - y0) / L
    return max(abs(-(p[0] - x0) * uy + (p[1] - y0) * ux) for p in pts[1:-1])


def _poly_len(pts: List[Point]) -> float:
    return sum(hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def _run_from(t: WallTrace, start_jid: int) -> Tuple[List[Point], List[OpeningSpan]]:
    """This run's vertices starting at `start_jid`, with its opening spans re-parameterised.

    Reversing a run inverts every parametric span with it; forgetting that would leave the
    downstream cut list pointing at the wrong end of the wall.
    """
    pts = list(t.centerline)
    ops = list(t.openings)
    if t.start_junction_id != start_jid:
        pts = pts[::-1]
        ops = [OpeningSpan(1.0 - o.t1, 1.0 - o.t0, o.source, o.confidence) for o in ops]
    return pts, ops


def _concat_runs(
    pts_a: List[Point], ops_a: List[OpeningSpan],
    pts_b: List[Point], ops_b: List[OpeningSpan],
    gap_source: Optional[str] = None, gap_confidence: float = 1.0,
) -> Tuple[List[Point], List[OpeningSpan]]:
    """Join two oriented runs end-to-start, keeping every interior vertex (hazard H3).

    Never `[first, last]`. Under the no-cut rule a run is a polyline, and rebuilding it from
    its endpoints would silently straighten the wall the merge was supposed to preserve.

    `gap_source` records an OpeningSpan over the joining segment — for a bridge over a door
    or a door frame, where there is no wall. It stays None when the mask was continuous
    across the gap: that is a wall the tracer dropped, not an opening, and listing it for the
    downstream cut would punch a hole in a solid wall.
    """
    la, lb = _poly_len(pts_a), _poly_len(pts_b)
    gap = hypot(pts_b[0][0] - pts_a[-1][0], pts_b[0][1] - pts_a[-1][1])
    total = la + gap + lb
    if total <= 0.0:
        return list(pts_a) + list(pts_b), list(ops_a) + list(ops_b)

    out: List[OpeningSpan] = [
        OpeningSpan(o.t0 * la / total, o.t1 * la / total, o.source, o.confidence)
        for o in ops_a
    ]
    if gap_source is not None and gap > 0.0:
        out.append(OpeningSpan(la / total, (la + gap) / total, gap_source, gap_confidence))
    base = (la + gap) / total
    out += [
        OpeningSpan(base + o.t0 * lb / total, base + o.t1 * lb / total, o.source, o.confidence)
        for o in ops_b
    ]
    # Coincident endpoints would leave a zero-length segment in the middle of the run.
    pts = list(pts_a)
    if gap <= 1e-9:
        pts += list(pts_b[1:])
    else:
        pts += list(pts_b)
    return pts, out


def _reseat_ends(t: WallTrace, pa: Point, pb: Point) -> None:
    """Move a run's END vertices onto its junctions, keeping its interior geometry.

    The solve and the corner closure constrain JUNCTIONS. A run's interior vertices are
    traced geometry that no junction speaks for, so rebuilding the whole centerline from the
    two endpoints — correct while every trace was a 2-point segment, and what all three
    resync sites used to do — straightens every bridged run back into a chord (hazard H3).
    """
    t.centerline = [pa, pb] if len(t.centerline) <= 2 else [pa, *t.centerline[1:-1], pb]


def _end_direction(t: WallTrace, jid: int) -> Optional[Point]:
    """Unit vector leaving the run at `jid`, from the last segment rather than the chord."""
    pts, _ = _run_from(t, other_end(t, jid))
    if len(pts) < 2:
        return None
    (ax, ay), (bx, by) = pts[-2], pts[-1]
    n = hypot(bx - ax, by - ay)
    return None if n < 1e-9 else ((bx - ax) / n, (by - ay) / n)


def _collinear_deg(ua: Point, ub: Point) -> float:
    """How far two facing end directions are from lying on one line, in degrees.

    Both are OUTWARD unit vectors, so two ends of one broken wall point away from each other
    and `ua . ub` is -1. Zero means perfectly collinear; 180 means they point the same way.
    """
    d = -(ua[0] * ub[0] + ua[1] * ub[1])
    return degrees(acos(max(-1.0, min(1.0, d))))


def _bridge_free_ends(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    thick: ThicknessFn,
    config: RuntimeConfig,
    gap_evidence: Optional[GapEvidenceFn],
    interior: Dict[int, set],
) -> Tuple[List[WallTrace], Dict[int, JunctionPoint], Dict[str, int]]:
    """Close a gap between two facing free ends when there is evidence a wall belongs there (E2).

    This is the one pass that makes a wall longer, so it is the one that can invent a wall
    that is not there. Four conditions gate every tier:

      1. both ends are FREE — a door is proof that a wall belongs where two wall ends already
         face each other, never a reason to conjure geometry out of nothing;
      2. the two runs are collinear within `collinear_merge_angle_deg`, each end points at the
         other, and each end lies inside the other's BODY (`bridge_max_lateral_frac` of its
         thickness) — two runs facing across a corridor are two walls;
      3. their thicknesses are compatible (T3);
      4. the gap is short enough to be an opening at all.

    Then at least one evidence tier must hold:

      1. the mask is continuous across the gap — a wall the tracer broke. Nothing is invented,
         so this tier is exempt from the length ceiling and records no opening span;
      2. a door overlaps the gap AND the gap is EXPLAINED — mask plus door coverage, to within
         `bridge_max_uncovered_frac` / `_px`. Presence is not enough: one 90 px door in a
         900 px gap explains a tenth of it and bridges nothing;
      3. door-frame jambs — a short perpendicular run of compatible thickness near each end;
      4. the geometry itself, held to a tighter collinearity and a shorter gap than the tiers
         above — because it is the one tier with no witness outside the pair. It exists because
         on a sheet with no door model the commonest break has no witness at all: measured on
         L101, 271 candidates produced ONE bridge, since tier 1 needs a continuous mask and the
         real gaps are 17% covered.

    Returns (traces, jmap, counts). `counts` carries per-tier bridge totals, so a bridge is
    never silent; a bridge nobody can see is worse than a gap.
    """
    counts = {"tier1_mask": 0, "tier2_door": 0, "tier3_jamb": 0, "tier4_structural": 0,
              "candidates": 0}
    if not traces:
        return traces, jmap, counts

    alive = {t.id: t for t in traces}
    incident: Dict[int, List[int]] = {}
    for tid, t in alive.items():
        incident.setdefault(t.start_junction_id, []).append(tid)
        incident.setdefault(t.end_junction_id, []).append(tid)

    free: Dict[int, int] = {  # free junction id -> its one trace
        jid: tids[0] for jid, tids in incident.items()
        if len(tids) == 1 and tids[0] in alive and not interior.get(jid)
    }
    if len(free) < 2:
        return traces, jmap, counts

    th = {tid: thick(t) for tid, t in alive.items()}
    ep_cell = 64.0
    ep_bins: Dict[Tuple[int, int], List[int]] = {}
    for tid, t in alive.items():
        for q in (t.centerline[0], t.centerline[-1]):
            ep_bins.setdefault((int(q[0] // ep_cell), int(q[1] // ep_cell)), []).append(tid)
    reach = {jid: config.bridge_search_thickness_mult * max(th.get(tid, 0.0), 1.0)
             for jid, tid in free.items()}
    cell = max(64.0, max(reach.values()) if reach else 64.0)

    bins: Dict[Tuple[int, int], List[int]] = {}
    for jid in free:
        px, py = jmap[jid].position
        bins.setdefault((int(px // cell), int(py // cell)), []).append(jid)


    # Collect every admissible pair first, then take them shortest-gap first: a free end can
    # have two plausible partners and the nearer one is the wall.
    cand: List[Tuple[float, int, int, str, float, float]] = []
    seen: set = set()
    for (cx, cy), jids in bins.items():
        near: List[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                near += bins.get((cx + dx, cy + dy), [])
        for ja in jids:
            ta = alive[free[ja]]
            ua = _end_direction(ta, ja)
            if ua is None:
                continue
            pa = jmap[ja].position
            for jb in near:
                if jb == ja or (min(ja, jb), max(ja, jb)) in seen:
                    continue
                tb = alive[free[jb]]
                if tb.id == ta.id:
                    continue  # a run whose own two ends face each other is not two walls
                seen.add((min(ja, jb), max(ja, jb)))
                pb = jmap[jb].position
                gap = hypot(pb[0] - pa[0], pb[1] - pa[1])
                if gap <= 1e-9 or gap > min(reach[ja], reach[jb]):
                    continue
                ub = _end_direction(tb, jb)
                if ub is None:
                    continue
                # Facing, collinear, inside each other's body, thickness-compatible — case
                # E2's geometry, shared with the taxonomy so the pairs this pass refuses for
                # want of evidence are counted by exactly the same test that admitted them.
                tha, thb = th[ta.id], th[tb.id]
                if facing_ends(pa, ua, tha, pb, ub, thb, config) is None:
                    continue
                thin = min(tha, thb) if min(tha, thb) > 0 else max(tha, thb, 1.0)
                counts["candidates"] += 1

                ev = gap_evidence(pa, pb) if gap_evidence is not None else None
                source: Optional[str] = None
                conf = 1.0
                if ev is not None and ev.mask_continuous:
                    source, conf = "mask", 1.0  # tier 1 — no opening is recorded
                else:
                    if gap > config.bridge_max_gap_thickness_mult * thin:
                        continue
                    explained = ev is not None and (
                        ev.uncovered_frac <= config.bridge_max_uncovered_frac
                        and ev.uncovered_px <= config.bridge_max_uncovered_px
                    )
                    if ev is not None and ev.door_label is not None and explained:
                        source, conf = "door", ev.door_confidence
                    elif _has_jambs(ta, ja, tb, jb, alive, jmap, th, thin, config,
                                    ep_bins, ep_cell):
                        source, conf = "jamb", 1.0
                    elif (gap <= config.tier4_max_gap_thickness_mult * thin
                          and _collinear_deg(ua, ub) <= config.tier4_max_collinear_deg):
                        # Tier 4 — the geometry is the evidence. Tiers 1-3 each need a witness
                        # from outside the pair, and on a sheet with no door model a wall broken
                        # across a doorway has none: the mask is ~17% covered so tier 1 cannot
                        # fire, there is no door box, and not every opening has jambs the tracer
                        # kept. What is left is still only one shape -- two free ends, each
                        # pointing at the other, each inside the other's body, thicknesses
                        # compatible, and collinear to within a fraction of a degree. Two walls
                        # across a corridor do not do that; one wall with a hole does.
                        source, conf = "structural", 1.0
                if source is None:
                    continue
                cand.append((gap, ja, jb, source, conf, thin))

    used_j: set = set()
    for gap, ja, jb, source, conf, _thin in sorted(cand, key=lambda c: c[0]):
        if ja in used_j or jb in used_j:
            continue
        ta, tb = alive.get(free[ja]), alive.get(free[jb])
        if ta is None or tb is None or ta.id == tb.id:
            continue
        far_a, far_b = other_end(ta, ja), other_end(tb, jb)
        if far_a == far_b:
            continue  # would close a two-run loop onto itself

        pts_a, ops_a = _run_from(ta, far_a)
        pts_b, ops_b = _run_from(tb, jb)
        pts, ops = _concat_runs(pts_a, ops_a, pts_b, ops_b,
                                gap_source=None if source == "mask" else source,
                                gap_confidence=conf)
        ta.centerline = pts
        ta.openings = ops
        ta.traced_orientation_deg = segment_angle_mod180((pts[0], pts[-1]))
        ta.start_junction_id, ta.end_junction_id = far_a, far_b
        del alive[tb.id]
        jmap.pop(ja, None)
        jmap.pop(jb, None)
        used_j.add(ja)
        used_j.add(jb)
        counts[{"mask": "tier1_mask", "door": "tier2_door", "jamb": "tier3_jamb",
                "structural": "tier4_structural"}[source]] += 1

    return list(alive.values()), jmap, counts


def _has_jambs(
    ta: WallTrace, ja: int, tb: WallTrace, jb: int,
    alive: Dict[int, WallTrace], jmap: Dict[int, JunctionPoint],
    th: Dict[int, float], thin: float, config: RuntimeConfig,
    ep_bins: Dict[Tuple[int, int], List[int]], ep_cell: float,
) -> bool:
    """Tier 3: a door-frame stub beside BOTH free ends.

    A frame reads as a short run perpendicular to the wall, sitting close to where the wall
    stops. It has to be near enough not to be a passing partition, short enough not to be a
    wall in its own right, and of compatible thickness — and it must be found at both ends,
    because one stub beside one end is a piece of furniture.

    This is the only tier that works with no door model at all, and it is deliberately tight.
    """
    radius = config.jamb_search_thickness_mult * thin
    max_len = config.jamb_max_length_mult * thin
    tol = config.jamb_perp_tol_deg
    ua = _end_direction(ta, ja)
    if ua is None:
        return False
    wall_deg = degrees(atan2(ua[1], ua[0]))

    def stub_at(jid: int) -> bool:
        p = jmap[jid].position
        span = int(radius // ep_cell) + 1
        cx, cy = int(p[0] // ep_cell), int(p[1] // ep_cell)
        near: List[int] = []
        for dx in range(-span, span + 1):
            for dy in range(-span, span + 1):
                near += ep_bins.get((cx + dx, cy + dy), [])
        for tid in set(near):
            t = alive.get(tid)
            if t is None or tid in (ta.id, tb.id):
                continue
            if _poly_len(t.centerline) > max_len:
                continue
            if not thickness_compatible(th.get(tid, 0.0), thin, config):
                continue
            for q in (t.centerline[0], t.centerline[-1]):
                if hypot(q[0] - p[0], q[1] - p[1]) > radius:
                    continue
                d = abs(segment_angle_mod180((t.centerline[0], t.centerline[-1]))
                        - wall_deg) % 180.0
                d = min(d, 180.0 - d)
                if abs(d - 90.0) <= tol:
                    return True
        return False

    return stub_at(ja) and stub_at(jb)



def _param_on_run(t: WallTrace, jid: int, p: Point) -> float:
    """Where along `t` this junction sits: 0.0 at its start, 1.0 at its end, between inside.

    A branch attached mid-span is recorded here rather than cut into the host, so this is the
    number that tells a consumer WHERE the two walls meet without either wall being split.
    """
    if t.start_junction_id == jid:
        return 0.0
    if t.end_junction_id == jid:
        return 1.0
    total = _poly_len(t.centerline)
    if total <= 0.0:
        return 0.0
    walked = 0.0
    best = (float("inf"), 0.0)
    for a, b in zip(t.centerline, t.centerline[1:]):
        vx, vy = b[0] - a[0], b[1] - a[1]
        seg = hypot(vx, vy)
        if seg > 0.0:
            u = max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / (seg * seg)))
            f = (a[0] + vx * u, a[1] + vy * u)
            d = hypot(p[0] - f[0], p[1] - f[1])
            if d < best[0]:
                best = (d, walked + u * seg)
        walked += seg
    return best[1] / total


def _attach_mid_span(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    thick: ThicknessFn,
    config: RuntimeConfig,
    interior: Dict[int, set],
) -> int:
    """Give a free end that dies inside another wall's body a shared junction (case E3).

    `_close_corners` handles a free end that reaches another wall's END region. This handles
    the other half of D16: a branch meeting a host **mid-span**, which is the ordinary shape
    of a partition running into a corridor wall, and which E2 makes common — bridging turns a
    branch that ended in a gap into a branch that ends inside a wall.

    Nothing is cut. The host keeps its identity and its whole run; it gains one interior
    vertex at the joint, and the joint becomes a junction both walls belong to. That is what
    "never cut a traced wall, only merge it into a junction" means for a T.

    The joint goes on the **orthogonal intersection of the two centerlines** (D16), not on
    the branch's own endpoint: the endpoint is wherever the skeleton happened to stop, and
    the intersection is where the walls actually meet. Where the two lines are too near
    parallel to intersect meaningfully, the perpendicular foot is used instead.

    Returns the number of attachments made.
    """
    if not traces:
        return 0
    incident: Dict[int, List[WallTrace]] = {}
    for t in traces:
        incident.setdefault(t.start_junction_id, []).append(t)
        incident.setdefault(t.end_junction_id, []).append(t)

    by_id = {t.id: t for t in traces}
    th = {t.id: thick(t) for t in traces}

    # Bin each host along its SEGMENTS, not just at its vertices: a branch meeting the
    # middle of a 400 px wall is hundreds of px from either endpoint, and a vertex-only
    # index simply cannot see the host it dies inside.
    cell = 64.0
    bins: Dict[Tuple[int, int], List[int]] = {}
    for t in traces:
        for a, b in zip(t.centerline, t.centerline[1:]):
            seg = hypot(b[0] - a[0], b[1] - a[1])
            steps = max(1, int(seg / (cell / 2.0)))
            for k in range(steps + 1):
                f = k / steps
                q = (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
                bins.setdefault((int(q[0] // cell), int(q[1] // cell)), []).append(t.id)

    attached = 0
    for jid, ts in incident.items():
        if len(ts) != 1 or jid not in jmap or interior.get(jid):
            continue
        branch = ts[0]
        if branch.kind == "arc":
            continue  # an arc's ends are its fitted geometry; do not drag them
        P = jmap[jid].position
        ua = _end_direction(branch, jid)
        if ua is None:
            continue

        cx, cy = int(P[0] // cell), int(P[1] // cell)
        near: set = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                near.update(bins.get((cx + dx, cy + dy), ()))

        best = None
        for hid in near:
            if hid == branch.id:
                continue
            host = by_id[hid]
            if jid in (host.start_junction_id, host.end_junction_id):
                continue
            tb = th[hid]
            if tb <= 0.0:
                continue
            d, seg, u, foot, along, total = nearest_on_polyline(host.centerline, P)
            # Body plus weld reach, the same tolerance `_close_corners` uses for "these are
            # the same point". The component solve moves a branch's end junction onto its own
            # axis while the host sits on another, so an end that genuinely belongs to this
            # wall can finish a couple of px outside its body.
            if d >= tb / 2.0 + config.junction_weld_radius:
                continue
            # A hit at the very END of the host is a corner and _close_corners owns it. Measure
            # that against the host's own TERMINI, not against the nearest interior vertex: a
            # branch landing exactly on one of those vertices — which is what a T looks like
            # once the tracer stops cutting the through wall — is the most interior hit there
            # is, and judging it by the segment it fell on rejected every one of them.
            if min(along, total - along) <= config.junction_weld_radius:
                continue
            if best is None or d < best[0]:
                best = (d, host, seg, u, foot, tb)
        if best is None:
            continue

        _d, host, seg, _u, foot, tb = best
        a, b = host.centerline[seg], host.centerline[seg + 1]
        L = hypot(b[0] - a[0], b[1] - a[1]) or 1.0
        ub = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
        cross = ua[0] * ub[1] - ua[1] * ub[0]
        joint = foot
        if abs(cross) > 1e-3:
            # Intersection of the branch's own line with the host's segment line.
            t_host = ((P[0] - a[0]) * ua[1] - (P[1] - a[1]) * ua[0]) / cross
            cand = (a[0] + ub[0] * t_host, a[1] + ub[1] * t_host)
            if 0.0 <= t_host <= L and hypot(cand[0] - P[0], cand[1] - P[1]) <= tb:
                joint = cand

        jmap[jid].position = joint
        # Insert the joint into the host's run, unless a vertex is already there. The host is
        # NOT split: it keeps one id, one run, and every vertex it had.
        if all(hypot(q[0] - joint[0], q[1] - joint[1]) > 1.0
               for q in (host.centerline[seg], host.centerline[seg + 1])):
            host.centerline = (list(host.centerline[:seg + 1]) + [joint]
                               + list(host.centerline[seg + 1:]))
        interior.setdefault(jid, set()).add(host.id)
        attached += 1

    return attached



def _flatten_axis_interiors(
    vertical: List[WallTrace],
    horizontal: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    dsu_x: "_DSU",
    dsu_y: "_DSU",
    interior: Dict[int, set],
    thick: ThicknessFn,
    config: RuntimeConfig,
) -> int:
    """Put EVERY vertex of a solved axis wall on its axis, not just the two ends.

    The component solve asserts one exact coordinate for both ends of an axis-aligned run,
    and `_reseat_ends` moves only those two ends -- deliberately, because a run's interior
    vertices are traced geometry no junction speaks for. But when the solve MOVES the ends
    (a grid snap, or a component mean several px away) the interior is left behind, and the
    wall reaches the artifact bowed: straight in the mask, bent in the output. `_reseat_ends`
    is what bends it, so this runs immediately after it, inside the fixpoint, where the rest
    of the sweep can still see the corrected geometry.

    The discriminator is the wall's own body. An interior vertex within half the wall's
    thickness of the solved axis is inside the wall either way, so moving it onto the axis
    invents nothing -- it removes medial-axis wobble and the solve's own displacement. A
    vertex further out is a wall that genuinely leaves its axis (a jog, a bridged run that
    steps), and it stays: `ortho_tolerance_deg` is 12 degrees, so a long run can bow a long
    way and still be classified axis-aligned, and straightening that would delete real wall.
    The floor is `straighten_final_eps`, so this is never weaker than the straighten that
    already ships after the fixpoint.

    Unlike that one this keeps every vertex, so a mid-span host (E3) can be flattened too --
    its joint vertex moves onto the axis instead of vanishing, and the junction moves with
    it. Only the coordinate ACROSS the host's axis moves, and only when the solve does not
    speak for it: the branch at a mid-span joint is perpendicular to its host, so the solve
    constrains the joint along the host and this constrains it across, never both.

    Openings are parametric in arc length and are not re-parameterised; flattening shortens
    a run by the wobble it removes, under 1% at these amplitudes, and the post-fixpoint
    straighten has always moved them by the same amount for the same reason.
    """
    hosts_of: Dict[int, List[int]] = {}
    for jid, hids in interior.items():
        for hid in hids:
            hosts_of.setdefault(hid, []).append(jid)

    flattened = 0
    for members, coord, dsu_own in ((vertical, 0, dsu_x), (horizontal, 1, dsu_y)):
        for t in members:
            if len(t.centerline) < 3 or t.kind == "arc":
                continue
            axis = t.centerline[0][coord]
            # Both ends are in one component and were just reseated, so the chord IS the
            # axis. Refuse the trace if it is not -- a run whose ends disagree was not
            # solved (an anchor conflict), and there is no axis to flatten onto.
            if abs(t.centerline[-1][coord] - axis) > 1e-6:
                continue
            off = max(abs(p[coord] - axis) for p in t.centerline[1:-1])
            if off <= 1e-9:
                continue
            if off > max(thick(t) / 2.0, config.straighten_final_eps):
                continue
            was, before_th = t.centerline, thick(t)
            t.centerline = [
                (axis, p[1]) if coord == 0 else (p[0], axis) for p in t.centerline
            ]
            # The axis is a component MEAN, not necessarily this wall's own centre. Where the
            # solve has pulled it off centre the half-thickness test above still passes, and
            # flattening then walks the centreline off the middle of the wall and onto its
            # face. That shows up immediately, because thickness is sampled ALONG the
            # centreline: put the run back when the wall it measures got thinner. Not a
            # theoretical case -- it fires 11 times on T3 and 14 on L101.
            now_th = thick(t)
            if now_th < config.min_thickness_px or not thickness_compatible(
                    before_th, now_th, config):
                t.centerline = was
                continue
            for jid in hosts_of.get(t.id, ()):
                j = jmap.get(jid)
                # The solve owns this coordinate for this junction: leave it, and accept
                # that the joint vertex and the junction now disagree by `off` -- they
                # already disagreed with one of the two, and the solve is the authority.
                if j is None or jid in dsu_own.parent:
                    continue
                p = j.position
                j.position = (axis, p[1]) if coord == 0 else (p[0], axis)
            flattened += 1
    return flattened


def _rejoin_run_pieces(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    thick: ThicknessFn,
    config: RuntimeConfig,
    interior: Dict[int, set],
) -> Tuple[List[WallTrace], Dict[int, JunctionPoint], bool]:
    """Rejoin the pieces of ONE traced run, whatever else is standing at the junction.

    The solver needs straight 2-point segments to constrain a wall onto an axis, so a run is
    cut into them on the way in. This is the way out: pieces are put back together by the
    `run_id` the tracer recorded, and by nothing else.

    Direction is NOT evidence that two runs are one wall (case C1). Two walls that happen to
    be collinear at a shared point are two walls, and merging them on that basis is a guess
    dressed as geometry — which is why the tolerance argument survives only for the hairpin
    guard below. Thickness must still be compatible (case T3): a run whose measured thickness
    steps part-way along is a thin partition abutting a thick wall that the tracer walked
    straight through, and its connection point belongs to neither.

    A THIRD trace at the junction does not stop the rejoin. It used to: the pass only looked
    at two-trace junctions, so wherever a branch happened to weld onto a piece boundary of the
    wall it meets, the wall stayed cut in two — a butt-T reported as three runs all ending at
    one point, which is the exact shape the no-cut rule exists to remove. The junction is kept
    and recorded as INTERIOR to the merged run instead, which is what a T is.

    Iterates full passes until stable; every merge strictly reduces the trace count, so it
    terminates. Returns (traces, jmap, merged_anything).
    """
    merged_total = False
    alive = {t.id: t for t in traces}
    while True:
        # Kept CURRENT through the pass, not snapshotted: a merge rewrites the survivor's
        # endpoints, and deciding from a stale snapshot whether a junction still has anything
        # standing at it is how a live trace ends up pointing at a deleted junction.
        incident: Dict[int, set] = {}
        for tid, t in alive.items():
            incident.setdefault(t.start_junction_id, set()).add(tid)
            incident.setdefault(t.end_junction_id, set()).add(tid)

        merged_any = False
        for jid in list(incident):
            if jid not in jmap:
                continue
            here = [alive[tid] for tid in incident.get(jid, ()) if tid in alive]
            # The two pieces of ONE run. A run reaching one junction with both its ends is a
            # ring closing on its own seam, and rejoining that is a self-loop.
            by_run: Dict[int, List[WallTrace]] = {}
            for t in here:
                if t.run_id is not None and jid in (t.start_junction_id, t.end_junction_id):
                    by_run.setdefault(t.run_id, []).append(t)
            pair = next((ts for ts in by_run.values() if len(ts) == 2), None)
            if pair is None:
                continue
            t1, t2 = pair
            a = other_end(t1, jid)
            b = other_end(t2, jid)
            if a not in jmap or b not in jmap:
                continue
            if a == b or a == jid or b == jid:
                continue  # would create a self-loop / degenerate 2-gon
            if not thickness_compatible(thick(t1), thick(t2), config):
                continue  # T3: collinear but a different wall -- leave the joint alone
            # Hairpin guard: the traces must CONTINUE through the junction,
            # i.e. leave it in opposite directions, not double back.
            pj, pa, pb = jmap[jid].position, jmap[a].position, jmap[b].position
            va = (pa[0] - pj[0], pa[1] - pj[1])
            vb = (pb[0] - pj[0], pb[1] - pj[1])
            if va[0] * vb[0] + va[1] * vb[1] >= 0:
                continue

            pts_1, ops_1 = _run_from(t1, a)
            pts_2, ops_2 = _run_from(t2, jid)
            t1.centerline, t1.openings = _concat_runs(pts_1, ops_1, pts_2, ops_2)
            # The audit reference restarts here: a merged run is a different object from
            # either piece, and keeping one piece's direction would report the assembly
            # itself as a rotation. From this point on the difference means what it says.
            t1.traced_orientation_deg = segment_angle_mod180((t1.centerline[0],
                                                              t1.centerline[-1]))
            t1.start_junction_id, t1.end_junction_id = a, b
            del alive[t2.id]
            # t1 was (a, jid) and t2 was (jid, b); t1 is now (a, b) and t2 is gone.
            incident[jid] -= {t1.id, t2.id}
            incident.setdefault(b, set()).discard(t2.id)
            incident[b].add(t1.id)
            if incident[jid]:
                # Something else still meets the wall here — a T. The junction stays, and the
                # run it no longer ends at now passes THROUGH it.
                interior.setdefault(jid, set()).add(t1.id)
                interior[jid].discard(t2.id)
            else:
                del jmap[jid]
                interior.pop(jid, None)
            for _jj, hosts in interior.items():
                if t2.id in hosts:  # the absorbed piece was somebody's host
                    hosts.discard(t2.id)
                    hosts.add(t1.id)
            merged_any = merged_total = True

        if not merged_any:
            return list(alive.values()), jmap, merged_total


def _reject_kinks(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    arc_ids: set,
    thick: ThicknessFn,
    config: RuntimeConfig,
) -> Tuple[List[WallTrace], int]:
    """Drop the stub that bends a wall (case C4). A kink is never architecture.

    A wall runs straight, turns a proper corner, or curves. A single bend of 6-45 degrees
    that then stops bending is not something an architect drew — it is us. Measured on
    L101: at all 106 kink junctions the SHORTER member has median length 23 px and 104 of
    106 are under 60 px, while the longer member reaches 1531 px. A 23 px stub is bending
    a real wall. Rejecting every shorter member costs 1.08% of total wall length.

    Most of them are stair-tread and break-line hatching the model fired on, which is why
    the kink population concentrates in stair cores well above the sheet baseline.

    Arc-chain members are exempt: a curved wall turns by design, and the turns that make it
    a curve live in this same band. Thickness steps are exempt too — those are case T3, two
    real walls meeting, and the runtime is required to leave that joint alone.
    """
    incident: Dict[int, List[WallTrace]] = {}
    for t in traces:
        incident.setdefault(t.start_junction_id, []).append(t)
        incident.setdefault(t.end_junction_id, []).append(t)

    doomed: set = set()
    for jid, ts in incident.items():
        if len(ts) != 2 or ts[0].id == ts[1].id or jid not in jmap:
            continue
        t1, t2 = ts
        if t1.id in arc_ids or t2.id in arc_ids or t1.id in doomed or t2.id in doomed:
            continue
        turn = _trace_dir_diff(t1, t2)
        if not (config.collinear_merge_angle_deg <= turn <= config.arc_max_turn_deg):
            continue
        if not thickness_compatible(thick(t1), thick(t2), config):
            continue                      # T3: two walls meeting, not a kink
        a, b = other_end(t1, jid), other_end(t2, jid)
        if a == b or a not in jmap or b not in jmap:
            continue
        pj, pa, pb = jmap[jid].position, jmap[a].position, jmap[b].position
        va = (pa[0] - pj[0], pa[1] - pj[1])
        vb = (pb[0] - pj[0], pb[1] - pj[1])
        if va[0] * vb[0] + va[1] * vb[1] >= 0:
            continue                      # hairpin, not a continuation
        victim = t1 if t1.length_px <= t2.length_px else t2
        # The shorter member is only a kink STUB if it is short next to its own thickness.
        # Being merely the shorter of two is not evidence of anything: two walls of equal
        # standing can meet at a shallow bend, and deleting one of them because it lost a
        # comparison is how a real wall disappears.
        vt = thick(victim)
        if vt > 0.0 and victim.length_px >= config.kink_max_stub_thickness_mult * vt:
            continue
        doomed.add(victim.id)

    if not doomed:
        return traces, 0
    return [t for t in traces if t.id not in doomed], len(doomed)


def _snap_admissible(
    delta: float,
    coord: int,
    comp_jids: List[int],
    dsu: "_DSU",
    incident_t: Dict[int, List[WallTrace]],
    jmap: Dict[int, JunctionPoint],
    config: RuntimeConfig,
) -> bool:
    """Would moving this component by `delta` rotate a wall? (decision D10 / case C4)

    A component snap shifts one coordinate of every junction in the component. A trace
    with BOTH ends in the component is translated — its direction is untouched, which is
    why axis-constrained members are safe by construction. A trace with only ONE end here
    is swung about its other end, and that is the mechanism behind the kinks: diagonals
    are never axis-constrained, so a diagonal sharing a junction with a snapping vertical
    gets rotated by it and its joint no longer lines up.

    A kink is ours, not the architect's. So the snap is refused when it would turn any
    straddling trace by more than `snap_max_rotation_deg`, and the component keeps its
    unsnapped mean instead.
    """
    from math import atan2, degrees

    root = dsu.find(comp_jids[0]) if comp_jids else None
    inside = set(comp_jids)
    for jid in comp_jids:
        for t in incident_t.get(jid, ()):
            other = other_end(t, jid)
            if other in inside and dsu.find(other) == root:
                continue                      # both ends move together: pure translation
            p, q = jmap.get(jid), jmap.get(other)
            if p is None or q is None:
                continue
            vx, vy = p.position[0] - q.position[0], p.position[1] - q.position[1]
            if abs(vx) < 1e-9 and abs(vy) < 1e-9:
                continue
            before = degrees(atan2(vy, vx))
            if coord == 0:
                vx += delta
            else:
                vy += delta
            after = degrees(atan2(vy, vx))
            turn = abs(after - before) % 360.0
            if min(turn, 360.0 - turn) > config.snap_max_rotation_deg:
                return False
    return True


def _anchor_junctions(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    tol_deg: float,
) -> set:
    """Junction ids whose members ALREADY meet at 90 degrees (case T2 / decision D11).

    A square connection is something the solve asserted, not something the tracer guessed —
    the solve emits exact 0/90, so a real anchor reads 0.0 degrees off square. Once asserted
    it is frozen: consolidation, corner closure and the component solve may move other
    geometry ONTO an anchor, never the anchor itself. Otherwise the midpoint rule in
    `_consolidate_junctions` walks a true corner off its position, and the kink it leaves is
    then blamed on the tracer.

    Recomputed at the top of every sweep on purpose. On sweep 1 the raw welded geometry is
    rarely exact, so there are few anchors and the solve does its job; from sweep 2 the
    corners the solve made exact are frozen. That ordering IS the rule "the solve establishes
    squareness once, then nothing may move it".
    """
    incident: Dict[int, List[WallTrace]] = {}
    for t in traces:
        incident.setdefault(t.start_junction_id, []).append(t)
        incident.setdefault(t.end_junction_id, []).append(t)

    anchors = set()
    for jid, ts in incident.items():
        if jid not in jmap or len(ts) < 2:
            continue
        for i in range(len(ts)):
            for k in range(i + 1, len(ts)):
                if abs(_trace_dir_diff(ts[i], ts[k]) - 90.0) <= tol_deg:
                    anchors.add(jid)
                    break
            if jid in anchors:
                break
    return anchors


def _dedup_parallel(
    traces: List[WallTrace],
    thick: ThicknessFn,  # memoized per iteration
    config: RuntimeConfig,
) -> List[WallTrace]:
    """Drop near-parallel duplicates whose bodies interpenetrate beyond joint scale.

    A pair qualifies when: directions within the collinear tolerance,
    perpendicular separation < (t1+t2)/2 (bodies overlap), longitudinal span
    overlap > max(t1, t2) (more than an L/T corner region or a graze), and
    the smaller trace is shadowed over ≥ `dedup_min_shadow_frac` of its
    length. The dominant trace (thicker, then longer) survives.

    NOT thickness-gated, deliberately (case T3 gates joins, not this). A near-parallel
    pair of incompatible thickness whose bodies interpenetrate is a sliver lying INSIDE a
    wall, not two walls meeting — dropping it is right. Thickness stays what it already
    is here: the tie-break for which of the two survives.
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
        return [t for t in traces if t.id not in losers]
    return traces


def _consolidate_junctions(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    radius: float,
    anchors: Optional[set] = None,
    weld_radius: float = 0.0,
    conflict_out: Optional[set] = None,
) -> Tuple[int, int]:
    """Merge junction pairs within `radius` px — the same physical corner
    split in two by a weld near-miss (observed downstream: clusters 4.4 px
    apart with a 3 px weld radius, leaving the consumer unable to join the
    walls). Position of the merged junction is the midpoint; the next solve
    iteration re-squares axis members through it exactly. Degenerate traces
    created by a merge (start == end) collapse to zero length and die in the
    min-length filter. Strictly decreases junction count. Returns the number
    of merges.

    NOT thickness-gated, deliberately (case T3 gates joins, not this). Thickness says
    nothing about whether two junctions are the same physical corner — a thin partition
    and a thick wall can meet at one corner the weld split in two, and refusing to
    reunite it would leave the consumer unable to join them. What this pass must not do
    is MOVE a corner that is already square; that is the anchor rule below.

    Anchors (case T2 / D11) override the midpoint: one anchor in the pair and the merged
    junction takes the ANCHOR's position, with the anchor kept as the DSU root so later
    merges keep resolving to it. Two anchors and the pair is not merged at all — merging
    would have to move one of them — unless they are within one weld radius, where they
    are the same point to measurement precision. Returns (merges, anchor conflicts);
    `conflict_out`, when given, collects the junction ids so the taxonomy can flag them.
    """
    anchors = anchors or set()
    conflicts = 0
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
                d = hypot(pa[0] - pb[0], pa[1] - pb[1])
                if d > radius:
                    continue
                a_anchor, b_anchor = a in anchors, b in anchors
                if a_anchor and b_anchor and d > weld_radius:
                    # Two square corners the solve asserted. Merging must move one of
                    # them, so it is refused; within a single weld radius they are one
                    # point to measurement precision and the first survives.
                    conflicts += 1
                    if conflict_out is not None:
                        conflict_out.update((a, b))
                    continue
                # The anchor survives IN PLACE; the other junction merges onto it. Only
                # when neither is an anchor does the midpoint rule apply.
                keep, drop = (b, a) if (b_anchor and not a_anchor) else (a, b)
                if not (a_anchor or b_anchor):
                    jmap[keep].position = ((pa[0] + pb[0]) / 2.0,
                                           (pa[1] + pb[1]) / 2.0)
                dsu.parent[drop] = keep
                del jmap[drop]
                merged += 1
                if drop == a:
                    break   # `a` is gone; its remaining neighbours are `keep`'s problem

    if merged:
        for t in traces:
            t.start_junction_id = dsu.find(t.start_junction_id)
            t.end_junction_id = dsu.find(t.end_junction_id)
    return merged, conflicts


def _close_corners(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    thick: ThicknessFn,  # memoized per iteration
    config: RuntimeConfig,
    anchors: Optional[set] = None,
    conflict_out: Optional[set] = None,
) -> Tuple[bool, int]:
    """Merge free wall ends into nearby walls' end junctions (corner closure).

    A corner whose endpoints are offset by more than the weld radius never got
    a shared junction, so the consumer cannot join the walls and the
    overshooting end penetrates the neighbor's body. For each free (degree-1)
    endpoint within body+weld reach of a non-collinear trace's END REGION,
    merge it into that trace's end junction, positioned at the two lines'
    intersection — the true corner. Mid-span hits (T-splitting) are out of
    scope. Each closure removes one junction → strictly decreasing →
    terminates. Returns whether anything was closed.
    """
    # First: same-corner junction clusters split by a weld near-miss — merge
    # them outright (degree-independent; handles deg-2-to-deg-2 cases the
    # free-end scan below cannot see).
    anchors = anchors or set()
    closed, conflicts = _consolidate_junctions(
        traces, jmap, 2.0 * config.junction_weld_radius,
        anchors=anchors, weld_radius=config.junction_weld_radius,
        conflict_out=conflict_out,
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
            #
            # Thickness gates the COLLINEAR branch only. A collinear butt-gap between
            # incompatible thicknesses is case T3 -- two walls in line, not one broken
            # one -- and closing it moves a joint that belongs to neither. A genuine
            # corner is left ungated: a thin partition legitimately corners into a thick
            # wall, and that corner still has to close.
            compatible = thickness_compatible(thick(A), thick(B), config)
            if not compatible and _trace_dir_diff(A, B) < config.collinear_merge_angle_deg:
                continue
            ux, uy = (q2[0] - p2[0]) / Lb, (q2[1] - p2[1]) / Lb
            s    = (P[0] - p2[0]) * ux + (P[1] - p2[1]) * uy
            perp = abs((P[0] - p2[0]) * (-uy) + (P[1] - p2[1]) * ux)
            reach = thick(B) / 2.0 + config.junction_weld_radius
            if perp >= reach:
                continue
            # The end region reaches INTO the wall by a full thickness and OUT of it by the
            # same body-half-plus-slack the perpendicular test uses. It used to reach out by
            # the bare weld radius, which is not enough to cross what the corner itself
            # removes: skeletonizing a 90 degree corner leaves a 45 degree chamfer across it,
            # that chamfer is its own short run, min-length drops it, and the two ends are
            # then left about half a thickness PAST each other's end — inside the wall's
            # material, outside a 3 px weld radius. Across is across whichever way it is
            # measured.
            end_reach = thick(B) + config.junction_weld_radius
            out_reach = (thick(B) / 2.0 + config.junction_weld_radius
                         if _trace_dir_diff(A, B) >= config.collinear_merge_angle_deg
                         else config.junction_weld_radius)
            if -out_reach <= s <= end_reach:
                target = B.start_junction_id
            elif Lb - end_reach <= s <= Lb + out_reach:
                target = B.end_junction_id
            else:
                continue  # mid-span T — out of scope
            if target == jid:
                continue
            # Compatible candidates win outright; perpendicular distance only breaks
            # ties within a class. A thick wall's end should not take the joint from a
            # compatible neighbour by being a fraction of a pixel closer.
            rank = (0 if compatible else 1, perp)
            if best is None or rank < best[0]:
                best = (rank, B, target)

        if best is None:
            continue
        _, B, target_jid = best
        tj = jmap.get(target_jid)
        if tj is None:
            continue
        a_other_jid = other_end(A, jid)
        if target_jid == a_other_jid:
            continue  # would collapse A into a self-loop
        # The free end retargets onto `tj` either way; what is conditional is whether
        # `tj` MOVES to the true line intersection. An anchor is a square corner the
        # solve asserted (case T2 / D11) and is frozen — geometry moves onto it, never
        # the other way. This is the behaviour change that makes T2 real.
        if target_jid not in anchors:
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
                _reseat_ends(t, j0.position, j1.position)
    return bool(closed), conflicts


def graph_regularize(
    traces: List[WallTrace],
    junctions: List[JunctionPoint],
    config: RuntimeConfig,
    thickness_of: ThicknessFn,  # EDT sampler from the driver
    grid_axes: Optional[GridAxes] = None,
    progress: Optional[Callable[[str], None]] = None,
    thickness_min_of: Optional[ThicknessFn] = None,
    gap_evidence: Optional[GapEvidenceFn] = None,
    off_plan_trace_ids: Optional[set] = None,
    counters: Optional[dict] = None,
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Regularize the welded wall graph; returns the surviving traces/junctions.

    `grid_axes` ({"v_lines": [...], "h_lines": [...]}, from `detect_grid_axes`)
    snaps whole axis components onto nearby structural grid lines; pass None
    (or empty lists) to solve from member geometry alone.
    """
    jmap: Dict[int, JunctionPoint] = {j.id: j for j in junctions}
    v_grid = list(grid_axes.get("v_lines", [])) if grid_axes else []
    h_grid = list(grid_axes.get("h_lines", [])) if grid_axes else []
    # An untrusted grid is not a coordinate system. `plan_bounds` already refuses to cull on one,
    # but the snap used to ignore trust and pull walls onto whatever lines the detector returned:
    # on 376 part 2 (trust 0.0) four "vertical axes" a median 5.5 px apart. Axes with no `trust`
    # recorded (built by hand, as in the tests) are taken as given.
    trust = grid_axes.get("trust") if grid_axes else None
    snap_skipped = bool(trust is not None and (v_grid or h_grid)
                        and float(trust) < config.grid_trust_cull_floor)
    if snap_skipped:
        v_grid, h_grid = [], []
    if counters is not None:
        counters["grid_snap"] = {
            "applied": bool(v_grid or h_grid),
            "max_dist_px": config.ortho_snap_max_dist,
            "reason": (f"untrusted grid ({float(trust):.2f} < {config.grid_trust_cull_floor:.2f})"
                       if snap_skipped else "trusted" if (v_grid or h_grid) else "no grid axes"),
        }

    # Alternate (classify → solve) and chain collapse to fixpoint. The solve
    # creates collinearity for the collapse (stubs solved onto one axis
    # component); a collapse can in turn drag a near-axis trace into the
    # classification band, needing one more solve. Terminates because every
    # collapse strictly reduces the trace count -- and so does a BRIDGE, while `closed`
    # reduces the JUNCTION count and an ATTACHMENT reduces the count of free ends not yet
    # attached (`interior` only ever grows, and an attached junction is never offered again).
    # The decreasing measure is therefore (traces + junctions + unattached free ends), not
    # traces alone. Any future reduction step must shrink one of the three, or this loop
    # stops terminating. At fixpoint
    # every trace is either exactly on-axis or farther than `ortho_tolerance_deg` off it.
    # Thickness is a pure function of the centerline (dt, stride and window are fixed), so key
    # the memo on geometry and it survives across passes. Per-pass it did not: late passes
    # barely move the graph, and 75% of samplings were re-measuring an unchanged trace.
    _th_cache: Dict[Tuple[int, Tuple[Point, ...]], float] = {}

    def thick(t: WallTrace) -> float:
        key = (t.id, tuple(t.centerline))
        if key not in _th_cache:
            _th_cache[key] = thickness_of(t)
        return _th_cache[key]

    sweep = 0
    conflicts_total = 0
    # Cleared every sweep: a conflict the solve resolved on pass 3 is not a standing defect,
    # so only the LAST sweep's set — the one taken at fixpoint — reaches the taxonomy.
    conflict_jids: set = set()
    kinks_total = 0
    flattened_total = 0
    bridges_total: Dict[str, int] = {}
    attached_total = 0
    # Junction id -> host trace ids it is attached to MID-SPAN. A host is never split,
    # so these incidences cannot be read off start/end junction ids.
    interior: Dict[int, set] = {}
    while True:
        sweep += 1
        conflict_jids.clear()
        if sweep > _MAX_SWEEPS:
            # Loud, not a log line: the two invariants this module sells downstream -- every
            # trace exactly on-axis or clearly off it, and no endpoint stranded inside another
            # wall's body -- only hold AT fixpoint. Truncating silently would hand the Revit
            # consumer a graph it cannot join, and `progress` is None for tests, eval_runtime,
            # parity_harness and the notebook, so nobody would hear it.
            raise RuntimeError(
                f"graph_regularize did not converge in {_MAX_SWEEPS} passes "
                f"({len(traces)} traces, {len(jmap)} junctions left). This is a bug in a "
                f"reduction step, not a tuning problem."
            )
        # Bounded by _MAX_SWEEPS and typically 6-7 lines. Worth the noise: without it a slow
        # stage is indistinguishable from a hang, which cost a day of debugging.
        if progress:
            progress(f"regularize pass {sweep}: {len(traces)} traces, {len(jmap)} junctions")
        # Anchors FIRST, so every later step this sweep sees the same frozen set.
        # Sweep 1 finds few (raw welded geometry is rarely exact) and the solve does its
        # job; from sweep 2 the corners the solve made exact are frozen.
        anchors = _anchor_junctions(traces, jmap, config.anchor_square_tol_deg)

        # Arc candidates are never axis-constrained (curved walls are not structural
        # grid members).  Recompute each iteration so traces removed by loop
        # reductions re-enter normal handling on the next pass.
        #
        # Two ways to be one. A CHAIN of traces is the old case, a curve the tracer had to
        # interrupt. A single RUN that the tracer marked curved is now the ordinary case, and
        # it has to be excluded explicitly: each short piece of a curve is individually within
        # `ortho_tolerance_deg` of an axis, so the solve happily flattens the curve into a
        # staircase and then nothing downstream can tell it was ever an arc. Measured on L101:
        # 149 runs leave the tracer curved and only ONE still turns like a curve by the time
        # `extract_arcs` sees it — 69 of the rest have turns knocked out of the arc band.
        arc_candidate_ids = {t.id for t in traces if t.curved_run}
        arc_candidate_ids |= {
            t.id
            for chain in find_arc_chains(traces, jmap, config, thick=thick)
            for t in chain
        }

        # classify on current directions (skip arc candidates)
        vertical: List[WallTrace] = []
        horizontal: List[WallTrace] = []
        for t in traces:
            if t.id in arc_candidate_ids:
                continue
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

        # Which traces touch each junction — used by the snap-rotation test below.
        incident_t: Dict[int, List[WallTrace]] = {}
        for t in traces:
            incident_t.setdefault(t.start_junction_id, []).append(t)
            incident_t.setdefault(t.end_junction_id, []).append(t)

        def component_values(
            dsu: _DSU, members: List[WallTrace], coord: int, grid: List[float]
        ) -> Tuple[Dict[int, float], int]:
            sums: Dict[int, float] = {}
            counts: Dict[int, int] = {}
            for t in members:
                mid = (t.centerline[0][coord] + t.centerline[-1][coord]) / 2.0
                root = dsu.find(t.start_junction_id)
                sums[root] = sums.get(root, 0.0) + mid
                counts[root] = counts.get(root, 0) + 1

            # Junctions per component, so an anchor's coordinate can override the mean
            # and the snap test knows which traces straddle the component boundary.
            comp_jids: Dict[int, List[int]] = {}
            for jid in dsu.parent:
                comp_jids.setdefault(dsu.find(jid), []).append(jid)

            out: Dict[int, float] = {}
            bad = 0
            for root in sums:
                jids = comp_jids.get(root, [])
                anchored = [jmap[j].position[coord] for j in jids
                            if j in anchors and j in jmap]
                if anchored:
                    # D11: the component takes its anchors' coordinate and is NOT snapped
                    # — an anchor is a position the solve already asserted, and a grid snap
                    # would walk it off. Anchors that disagree by more than a weld radius
                    # cannot all be honoured; fall back to the mean (axis exactness must
                    # still hold) and count it.
                    if max(anchored) - min(anchored) <= config.junction_weld_radius:
                        out[root] = sum(anchored) / len(anchored)
                        continue
                    bad += 1
                    conflict_jids.update(j for j in jids if j in anchors)
                    out[root] = sums[root] / counts[root]
                    continue

                mean = sums[root] / counts[root]
                candidate = _snap_to_grid(mean, grid, config.ortho_snap_max_dist)
                # D10: a snap may translate a run, never rotate one. Every member trace
                # has BOTH ends in this component and so cannot rotate; a trace with only
                # one end here is swung by the move. Refuse the snap if that swing exceeds
                # the bound — this is what makes diagonal walls untouchable.
                if candidate != mean and not _snap_admissible(
                    candidate - mean, coord, jids, dsu, incident_t, jmap, config
                ):
                    candidate = mean
                out[root] = candidate
            return out, bad

        x_of, bad_x = component_values(dsu_x, vertical, 0, v_grid)
        y_of, bad_y = component_values(dsu_y, horizontal, 1, h_grid)
        conflicts_total += bad_x + bad_y
        for j in jmap.values():
            x, y = j.position
            if j.id in dsu_x.parent:
                x = x_of[dsu_x.find(j.id)]
            if j.id in dsu_y.parent:
                y = y_of[dsu_y.find(j.id)]
            j.position = (x, y)

        # Sync centerlines so the collapse's direction test sees solved geometry. Only the
        # END vertices move — the solve constrains junctions, and a run's interior vertices
        # are traced geometry no junction speaks for. Rebuilding the whole centerline from
        # its two junctions (which is what this used to do, correctly, while every trace was
        # a 2-point segment) silently straightens every bridged run back into a chord.
        for t in traces:
            pa = jmap[t.start_junction_id].position
            pb = jmap[t.end_junction_id].position
            _reseat_ends(t, pa, pb)
        # ... and then put the INTERIOR of a solved axis wall on that axis too, where the
        # wall's own body says the interior is only wobble. The line above is what bends a
        # straight wall (it moves the two ends and nothing else); this is the other half of
        # it, and it belongs here rather than after the fixpoint so the collapse, the corner
        # closure and the kink test all see the wall as straight as the mask says it is.
        flattened_total += _flatten_axis_interiors(
            vertical, horizontal, jmap, dsu_x, dsu_y, interior, thick, config
        )

        traces, jmap, merged = _rejoin_run_pieces(traces, jmap, thick, config, interior)

        # Trace-removing reductions INSIDE the loop: removing a trace changes
        # junction degrees and can turn a T into a collinear continuation
        # pair, which the next collapse must absorb — any of these after the
        # stage would re-create the very kinks it exists to remove. Collapse
        # runs first each iteration so short stubs in chains are rescued into
        # longer walls before filtering. All strictly reducing → terminates.
        before = len(traces)

        # 1) min length — how big is this thing, really? (D-12.2)
        #    The chord between the two end junctions, EXCEPT for a run that closes on itself,
        #    where the chord is zero by construction and the run's own length is the only
        #    honest answer. Both halves of that were measured rather than assumed:
        #      * pure path length is wrong. It keeps a run that DOUBLES BACK — measured on T3,
        #        17 runs contain a turn over 150 degrees, 7 of them with a chord under 20 px,
        #        and one is a 2 px wide spike running 54 px up and 60 px back down. Its path is
        #        115 px, its actual extent is 6 px, and letting it through broke the unclosed-
        #        corner gate. A wall does not reverse direction; counting a sliver twice does
        #        not make it a wall.
        #      * pure chord is wrong only for a closed run, and only there — measured on T3 and
        #        L101, no OPEN run has a chord that misrepresents it (1.1% bend at all, and
        #        none far enough to cross the threshold).
        #    So the exception is written for exactly the case that needs it.
        traces = [
            t for t in traces
            if (_poly_len(t.centerline) if t.start_junction_id == t.end_junction_id
                else hypot(t.centerline[-1][0] - t.centerline[0][0],
                           t.centerline[-1][1] - t.centerline[0][1]))
            >= config.min_segment_length_px
        ]

        # 2) phantom thickness — pen strokes/leaders/slivers are not walls.
        #    Already whole-run: `thick` is the median over the run's whole centerline, and
        #    hazard H1 excludes samples inside an `OpeningSpan` so a wall bridged over a door
        #    is not condemned by the doorway it was closed across.
        traces = [t for t in traces if thick(t) >= config.min_thickness_px]

        # 3) parallel duplicates — two traces describing one wall
        traces = _dedup_parallel(traces, thick, config)

        # 4) kinks — a wall does not bend once by 20 degrees and then stop. Drop the
        #    stub that does it. Inside the loop with the other reductions: removing it
        #    turns the junction into a straight continuation the next collapse absorbs.
        traces, n_kinks = _reject_kinks(traces, jmap, arc_candidate_ids, thick, config)
        kinks_total += n_kinks

        dropped = len(traces) != before
        if dropped:
            referenced = {t.start_junction_id for t in traces} | {
                t.end_junction_id for t in traces
            }
            jmap = {jid: j for jid, j in jmap.items() if jid in referenced}
            # Release an attachment whose host has just been removed. `interior` is what stops
            # a free end being offered to the attachment pass twice; leaving a dead host in it
            # would strand that end for good — attached to nothing, and never retried.
            alive_ids = {t.id for t in traces}
            for jid in list(interior):
                interior[jid] &= alive_ids
                if not interior[jid]:
                    del interior[jid]

        # 4) corner closure — free ends offset beyond the weld radius never
        #    got a shared corner junction; merge them onto the neighboring
        #    wall's end at the true line intersection so the consumer can
        #    join the walls.
        closed, anchor_conflicts = _close_corners(traces, jmap, thick, config,
                                                 anchors=anchors,
                                                 conflict_out=conflict_jids)
        conflicts_total += anchor_conflicts

        # 5) bridging — two facing free ends with evidence that a wall belongs between
        #    them become one run. Last in the sweep because it consumes free ends, and
        #    corner closure has first claim on them: a free end that belongs on a
        #    neighbouring wall's corner is not one half of a broken wall.
        traces, jmap, bridge_counts = _bridge_free_ends(traces, jmap, thick, config,
                                                        gap_evidence, interior)
        bridged = sum(v for k, v in bridge_counts.items() if k != "candidates")
        for k, v in bridge_counts.items():
            bridges_total[k] = bridges_total.get(k, 0) + v

        # 6) mid-span attachment — a free end that dies inside another wall's body gets a
        #    shared junction there. Last, because a free end that can reach a corner or
        #    face another wall end belongs to those passes first.
        attached = _attach_mid_span(traces, jmap, thick, config, interior)
        attached_total += attached

        if not (merged or dropped or closed or bridged or attached):
            break

    if progress:
        progress(f"regularized to {len(traces)} traces in {sweep} passes")
        if kinks_total:
            progress(f"  {kinks_total} kink stub(s) rejected — a wall does not bend once "
                     f"and then stop")
        if bridges_total.get("tier1_mask") or bridges_total.get("tier2_door") \
                or bridges_total.get("tier3_jamb"):
            progress(f"  bridged {bridges_total.get('tier1_mask', 0)} broken wall(s) "
                     f"(mask), {bridges_total.get('tier2_door', 0)} door opening(s), "
                     f"{bridges_total.get('tier3_jamb', 0)} door frame(s)")
        if attached_total:
            progress(f"  {attached_total} free end(s) attached mid-span to the wall they "
                     f"die inside")
        if flattened_total:
            progress(f"  {flattened_total} axis wall(s) flattened onto their own axis — "
                     f"the solve moved their ends and left the interior behind")
        if conflicts_total:
            # Never silent: a conflict means two square corners the solve asserted could
            # not both be honoured, so something upstream is wrong about one of them.
            progress(f"  {conflicts_total} anchor conflict(s) — square corners that could "
                     f"not both be held")

    # Fit arcs from the final converged graph before the refresh snapshot.
    arc_rejects: Dict[str, int] = {}
    traces, jmap = extract_arcs(traces, jmap, config, thick=thick,
                                thick_min=thickness_min_of, report=arc_rejects)
    if progress and arc_rejects:
        progress("  arc candidates rejected: "
                 + ", ".join(f"{k}={v}" for k, v in sorted(arc_rejects.items())))

    # Refresh geometry, truthful flags, junction metadata
    #
    # A host carrying a MID-SPAN attachment keeps every vertex it has: the attachment inserted
    # a vertex at the joint, and that vertex is the only thing making the host pass through a
    # junction it does not end at. Straightening it away leaves `member_positions` pointing at
    # a point the run no longer visits (E3).
    interior_hosts = {tid for hosts in interior.values() for tid in hosts}
    members: Dict[int, List[int]] = {}
    for t in traces:
        members.setdefault(t.start_junction_id, []).append(t.id)
        members.setdefault(t.end_junction_id, []).append(t.id)
        if t.kind == "arc":
            # Arc traces keep their sampled centerline and computed geometry.
            continue
        pa: Point = jmap[t.start_junction_id].position
        pb: Point = jmap[t.end_junction_id].position
        _reseat_ends(t, pa, pb)
        # A run whose interior says nothing IS a straight line. Dropping those vertices moves
        # no junction -- only interior geometry, which no junction speaks for -- so no
        # invariant established above depends on them. Without this, a wall the fit made
        # straight can pick vertices back up from a bridge or a mid-span attachment and reach
        # the artifact bowing again.
        if (len(t.centerline) > 2
                and t.id not in interior_hosts
                and _chord_bow(t.centerline) <= config.straighten_final_eps):
            was = t.centerline
            t.centerline = [pa, pb]
            # Same rule `_flatten_axis_interiors` follows: dropping the interior may remove
            # wobble, never walk the centreline off the wall. Thickness is sampled ALONG the
            # centreline, so a chord that leaves the body measures thinner -- and this is the
            # LAST thing to touch geometry, after the in-loop phantom filter has had its say,
            # so a run thinned here reaches the artifact under `min_thickness_px` and fails
            # the phantom gate with nothing left to catch it. Measured on T3: fires once.
            if thick(t) < config.min_thickness_px:
                t.centerline = was
        # Length follows the run; orientation and the orthogonality flag stay chord-based,
        # because `orientation_deg` is documented as the DOMINANT run angle and both
        # renderers read it that way.
        t.length_px = _poly_len(t.centerline)
        t.orientation_deg = segment_angle_mod180((pa, pb))
        t.is_orthogonal = is_orthogonal((pa, pb), config.ortho_classify_tol_deg)

    live_tids = {t.id for t in traces}
    for jid, hosts in interior.items():
        # A host can be removed after an attachment was recorded (min-length, dedup, a kink).
        # Listing a dead trace id would send a consumer looking for a wall that is not there.
        if jid in jmap:
            members.setdefault(jid, []).extend(h for h in hosts if h in live_tids)

    by_tid = {t.id: t for t in traces}
    surviving: List[JunctionPoint] = []
    for jid, j in jmap.items():
        tids = members.get(jid, [])
        j.member_trace_ids = sorted(set(tids))
        j.member_positions = [_param_on_run(by_tid[tid], jid, j.position)
                              for tid in j.member_trace_ids if tid in by_tid]
        # Degree counts ARMS, not members: a run PASSING THROUGH this junction leaves in two
        # directions and contributes 2, one terminating here contributes 1. That is what keeps
        # T = 3 and cross = 4 meaning exactly what they meant when a through run was two
        # traces — so JUNCTION_COLORS and both renderers are unaffected by the no-cut rule.
        j.degree = arm_count(j, by_tid)
        j.kind = classify_junction_kind(j.degree)
        surviving.append(j)

    # Name every connection (D-taxonomy, 15 cases). Last, on the converged graph: a case is a
    # statement about the wall that survived, not about an intermediate one. Read-only —
    # nothing below this line moves, merges or drops anything.
    #
    # A junction touching an arc (or a run the tracer marked curved that no arc was fitted to)
    # is inside a curve, and a curve turns by a few degrees at every vertex exactly as a kink
    # does. Without this the fitted arcs would each report two kinks at their own ends.
    arc_jids = {
        j.id for j in surviving
        if any(by_tid[tid].kind == "arc" or by_tid[tid].curved_run
               for tid in j.member_trace_ids if tid in by_tid)
    }
    cases = classify_all(traces, surviving, config, thick,
                         arc_junction_ids=arc_jids,
                         off_plan_trace_ids=off_plan_trace_ids or (),
                         conflict_junction_ids=conflict_jids)
    for j in surviving:
        _kind, j.case, j.flags = cases[j.id]

    hist = case_histogram(surviving)
    flags = flag_histogram(surviving)
    if counters is not None:
        # The same numbers the progress lines carry, for every caller that passes no
        # progress — which is all of them except the two scripts.
        counters.update({
            "bridges": {k: v for k, v in bridges_total.items() if v},
            "kinks_rejected": kinks_total,
            "attached_mid_span": attached_total,
            "axis_flattened": flattened_total,
            "anchor_conflicts": conflicts_total,
            "arc_rejects": dict(arc_rejects),
            "cases": hist,
            "flags": flags,
            "sweeps": sweep,
        })
    if progress:
        if hist:
            progress("  connections: " + ", ".join(f"{k}={v}" for k, v in hist.items()))
        if flags:
            # Flags are what is SUSPECT about the graph, so they are reported even when the
            # case histogram looks healthy. Silence here would mean the pipeline accepted a
            # kink, a thickness step or an over-welded cluster without anyone hearing.
            progress("  flagged: " + ", ".join(f"{k}={v}" for k, v in flags.items()))

    return traces, surviving
