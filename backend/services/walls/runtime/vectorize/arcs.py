"""Curved-wall extraction: arc-candidate chain detection and Kåsa circle fitting.

After graph_regularize's fixpoint loop collapses straight chains, genuine curved
walls remain as chains of short stubs through two-trace junctions whose per-vertex
turns are consistently bending in one direction.  This module provides:

  `find_arc_chains`   — maximal consistent-sign chains with turns in the arc band
  `fit_circle_kasa`   — Kåsa least-squares circle fit on the chain's junction pts
  `extract_arcs`      — gates (residual, sweep, radius) → replaces accepted chains
                        with one arc-kind WallTrace; rejected chains stay as-is
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.vectorize.compat import thickness_compatible
from backend.services.walls.runtime.model_def.wall_trace import JunctionPoint, WallTrace
from backend.services.walls.runtime.vectorize.geometry import Point, other_end, segment_angle_mod180, signed_turn_rad


def find_arc_chains(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    config: RuntimeConfig,
    *,
    thick: Optional[Callable[[WallTrace], float]] = None,
) -> List[List[WallTrace]]:
    """Return maximal chains of traces with consistent arc turning.

    `thick` (optional, keyword-only) measures a trace's thickness; when given, a chain
    breaks at a thickness step. A curved wall does not change thickness half way round,
    so a step means two walls met -- chaining across it would fit one arc through both.
    Omitted, the chain is geometric only, which is the pre-T3 behaviour.

    A chain qualifies when every intermediate junction is a degree-2 junction
    whose directed turn (in the chain's traversal direction) is in the band
    [collinear_merge_angle_deg, arc_max_turn_deg] and all turns share the same
    sign (same bending direction; no S-curves).  Requires ≥ 3 member traces so
    the Kåsa fit is over-determined.
    """
    incident: Dict[int, List[WallTrace]] = {}
    for t in traces:
        incident.setdefault(t.start_junction_id, []).append(t)
        incident.setdefault(t.end_junction_id, []).append(t)

    def _turn(prev_t: WallTrace, jid: int, next_t: WallTrace) -> Optional[float]:
        """Signed turn (degrees) at jid when arriving via prev_t and leaving via next_t."""
        if jid not in jmap:
            return None
        prev_jid = other_end(prev_t, jid)
        next_jid = other_end(next_t, jid)
        if prev_jid not in jmap or next_jid not in jmap:
            return None
        return math.degrees(signed_turn_rad(
            jmap[prev_jid].position, jmap[jid].position, jmap[next_jid].position,
        ))

    def _extend(
        prev_t: WallTrace, cur_jid: int, sign: Optional[float], seen: set,
    ) -> Tuple[List[WallTrace], Optional[float]]:
        """Walk greedily from cur_jid (arrived via prev_t); return (chain, sign).

        `seen` carries the trace ids already on this chain. Without it a CLOSED ring -- every
        junction degree-2, every turn same-signed and inside the arc band, i.e. a circle --
        satisfies every continue-condition forever and this loop never exits. Real drawings
        are full of them: round columns, spiral stairs, curved walls. `trace_polylines` guards
        the same topology one level down (polylines.py, 'Closed loops with no node pixel').
        """
        result: List[WallTrace] = []
        pt, jid, s = prev_t, cur_jid, sign
        while True:
            ts_here = incident.get(jid, [])
            if len(ts_here) != 2:
                break
            next_t = ts_here[0] if ts_here[1].id == pt.id else ts_here[1]
            if next_t.id == pt.id:
                break
            if next_t.id in seen:
                break       # back to a trace already on this chain: one lap is the whole ring
            if thick is not None and not thickness_compatible(thick(pt), thick(next_t), config):
                break       # T3: a thickness step mid-curve is two walls, not one arc
            turn = _turn(pt, jid, next_t)
            if turn is None:
                break
            abs_t = abs(turn)
            if abs_t < config.collinear_merge_angle_deg or abs_t > config.arc_max_turn_deg:
                break
            t_sign = 1.0 if turn > 0 else -1.0
            if s is None:
                s = t_sign
            elif t_sign != s:
                break
            seen.add(next_t.id)
            result.append(next_t)
            pt, jid = next_t, other_end(next_t, jid)
        return result, s

    in_chain: set = set()
    chains: List[List[WallTrace]] = []

    for start_t in traces:
        if start_t.id in in_chain:
            continue
        # One `seen` for BOTH directions, seeded with the start: on a ring the forward walk
        # consumes the loop and the backward walk must not go round it again.
        seen = {start_t.id}
        fwd, fwd_sign = _extend(start_t, start_t.end_junction_id, None, seen)
        # Backward traversal sees the same junctions from the opposite direction,
        # so the effective turn sign is negated.
        bwd_sign = -fwd_sign if fwd_sign is not None else None
        bwd, _ = _extend(start_t, start_t.start_junction_id, bwd_sign, seen)
        chain = list(reversed(bwd)) + [start_t] + fwd
        if len(chain) < 3:
            continue
        if any(c.id in in_chain for c in chain):
            continue
        for c in chain:
            in_chain.add(c.id)
        chains.append(chain)

    return chains


def _walk_chain(chain: List[WallTrace]) -> List[int]:
    """Return the ordered junction-ID sequence along the chain.

    chain[0]..chain[-1] are WallTraces; the sequence has len(chain)+1 elements:
    the first and last are endpoint junction IDs, the middle ones are interior.
    Requires len(chain) >= 2.
    """
    t0, t1 = chain[0], chain[1]
    # Start at the end of t0 that is NOT shared with t1
    if t0.end_junction_id in (t1.start_junction_id, t1.end_junction_id):
        jids = [t0.start_junction_id, t0.end_junction_id]
    else:
        jids = [t0.end_junction_id, t0.start_junction_id]
    for t in chain[1:]:
        jids.append(other_end(t, jids[-1]))
    return jids


def _net_turn_sign(points: List[Point]) -> float:
    """Net bending direction of a vertex sequence: +1 (CCW) or -1 (CW in image +y-down).

    Taken from the POINTS rather than from a junction sequence, because a curve that the
    tracer kept whole has its shape in its own vertices and only two junctions to its name.
    """
    total = 0.0
    for k in range(1, len(points) - 1):
        total += signed_turn_rad(points[k - 1], points[k], points[k + 1])
    return 1.0 if total >= 0.0 else -1.0


# Below this many vertices `fit_two_lines` abstains: each side of the corner needs three
# points to be over-determined, and with two the line fits exactly and no circle can ever
# beat it. Measured on L101, that is nearly every curve there is — of 125 curved vertex
# sequences, 107 have four vertices and only 3 have six — so requiring it here would reject
# the real curves along with the false ones. It is NOT required; what replaces it is the
# sagitta test in `extract_arcs`, which asks the same question physically rather than
# statistically: a curve must bow further off its chord than the wall is thick. On the same
# 125, the sagitta test admits 13 and the geometric gates cut that to 8, while rejecting all
# 49 of the false arcs an unguarded version produced (they bow a median 0.42 of a thickness).
_TWO_LINE_MIN_VERTICES = 6
# Below this a turn carries no direction: it is two collinear segments, and letting it vote
# on which way the run bends would make sign-consistency a coin toss on a straight wall.
_TURN_NEUTRAL_DEG = 0.5


def curved_window(pts: List[Point], config: RuntimeConfig) -> Optional[Tuple[int, int]]:
    """The longest stretch of vertices that turns steadily one way — a curve inside a run.

    Returns `(i, j)` such that `pts[i:j]` are the curve's vertices, or None.

    A curved wall is rarely a whole run. It starts where a straight wall stops and ends where
    another begins, and with the tracer no longer cutting at junctions those three pieces
    arrive as ONE run — so a test that asks whether the whole run is a curve finds almost
    nothing. Measured on L101: 125 runs contain a curved stretch and exactly one of them is
    curved end to end.

    This is not the no-cut rule being bent. A straight wall and the curve it runs into are
    two wall elements, which is what the taxonomy already says about a corner; the rule is
    that a wall is never cut *for a junction, a vertex or a consumer's convenience*.
    """
    if len(pts) < 3:
        return None
    turns = [math.degrees(signed_turn_rad(pts[k - 1], pts[k], pts[k + 1]))
             for k in range(1, len(pts) - 1)]
    best: Optional[Tuple[int, int]] = None
    best_n = 0
    i = 0
    while i < len(turns):
        mag = abs(turns[i])
        if mag > config.arc_max_turn_deg or mag < _TURN_NEUTRAL_DEG:
            i += 1
            continue
        sign = turns[i] > 0
        j = i
        while (j < len(turns) and abs(turns[j]) <= config.arc_max_turn_deg
               and abs(turns[j]) >= _TURN_NEUTRAL_DEG and (turns[j] > 0) == sign):
            j += 1
        if j - i > best_n:
            best_n, best = j - i, (i, j + 2)  # turn k is at vertex k+1
        i = max(j, i + 1)
    if best is None:
        return None
    lo, hi = _trim_straight_ends(pts, *best)
    if hi - lo < max(3, config.arc_min_vertices):
        return None
    total = sum(abs(t) for t in turns[lo:hi - 1])
    return (lo, hi) if total >= config.arc_min_sweep_deg else None


# A straight wall meeting a curve does so almost tangentially, so the turn at the handover is
# small enough to sit inside the arc band and the window swallows the straight segment whole.
# Its LENGTH gives it away: Douglas-Peucker samples an arc at roughly constant chord (constant
# curvature, constant deviation), while the straight wall arrives as one long chord — 320 px
# against the curve's 50 in the fixture, which pushed the circle's residual to 10 px.
_STRAIGHT_CHORD_MULT = 2.5


def _trim_straight_ends(pts: List[Point], lo: int, hi: int) -> Tuple[int, int]:
    """Shrink a window whose first or last chord is far longer than the rest."""
    while hi - lo >= 4:
        segs = [math.dist(pts[k], pts[k + 1]) for k in range(lo, hi - 1)]
        inner = sorted(segs[1:-1]) or sorted(segs)
        med = inner[len(inner) // 2]
        if med <= 0.0:
            break
        if segs[0] > _STRAIGHT_CHORD_MULT * med:
            lo += 1
        elif segs[-1] > _STRAIGHT_CHORD_MULT * med:
            hi -= 1
        else:
            break
    return lo, hi


def _run_is_arc_shaped(t: WallTrace, config: RuntimeConfig) -> bool:
    """Does this run curve from end to end? (A curve inside it is `curved_window`'s job.)"""
    if t.kind == "arc":
        return False
    win = curved_window(t.centerline, config)
    return win == (0, len(t.centerline))


def fit_circle_kasa(points: List[Point]) -> Tuple[float, float, float, float]:
    """Kåsa least-squares circle fit.

    Solves x² + y² + Ax + By + C = 0 via numpy lstsq.
    Returns (cx, cy, radius, rms_residual_px).
    On degenerate (near-collinear) input returns radius 1e9 and residual 1e6.
    """
    n = len(points)
    A = np.empty((n, 3))
    b = np.empty(n)
    for i, (x, y) in enumerate(points):
        A[i, 0] = x;  A[i, 1] = y;  A[i, 2] = 1.0
        b[i] = -(x * x + y * y)
    sol, _, _, _ = np.linalg.lstsq(A, b, rcond=None)
    cx = -sol[0] / 2.0
    cy = -sol[1] / 2.0
    rr = cx * cx + cy * cy - sol[2]
    if rr < 0.0:
        return cx, cy, 1e9, 1e6
    r = math.sqrt(rr)
    rms = math.sqrt(
        sum((math.hypot(x - cx, y - cy) - r) ** 2 for x, y in points) / n
    )
    return cx, cy, r, rms


def _arc_stays_on_wall(
    probe: WallTrace,
    chain: List[WallTrace],
    thick: Callable[[WallTrace], float],
    thick_min: Callable[[WallTrace], float],
    config: RuntimeConfig,
) -> bool:
    """Does the fitted arc lie on the wall, or does it leave it?

    `thick` measures the median wall thickness along a centerline from the distance
    transform, so a curve running off the wall reads thin. Comparing the fitted arc's own
    measurement against the chain members' is the physical version of the question the
    geometric gates can only approximate: is there actually a wall along this curve?
    """
    # The MINIMUM along the arc, not the median: an arc that leaves the wall for a tenth of
    # its length still has a healthy median. Only the minimum sees the gap.
    #
    # Measured on the arc's BODY, with its two end vertices dropped. Those ends are the
    # curve's junctions, and the sampled centerline carries them verbatim so the arc still
    # meets the walls either side of it. But the solve moves a junction — one shared with an
    # axis-constrained straight wall takes that wall's exact coordinate — and a junction
    # nudged off the circle can sit outside the wall band entirely. On the quarter-circle
    # fixture it lands 9 px out on a 290 px arc, `thick_min` reads 0.00 there, and a curve
    # sitting squarely on the wall for its whole length is rejected for leaving it. A
    # junction is a statement about the graph, not evidence about the curve.
    body = probe
    if len(probe.centerline) >= 5:
        body = replace(probe, centerline=list(probe.centerline[1:-1]))
    arc_th = thick_min(body)
    if arc_th <= 0.0:
        return False
    member_th = sorted(thick(t) for t in chain)
    med = member_th[len(member_th) // 2]
    if med <= 0.0:
        return True                       # nothing to compare against; let the other gates rule
    return arc_th / med >= config.arc_on_wall_min_frac


def fit_two_lines(points: List[Point]) -> float:
    """RMS residual of the best two-straight-segments fit, split at the sharpest vertex.

    This is the hypothesis a circle has to beat. Two segments joined at a corner have FOUR
    free parameters against a circle's three, so on genuinely straight data the two-line
    model always fits at least as well — which is exactly why the comparison is decisive
    and why an absolute residual gate is not. `arc_max_residual_px` does not scale with run
    length: a long chain fitted by a huge circle can sit inside 1.5 px RMS while being two
    straight walls that meet. The ratio test cannot be passed that way, because as the data
    approaches two straight lines this residual approaches zero.

    Returns `inf` when the points cannot be split into two OVER-DETERMINED sides, so the
    caller's ratio test abstains and the decision falls to the other gates. That abstention
    is essential, not a convenience: two points define a line exactly, so a short chain
    split into 2+2 gives a residual of exactly zero and no circle could ever beat it. The
    test would then reject every minimal chain — including real rounded corners — for a
    reason that is arithmetic rather than geometric. Each side therefore needs at least
    three points, so the two-line model is fitted rather than interpolated, which means
    this test only speaks for chains of six vertices or more. Below that, the turn
    uniformity check does the discriminating: two straight walls meeting put one large turn
    among near-zero ones, whatever the chain length.
    """
    n = len(points)
    if n < 6:
        return math.inf
    P = np.asarray(points, dtype=float)

    # Split at the sharpest turn — where a corner would be if this were two walls.
    best_k, best_turn = -1, -1.0
    for k in range(1, n - 1):
        turn = abs(signed_turn_rad(points[k - 1], points[k], points[k + 1]))
        if turn > best_turn:
            best_turn, best_k = turn, k
    if best_k < 2 or best_k > n - 4:
        return math.inf   # a side with fewer than 3 points is interpolated, not fitted

    def _perp_residuals(block: np.ndarray) -> np.ndarray:
        # Total-least-squares line: the smallest right-singular vector is the normal.
        c = block.mean(axis=0)
        _, _, vt = np.linalg.svd(block - c, full_matrices=False)
        normal = vt[-1]
        return (block - c) @ normal

    a = _perp_residuals(P[: best_k + 1])
    b = _perp_residuals(P[best_k + 1:])
    return float(math.sqrt((np.sum(a ** 2) + np.sum(b ** 2)) / n))


def arc_gate(
    points: List[Point],
    rms: float,
    config: RuntimeConfig,
) -> Tuple[bool, str]:
    """Is this chain a curved wall, or two straight walls that meet? (decision D9)

    Returns (accepted, reason). The reason is recorded for the inspection output so a
    rejected curve can be argued with rather than guessed at.
    """
    n = len(points)
    if n < config.arc_min_vertices:
        return False, "too_few_vertices"

    turns = [abs(math.degrees(signed_turn_rad(points[k - 1], points[k], points[k + 1])))
             for k in range(1, n - 1)]
    if turns:
        med = sorted(turns)[len(turns) // 2]
        # A curve turns a little at every vertex. A corner disguised as a curve puts most
        # of its sweep into ONE turn, so the spread gives it away.
        if med > 1e-9 and max(turns) > config.arc_turn_uniformity * med:
            return False, "turn_concentrated_in_one_vertex"

    lines_rms = fit_two_lines(points)
    if rms > config.arc_vs_lines_ratio * lines_rms:
        return False, "two_straight_walls_fit_better"
    return True, ""


def _refit_off_the_junctions(
    pts: List[Point], cx: float, cy: float, r: float, rms: float, config: RuntimeConfig,
) -> Tuple[float, float, float, float]:
    """Re-fit the circle without the two end vertices, and keep it if it is better.

    A candidate's first and last vertices are its JUNCTIONS, and the component solve moves
    junctions: a junction an arc shares with an axis-constrained straight wall is given that
    wall's exact coordinate, which is right for the graph and wrong for a circle. The interior
    vertices are traced geometry that no junction speaks for, so they are the part that
    actually carries the radius.

    Measured on the quarter-circle fixture, with the run fit enabled: the shared junction sits
    9 px off a 290 px arc, and fitting through it reads the circle back as r = 318 with an RMS
    of 1.64 — over `arc_max_residual_px` — so a real curve was rejected. Dropping the two ends
    returns the radius and the arc is accepted.

    Only the CIRCLE comes from the interior. The span, the sweep and `arc_gate` still use
    every vertex, so this cannot turn a shorter curve into a longer one.
    """
    if len(pts) < config.arc_min_vertices + 2:
        return cx, cy, r, rms
    icx, icy, ir, irms = fit_circle_kasa(pts[1:-1])
    return (icx, icy, ir, irms) if irms < rms else (cx, cy, r, rms)


def extract_arcs(
    traces: List[WallTrace],
    jmap: Dict[int, JunctionPoint],
    config: RuntimeConfig,
    *,
    thick: Optional[Callable[[WallTrace], float]] = None,
    thick_min: Optional[Callable[[WallTrace], float]] = None,
    report: Optional[Dict[str, int]] = None,
) -> Tuple[List[WallTrace], Dict[int, JunctionPoint]]:
    """Fit arc chains; replace accepted ones with arc-kind WallTraces.

    `report`, when given, is filled with the per-reason rejection counts. Library code here
    stays silent; the caller decides whether to print them.

    Rejected chains are left unchanged.  Each accepted chain becomes ONE
    WallTrace with kind="arc", a densely-sampled arc centerline (~every 4°),
    and the four arc geometry fields.  Interior junctions are removed; endpoint
    junctions are kept so connectivity to adjacent straight walls is preserved.
    The new trace inherits the id of the chain's first member trace.
    """
    chains = find_arc_chains(traces, jmap, config, thick=thick)
    chained = {t.id for chain in chains for t in chain}

    # Two kinds of candidate, sharing every gate below:
    #   * a CHAIN of traces — a curve the tracer had to interrupt, at a T part-way round;
    #   * a single RUN whose own vertices turn like a curve, which is what a curved wall now
    #     looks like most of the time, since the tracer stopped cutting at junctions.
    # (points, member traces, junction sequence, span). `span` is None when the candidate is
    # a whole run or a chain, and (lo, hi) when the curve is only PART of one run — the
    # straight remainder is then kept as its own trace rather than swallowed by the arc.
    candidates: List[Tuple[List[Point], List[WallTrace], List[int],
                           Optional[Tuple[int, int]]]] = []
    for chain in chains:
        jid_seq = _walk_chain(chain)
        pts = [jmap[j].position for j in jid_seq if j in jmap]
        if len(pts) >= 4:
            candidates.append((pts, chain, jid_seq, None))
    for t in traces:
        if t.id in chained or t.kind == "arc":
            continue
        pts = list(t.centerline)
        win = curved_window(pts, config)
        if win is None:
            continue
        whole = win == (0, len(pts))
        # A curve that is only PART of the run is skipped when the run carries an opening
        # span: splitting would have to re-parameterise it, and a bridged run that also curves
        # is too rare to be worth the risk of getting that wrong silently.
        if not whole and t.openings:
            continue
        candidates.append((pts[win[0]:win[1]], [t],
                           [t.start_junction_id, t.end_junction_id],
                           None if whole else win))
    if not candidates:
        return traces, jmap

    to_remove: set = set()
    to_add: List[WallTrace] = []
    jids_to_remove: set = set()
    rejects: Dict[str, int] = report if report is not None else {}
    next_jid = (max(jmap) + 1) if jmap else 0
    next_tid = [max((t.id for t in traces), default=0)]

    for pts, chain, jid_seq, span in candidates:

        cx, cy, r, rms = fit_circle_kasa(pts)
        if rms > config.arc_max_residual_px:
            cx, cy, r, rms = _refit_off_the_junctions(pts, cx, cy, r, rms, config)
        if rms > config.arc_max_residual_px:
            rejects["residual"] = rejects.get("residual", 0) + 1
            continue
        if r > config.arc_max_radius_px:
            rejects["radius"] = rejects.get("radius", 0) + 1
            continue
        ok, why = arc_gate(pts, rms, config)
        if not ok:
            rejects[why] = rejects.get(why, 0) + 1
            continue

        # Arc start/end angles from endpoint positions
        theta0 = math.atan2(pts[0][1] - cy, pts[0][0] - cx)
        theta1 = math.atan2(pts[-1][1] - cy, pts[-1][0] - cx)

        # Signed sweep consistent with the chain's bending direction.
        # atan2 outputs are in (-π, π], so theta1-theta0 is in (-2π, 2π);
        # at most one adjustment is ever needed.
        # Positive net turn → CCW (standard math); angle increases.
        # Negative net turn → CW in image (+y down); angle decreases.
        sweep = theta1 - theta0
        net_sign = _net_turn_sign(pts)
        if net_sign > 0 and sweep < 0:
            sweep += 2.0 * math.pi
        elif net_sign <= 0 and sweep > 0:
            sweep -= 2.0 * math.pi

        sweep_deg = math.degrees(sweep)
        if abs(sweep_deg) < config.arc_min_sweep_deg:
            rejects["sweep"] = rejects.get("sweep", 0) + 1
            continue

        host = chain[0]
        if span is None:
            start_jid, end_jid = jid_seq[0], jid_seq[-1]
        else:
            # The curve starts and ends inside the run, so it needs junctions of its own
            # where the straight parts hand over. A run's existing end is reused where the
            # curve reaches it.
            lo, hi = span
            if lo == 0:
                start_jid = host.start_junction_id
            else:
                start_jid = next_jid
                next_jid += 1
            if hi == len(host.centerline):
                end_jid = host.end_junction_id
            else:
                end_jid = next_jid
                next_jid += 1

        # Sample arc centerline ~every 4°
        n_pts = max(3, int(abs(sweep_deg) / 4.0) + 1)
        arc_cl: List[Point] = []
        for k in range(n_pts):
            frac = k / (n_pts - 1)
            ang = theta0 + frac * sweep
            arc_cl.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        # Clamp endpoints to exact junction positions so seams are seamless. For a curve
        # inside a run the seam is the run's own vertex, which is where the straight part
        # will end.
        arc_cl[0] = jmap[start_jid].position if start_jid in jmap else pts[0]
        arc_cl[-1] = jmap[end_jid].position if end_jid in jmap else pts[-1]

        # The decisive test, and the only one that consults the mask: a fitted arc must
        # STAY ON THE WALL for its whole length. Two straight walls meeting at a shallow
        # dog-leg satisfy every geometric gate — the circle fits their vertices, the turns
        # look uniform, and with few vertices the two-line hypothesis cannot be evaluated —
        # but the arc then bows off the corner into empty space. Measured on L101: the two
        # genuine curves score min/median thickness 0.80 and 0.63 along the fitted arc,
        # while the false one scores 0.00, i.e. it has no wall under it at all for more
        # than a tenth of its length.
        # A curve has to bow further off its chord than the wall is thick. Below that the arc
        # fits inside the wall body and is indistinguishable from a straight wall the skeleton
        # drifted across -- which is what every survivor of the other gates turned out to be.
        if thick is not None:
            sagitta = r * (1.0 - math.cos(abs(sweep) / 2.0))
            members_thick = sorted(thick(m) for m in chain)
            med_thick = members_thick[len(members_thick) // 2] if members_thick else 0.0
            if med_thick > 0.0 and sagitta < config.arc_min_sagitta_thickness_mult * med_thick:
                rejects["too_flat"] = rejects.get("too_flat", 0) + 1
                continue

        if thick is not None:
            probe = WallTrace(
                id=-1, centerline=arc_cl, thickness_px=0.0, length_px=0.0,
                orientation_deg=0.0, is_orthogonal=False,
                start_junction_id=start_jid, end_junction_id=end_jid,
            )
            on_wall = _arc_stays_on_wall(probe, chain, thick, thick_min or thick, config)
            if not on_wall:
                rejects["arc_leaves_the_wall"] = rejects.get("arc_leaves_the_wall", 0) + 1
                continue

        arc_trace = WallTrace(
            id=chain[0].id,
            centerline=arc_cl,
            thickness_px=0.0,  # filled by compute_thickness
            length_px=r * abs(sweep),
            orientation_deg=segment_angle_mod180((arc_cl[0], arc_cl[-1])),
            is_orthogonal=False,
            start_junction_id=start_jid,
            end_junction_id=end_jid,
            kind="arc",
            arc_center=(cx, cy),
            arc_radius=r,
            arc_start_deg=math.degrees(theta0),
            arc_end_deg=math.degrees(theta0) + sweep_deg,
            # `run_id` is deliberately NOT inherited: the rejoin pass merges pieces that
            # share one, and an arc plus the straight remainder it was carved out of share a
            # run by construction. `extract_arcs` runs after the fixpoint so nothing would
            # see it today, but a reordering would silently undo the carve.
            traced_orientation_deg=segment_angle_mod180((arc_cl[0], arc_cl[-1])),
        )

        for t in chain:
            to_remove.add(t.id)
        to_add.append(arc_trace)
        if span is None:
            jids_to_remove.update(jid_seq[1:-1])
        else:
            lo, hi = span
            cl = host.centerline
            for jid, pos in ((start_jid, arc_cl[0]), (end_jid, arc_cl[-1])):
                if jid not in jmap:
                    jmap[jid] = JunctionPoint(id=jid, position=pos, kind="L", degree=2,
                                              member_trace_ids=[])
            # Whatever of the run lies outside the curve stays a wall in its own right.
            for a, b, ja, jb in ((0, lo + 1, host.start_junction_id, start_jid),
                                 (hi - 1, len(cl), end_jid, host.end_junction_id)):
                piece = cl[a:b]
                if len(piece) < 2 or ja == jb:
                    continue
                piece = [jmap[ja].position, *piece[1:-1], jmap[jb].position]
                next_tid[0] += 1
                to_add.append(WallTrace(
                    id=next_tid[0], centerline=piece,
                    thickness_px=host.thickness_px, length_px=0.0,
                    orientation_deg=segment_angle_mod180((piece[0], piece[-1])),
                    is_orthogonal=False, start_junction_id=ja, end_junction_id=jb,
                    run_id=host.run_id, curved_run=host.curved_run,
                    traced_orientation_deg=segment_angle_mod180((piece[0], piece[-1])),
                ))

    for jid in jids_to_remove:
        jmap.pop(jid, None)

    return [t for t in traces if t.id not in to_remove] + to_add, jmap
