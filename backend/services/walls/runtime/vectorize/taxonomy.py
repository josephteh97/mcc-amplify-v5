"""The connection taxonomy: what kind of connection is this, and can it be trusted?

`classify_junction_kind` answers the question both renderers ask — one arm is an endpoint,
two an L, three a T, four or more a cross — and that answer stays exactly what it was. This
module answers the question the *pipeline* needs and never used to ask: **which of the fifteen
recognised connections is this**, and does anything about it look wrong?

The fifteen cases are defined in `openspec/changes/never-cut-traced-walls/design.md`. In brief:

  E1 terminus              a free end with nothing in reach
  E2 fragmentation partner a free end facing another free end — a wall E2 could not close
  E3 butt candidate        a free end dying inside another run's body, not yet attached
  E4 off-plan              a run outside the plan bounds (title block, legend, key plan)
  C1 collinear             two runs continuing straight through one point but NOT merged
  C2 arc member            two runs meeting inside an accepted curve
  C3 corner                a genuine L
  C4 kink                  a continuation-band turn that is neither arc nor thickness step
  T1 butt-T                one run through, one terminating — the ordinary T
  T2 three-way corner      three runs all terminating at one point
  T3 thickness step        a continuation between two runs of incompatible thickness
  X1 crossing              two runs each passing through one point
  X3 through + two butts   one run through, two terminating
  X2 four-way meeting      four runs all terminating
  S1 star                  five or more arms

**Degree is counted in ARMS.** A run passing through a junction leaves in two directions and
contributes 2; a run terminating there contributes 1. That is what keeps `T` = 3 and
`cross` = 4 meaning what they meant when the tracer still cut a through wall in half, so
`viz/overlay.py:JUNCTION_COLORS` and `web/overlay/overlay.js` need no change.

**Case versus flag.** The `case` is one label, chosen by structure and geometry. The `flags`
are additive and describe what is *suspect* about the junction regardless of its case:

  kink            a wall bends once, by a continuation-band angle, and then stops
  thickness_step  two incident members are of incompatible thickness (D12, case T3)
  over_welded     five or more arms — almost always `junction_weld_radius` merging a cluster
  anchor_conflict two square corners the solve asserted that could not both be honoured

So T3 as a *case* is the two-arm form, which is what the L101 measurement counted (218 of 833
two-arm junctions); a thin branch butting a thick wall at a T stays case T1 and carries the
`thickness_step` flag, because topologically it is still a butt-T and the rule that protects
it — no consolidation, no corner closure, no merge — is enforced at those sites, not by the
label. Nothing here removes, moves or merges anything: this module only names what is there.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.model_def.wall_trace import JunctionPoint, WallTrace
from backend.services.walls.runtime.vectorize.compat import thickness_compatible
from backend.services.walls.runtime.vectorize.geometry import (
    Point,
    angle_between_deg,
    nearest_on_polyline,
)
from backend.services.walls.runtime.vectorize.polylines import classify_junction_kind

CASES: Tuple[str, ...] = (
    "E1", "E2", "E3", "E4",
    "C1", "C2", "C3", "C4",
    "T1", "T2", "T3",
    "X1", "X2", "X3",
    "S1",
)

FLAGS: Tuple[str, ...] = ("kink", "thickness_step", "over_welded", "anchor_conflict")

# Two arms are "opposite" — one run passing through rather than two runs meeting — from here
# up. The design fixes it at 160 degrees and the spec scenario quotes 160-180, so it is the
# taxonomy's own definition of a through pair rather than a tunable anyone should sweep.
OPPOSITE_MIN_DEG = 160.0

# How far along a run to look for the direction it leaves a junction. Same 8 px the tracer
# uses to pair arms through a node: short enough to be local, long enough that one jagged
# skeleton vertex does not decide a corner is a kink.
_ARM_PROBE_PX = 8.0

# A member position within this of 0.0 or 1.0 is an END, not an interior attachment.
_END_EPS = 1e-6


@dataclass(frozen=True)
class Arm:
    """One direction a wall leaves a junction in.

    A run terminating at the junction contributes one arm; a run passing through contributes
    two, both with `terminates=False`, and they carry the same `trace_id`.
    """

    trace_id: int
    direction_deg: float  # 0-360, measured leaving the junction
    thickness_px: float
    terminates: bool


def _walk_direction(pts: Sequence[Point], seg: int, u: float, forward: bool) -> Optional[float]:
    """Direction leaving the point (seg, u) on `pts`, probing `_ARM_PROBE_PX` along the run."""
    a, b = pts[seg], pts[seg + 1]
    p0 = (a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u)
    idxs = range(seg + 1, len(pts)) if forward else range(seg, -1, -1)
    q = None
    for i in idxs:
        q = pts[i]
        if math.hypot(q[0] - p0[0], q[1] - p0[1]) >= _ARM_PROBE_PX:
            break
    if q is None or math.hypot(q[0] - p0[0], q[1] - p0[1]) <= 1e-9:
        return None
    return math.degrees(math.atan2(q[1] - p0[1], q[0] - p0[0])) % 360.0


def arms_at(
    junction: JunctionPoint,
    by_tid: Dict[int, WallTrace],
    thickness_of: Callable[[WallTrace], float],
) -> List[Arm]:
    """Every direction a wall leaves `junction` in, read off the members' own geometry.

    Uses `member_positions` when the graph carries them (a schema 2.1 artifact), falling back
    to the start/end junction ids, which is exactly what a 2.0 artifact meant: every member
    is at an end.
    """
    out: List[Arm] = []
    tids = junction.member_trace_ids
    positions = junction.member_positions
    for k, tid in enumerate(tids):
        t = by_tid.get(tid)
        if t is None or len(t.centerline) < 2:
            continue
        if k < len(positions):
            pos = positions[k]
        elif t.start_junction_id == junction.id:
            pos = 0.0
        elif t.end_junction_id == junction.id:
            pos = 1.0
        else:
            pos = 0.5
        th = thickness_of(t)
        _d, seg, u, _foot, _along, _total = nearest_on_polyline(t.centerline, junction.position)
        interior = _END_EPS < pos < 1.0 - _END_EPS
        wants = (True, False) if interior else (pos <= _END_EPS,)
        for forward in wants:
            ang = _walk_direction(t.centerline, seg, u, forward)
            if ang is not None:
                out.append(Arm(tid, ang, th, terminates=not interior))
    return out


def arm_count(
    junction: JunctionPoint,
    by_tid: Optional[Dict[int, WallTrace]] = None,
) -> int:
    """The junction's degree in arms: through members count 2, terminating members 1.

    Cheap enough to answer from `member_positions` alone; `by_tid` is accepted so a caller
    with the traces to hand can be sure a member that no longer exists is not counted.
    """
    tids = junction.member_trace_ids
    if by_tid is not None:
        live = [(k, tid) for k, tid in enumerate(tids) if tid in by_tid]
    else:
        live = list(enumerate(tids))
    if not junction.member_positions:
        return len(live)
    return sum(
        2 if _END_EPS < junction.member_positions[k] < 1.0 - _END_EPS else 1
        for k, _tid in live
        if k < len(junction.member_positions)
    )


def _through_pairs(arms: Sequence[Arm], config: RuntimeConfig) -> int:
    """How many disjoint pairs of these four arms are opposite AND thickness-compatible."""
    best = 0
    for i, j in ((0, 1), (0, 2), (0, 3)):
        rest = [k for k in range(4) if k not in (i, j)]
        n = 0
        for a, b in ((arms[i], arms[j]), (arms[rest[0]], arms[rest[1]])):
            if (angle_between_deg(a.direction_deg, b.direction_deg) >= OPPOSITE_MIN_DEG
                    and thickness_compatible(a.thickness_px, b.thickness_px, config)):
                n += 1
        best = max(best, n)
    return best


def classify_connection(
    arms: Sequence[Arm],
    config: RuntimeConfig,
    *,
    is_arc: bool = False,
    free_end_case: str = "E1",
) -> Tuple[str, str, List[str]]:
    """(kind, case, flags) for a junction with these arms.

    `is_arc` says the junction lies inside an accepted arc, which is the only thing that
    separates C2 from C4 — a curve turns by a few degrees at every vertex, and so does a kink.
    `free_end_case` is the E-family verdict, which needs the whole graph and so is decided by
    `classify_all`; on its own a free end is E1.
    """
    n = len(arms)
    kind = classify_junction_kind(n)
    flags: List[str] = []
    if any(not thickness_compatible(a.thickness_px, b.thickness_px, config)
           for a, b in combinations(arms, 2)):
        flags.append("thickness_step")

    if n >= 5:
        flags.append("over_welded")
        return kind, "S1", flags
    if n <= 1:
        return kind, free_end_case, flags

    if n == 2:
        # Turn is the deviation from straight-through: two arms leaving in exactly opposite
        # directions are 180 degrees apart and turn by 0.
        turn = 180.0 - angle_between_deg(arms[0].direction_deg, arms[1].direction_deg)
        if turn > config.arc_max_turn_deg:
            return kind, "C3", flags
        if turn < config.collinear_merge_angle_deg:
            # D8: two runs that merely line up are NOT merged, so this junction survives and
            # is a tracer defect worth counting, not a wall.
            return kind, "C1", flags
        if "thickness_step" in flags:
            return kind, "T3", flags
        if is_arc:
            return kind, "C2", flags
        flags.append("kink")
        return kind, "C4", flags

    if n == 3:
        # Structural, as the design defines it: a butt-T is one run continuing through plus
        # one ending on it. Three runs that all stop here are a three-way corner.
        return kind, ("T1" if any(not a.terminates for a in arms) else "T2"), flags

    pairs = _through_pairs(arms[:4], config)
    return kind, {2: "X1", 1: "X3"}.get(pairs, "X2"), flags


def facing_ends(
    pa: Point, ua: Point, th_a: float,
    pb: Point, ub: Point, th_b: float,
    config: RuntimeConfig,
) -> Optional[float]:
    """Gap between two free ends that face each other along one line, or None.

    This is case E2's *geometry* and nothing else — it says the two ends are shaped like the
    two halves of one broken wall, never that a wall belongs between them. That question is
    the evidence ladder's (`_bridge_free_ends`), and this predicate is deliberately separate
    from it so the taxonomy can count the pairs the ladder refused.

    Both ends must point at each other, the two runs must be collinear within
    `collinear_merge_angle_deg`, each end must lie inside the other's body
    (`bridge_max_lateral_frac` of the thinner wall) and the thicknesses must be compatible.
    """
    gap = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
    if gap <= 1e-9:
        return None
    to = ((pb[0] - pa[0]) / gap, (pb[1] - pa[1]) / gap)
    if ua[0] * to[0] + ua[1] * to[1] <= 0.0:
        return None
    if ub[0] * to[0] + ub[1] * to[1] >= 0.0:
        return None
    if -(ua[0] * ub[0] + ua[1] * ub[1]) < math.cos(math.radians(config.collinear_merge_angle_deg)):
        return None
    if not thickness_compatible(th_a, th_b, config):
        return None
    thin = min(th_a, th_b) if min(th_a, th_b) > 0 else max(th_a, th_b, 1.0)
    lat_cap = config.bridge_max_lateral_frac * thin
    if abs(-ua[1] * (pb[0] - pa[0]) + ua[0] * (pb[1] - pa[1])) > lat_cap:
        return None
    if abs(-ub[1] * (pa[0] - pb[0]) + ub[0] * (pa[1] - pb[1])) > lat_cap:
        return None
    return gap


def _outward(arm: Arm) -> Point:
    """Unit vector pointing away from the wall — the direction the run would continue in."""
    r = math.radians(arm.direction_deg)
    return (-math.cos(r), -math.sin(r))


def _free_end_case(
    jid: int,
    arm: Arm,
    position: Point,
    by_tid: Dict[int, WallTrace],
    free: Dict[int, Tuple[Arm, Point]],
    bins: Dict[Tuple[int, int], List[int]],
    body_bins: Dict[Tuple[int, int], List[int]],
    cell: float,
    th: Dict[int, float],
    config: RuntimeConfig,
    off_plan_trace_ids: Set[int],
) -> str:
    if arm.trace_id in off_plan_trace_ids:
        return "E4"

    # An arm points along the wall, INTO it. The facing test asks where the wall would carry
    # on to, so it takes the outward direction — the arm reversed.
    ua = _outward(arm)
    reach = config.bridge_search_thickness_mult * max(arm.thickness_px, 1.0)
    cx, cy = int(position[0] // cell), int(position[1] // cell)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for other in bins.get((cx + dx, cy + dy), ()):
                if other == jid:
                    continue
                arm_b, pb = free[other]
                if arm_b.trace_id == arm.trace_id:
                    continue  # a run whose own two ends face each other is not two walls
                ub = _outward(arm_b)
                gap = facing_ends(position, ua, arm.thickness_px,
                                  pb, ub, arm_b.thickness_px, config)
                if gap is not None and gap <= min(
                    reach, config.bridge_search_thickness_mult * max(arm_b.thickness_px, 1.0)
                ):
                    return "E2"

    # E3: dying inside another run's body. `_attach_mid_span` closes these, so a survivor is
    # one it refused — an arc end, or a hit too near the host's own terminus.
    near: Set[int] = set()
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            near.update(body_bins.get((cx + dx, cy + dy), ()))
    for hid in near:
        if hid == arm.trace_id:
            continue
        host = by_tid[hid]
        if jid in (host.start_junction_id, host.end_junction_id):
            continue
        tb = th.get(hid, 0.0)
        if tb <= 0.0:
            continue
        d, _seg, _u, _foot, along, total = nearest_on_polyline(host.centerline, position)
        if d >= tb / 2.0 + config.junction_weld_radius:
            continue
        if min(along, total - along) <= config.junction_weld_radius:
            continue
        return "E3"
    return "E1"


def classify_all(
    traces: Sequence[WallTrace],
    junctions: Sequence[JunctionPoint],
    config: RuntimeConfig,
    thickness_of: Callable[[WallTrace], float],
    *,
    arc_junction_ids: Iterable[int] = (),
    off_plan_trace_ids: Iterable[int] = (),
    conflict_junction_ids: Iterable[int] = (),
) -> Dict[int, Tuple[str, str, List[str]]]:
    """Classify every junction in one pass; returns jid -> (kind, case, flags).

    Read-only. The E-family needs to see the other free ends and the other runs' bodies, so
    it is decided here rather than in `classify_connection`, over the same grid index the
    bridging and attachment passes use.
    """
    by_tid = {t.id: t for t in traces}
    th = {t.id: thickness_of(t) for t in traces}
    arc_jids = set(arc_junction_ids)
    off_plan = set(off_plan_trace_ids)
    conflicts = set(conflict_junction_ids)

    all_arms: Dict[int, List[Arm]] = {
        j.id: arms_at(j, by_tid, lambda t: th.get(t.id, 0.0)) for j in junctions
    }
    free: Dict[int, Tuple[Arm, Point]] = {
        j.id: (all_arms[j.id][0], j.position)
        for j in junctions
        if len(all_arms[j.id]) == 1
    }

    cell = 64.0
    bins: Dict[Tuple[int, int], List[int]] = {}
    for jid, (_arm, p) in free.items():
        bins.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append(jid)
    body_bins: Dict[Tuple[int, int], List[int]] = {}
    for t in traces:
        for a, b in zip(t.centerline, t.centerline[1:]):
            seg = math.hypot(b[0] - a[0], b[1] - a[1])
            steps = max(1, int(seg / (cell / 2.0)))
            for k in range(steps + 1):
                f = k / steps
                q = (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
                body_bins.setdefault((int(q[0] // cell), int(q[1] // cell)), []).append(t.id)

    out: Dict[int, Tuple[str, str, List[str]]] = {}
    for j in junctions:
        arms = all_arms[j.id]
        fe = "E1"
        if len(arms) == 1:
            fe = _free_end_case(j.id, arms[0], j.position, by_tid, free, bins,
                                body_bins, cell, th, config, off_plan)
        kind, case, flags = classify_connection(
            arms, config, is_arc=j.id in arc_jids, free_end_case=fe
        )
        if j.id in conflicts:
            flags.append("anchor_conflict")
        out[j.id] = (kind, case, flags)
    return out


def case_histogram(junctions: Iterable[JunctionPoint]) -> Dict[str, int]:
    """Case counts in taxonomy order, omitting cases that did not occur."""
    counts: Dict[str, int] = {}
    for j in junctions:
        if j.case:
            counts[j.case] = counts.get(j.case, 0) + 1
    return {c: counts[c] for c in CASES if c in counts}


def flag_histogram(junctions: Iterable[JunctionPoint]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for j in junctions:
        for f in j.flags:
            counts[f] = counts.get(f, 0) + 1
    return {f: counts[f] for f in FLAGS if f in counts}
