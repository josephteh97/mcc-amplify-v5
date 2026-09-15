"""Fit a traced run into lines and arcs, instead of simplifying it into vertices.

`to_run_segments` reaches for Douglas-Peucker, which is a *tolerance* filter: it keeps
whichever vertex is farthest from the chord, whether or not the wall bends there. So the
skeleton's jitter survives into the artifact and a straight wall arrives as a polyline that
bows. Measured on the T3 sheet, over the 396 traced runs longer than 200 px:

    skeleton wander off its own best-fit line      max p50 4.0 px, p90 55.6 px
    ...on the 159 that ARE straight walls, MEAN    0.32 px
    vertices Douglas-Peucker keeps on those        p50 2, p90 6   (2 would do)

The wall is straight. The skeleton is not, and DP preserves the difference.

What this module does instead is a *model* fit, which is the same statement the taxonomy
already makes about walls:

    a run is a sequence of stretches, each one a straight line or a circular arc;
    where neither fits, that is a corner.

Each stretch is emitted as its FIT — not as the skeleton pixels it was fitted to — and the
joint between two stretches is where their two fits actually intersect, which is what makes a
corner crisp rather than a rounded-off cluster of samples. On the same sheet, 89% of the runs
that are genuinely straight walls come back as exactly one straight line.

Nothing here invents a threshold. The line tolerance is `polyline_simplify_eps`, and every arc
gate is the one `arcs.py` already applies (`arc_max_residual_px`, `arc_min_sweep_deg`,
`arc_max_radius_px`, and the sagitta-against-thickness test that stops a straight wall with a
wobble being sold as a curve).
"""

from __future__ import annotations

import math
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.vectorize.arcs import fit_circle_kasa
from backend.services.walls.runtime.vectorize.geometry import Point, Segment

ThickAt = Callable[[float, float], float]

# A stretch shorter than this many samples cannot say anything about direction, so the
# greedy growth below always takes at least this many before it starts testing.
_MIN_SPAN = 4


def _tls_line(P: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Total-least-squares line through P (N,2) -> (centroid, unit direction, |residuals|).

    Perpendicular distance, not vertical: ordinary least squares cannot fit a vertical wall,
    and half the walls on any plan are vertical.
    """
    c = P.mean(axis=0)
    d = P - c
    u = np.linalg.svd(d, full_matrices=False)[2][0]
    n = np.array([-u[1], u[0]])
    return c, u, np.abs(d @ n)


def _unit(v: np.ndarray) -> np.ndarray:
    n = math.hypot(float(v[0]), float(v[1]))
    return np.array([1.0, 0.0]) if n < 1e-12 else np.asarray(v, float) / n


def _grow(last: int, i: int, ok: Callable[[int, int], bool], min_span: int) -> int:
    """Largest j in (i, last] with ok(i, j). Exponential probe, then bisect.

    O(log n) fits rather than one per sample: a full-plan sheet has 400k skeleton pixels and
    growing one sample at a time made this the slowest stage by an order of magnitude.
    """
    j = min(i + min_span, last)
    if j <= i or not ok(i, j):
        return j
    best, step = j, max(min_span, 2)
    while best < last:
        cand = min(best + step, last)
        if ok(i, cand):
            best, step = cand, step * 2
            continue
        lo, hi = best, cand
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if ok(i, mid):
                lo = mid
            else:
                hi = mid
        return lo
    return best


def _arc_spec(P: np.ndarray, i: int, j: int, config: RuntimeConfig,
              thick_at: Optional[ThickAt]) -> Optional[dict]:
    """An accepted arc over P[i:j+1], or None if it fails a gate `arcs.py` already owns."""
    cx, cy, r, rms = fit_circle_kasa([(float(x), float(y)) for x, y in P[i:j + 1]])
    if rms > config.arc_max_residual_px or r > config.arc_max_radius_px or r < 1.0:
        return None
    a = np.unwrap(np.arctan2(P[i:j + 1, 1] - cy, P[i:j + 1, 0] - cx))
    sweep = abs(float(a[-1] - a[0]))
    if math.degrees(sweep) < config.arc_min_sweep_deg:
        return None
    # A curve must bow further off its own chord than the wall is thick; below that the
    # "curve" fits inside the wall body, which is what a straight wall drawn with a wobble
    # looks like. Same test, same constant, as `arcs.arc_gate`.
    if thick_at is not None:
        mid = P[(i + j) // 2]
        t = thick_at(float(mid[0]), float(mid[1]))
        if t > 0 and r * (1.0 - math.cos(sweep / 2.0)) < config.arc_min_sagitta_thickness_mult * t:
            return None
    return {"kind": "arc", "i": i, "j": j, "cx": cx, "cy": cy, "r": r,
            "a0": float(a[0]), "a1": float(a[-1])}


def _merge_collinear_stretches(P: np.ndarray, st: List[dict], config: RuntimeConfig,
                               eps: float) -> List[dict]:
    """One straight wall broken by a single outlier pixel is still one straight wall.

    Growth stops at the first sample that puts the MAX residual over `eps`, so one bad
    skeleton pixel can end a stretch that should have carried on. Two adjacent line stretches
    that point the same way and jointly fit are re-joined here.
    """
    changed = True
    while changed and len(st) > 1:
        changed = False
        for k in range(len(st) - 1):
            a, b = st[k], st[k + 1]
            if a["kind"] != "line" or b["kind"] != "line":
                continue
            dot = abs(float(a["u"] @ b["u"]))
            if math.degrees(math.acos(max(-1.0, min(1.0, dot)))) > config.collinear_merge_angle_deg:
                continue
            c, u, res = _tls_line(P[a["i"]:b["j"] + 1])
            if res.max() > 1.5 * eps:
                continue
            st[k] = {"kind": "line", "i": a["i"], "j": b["j"], "c": c, "u": u}
            del st[k + 1]
            changed = True
            break
    return st


def fit_run(P: np.ndarray, config: RuntimeConfig, eps: Optional[float] = None,
            thick_at: Optional[ThickAt] = None, arcs: bool = True) -> List[dict]:
    """Decompose one traced run (N,2 float array) into fitted line / arc stretches.

    Greedy and one-pass: extend a straight stretch while a total-least-squares line holds
    within `eps`; when the line gives out, try a circle and take the arc only if it reaches
    FURTHER and passes the arc gates. Preferring the line on a tie is Occam, and it matters —
    a circle of large radius fits a straight wall perfectly well, so without that preference
    every wall would be sold as a very flat arc.
    """
    eps = config.polyline_simplify_eps if eps is None else eps
    n = len(P)
    if n < 3:
        c, u, _r = _tls_line(P) if n == 2 else (P[0], np.array([1.0, 0.0]), None)
        return [{"kind": "line", "i": 0, "j": max(n - 1, 0), "c": c, "u": u}]

    def line_ok(i: int, j: int) -> bool:
        return bool(_tls_line(P[i:j + 1])[2].max() <= eps)

    def arc_ok(i: int, j: int) -> bool:
        _cx, _cy, r, rms = fit_circle_kasa([(float(x), float(y)) for x, y in P[i:j + 1]])
        return rms <= config.arc_max_residual_px and r <= config.arc_max_radius_px

    out: List[dict] = []
    i, last = 0, n - 1
    while i < last:
        j_line = _grow(last, i, line_ok, _MIN_SPAN)
        took_arc = False
        if arcs and j_line < last:
            j_arc = _grow(last, i, arc_ok, _MIN_SPAN)
            if j_arc > j_line:
                spec = _arc_spec(P, i, j_arc, config, thick_at)
                if spec is not None:
                    out.append(spec)
                    i = j_arc
                    took_arc = True
        if not took_arc:
            c, u, _res = _tls_line(P[i:j_line + 1])
            out.append({"kind": "line", "i": i, "j": j_line, "c": c, "u": u})
            i = j_line
    return _merge_collinear_stretches(P, out, config, eps)


def _project(st: dict, p: np.ndarray) -> np.ndarray:
    """Point p projected onto a stretch's own fit."""
    if st["kind"] == "line":
        c, u = st["c"], st["u"]
        return c + float((p - c) @ u) * u
    ctr = np.array([st["cx"], st["cy"]])
    return ctr + st["r"] * _unit(p - ctr)


def _tangent(st: dict, p: np.ndarray) -> np.ndarray:
    """Unit direction of travel along a stretch at point p."""
    if st["kind"] == "line":
        return st["u"]
    ctr = np.array([st["cx"], st["cy"]])
    rad = _unit(p - ctr)
    t = np.array([-rad[1], rad[0]])
    return t if (st["a1"] - st["a0"]) > 0 else -t


def _joint(P: np.ndarray, a: dict, b: dict, k: int, eps: float,
           thick_at: Optional[ThickAt]) -> np.ndarray:
    """Where two consecutive stretches meet: the intersection of their two FITS.

    Not the skeleton pixel between them — that pixel is a sample of a rounded-off corner, and
    using it is what leaves a corner looking chamfered. Guarded two ways: near-parallel fits
    would intersect somewhere near infinity, and an intersection further from the samples than
    the wall is thick is not this corner. Both fall back to the mean of the two projections.
    """
    pa, pb = _project(a, P[k]), _project(b, P[k])
    guard = max(4.0 * eps, thick_at(float(P[k][0]), float(P[k][1])) if thick_at else 0.0)
    if a["kind"] == "line" and b["kind"] == "line":
        ua, ub = a["u"], b["u"]
        den = float(ua[0] * ub[1] - ua[1] * ub[0])
        if abs(den) > 1e-3:
            d = b["c"] - a["c"]
            t = float(d[0] * ub[1] - d[1] * ub[0]) / den
            x = a["c"] + t * ua
            if math.hypot(*(x - P[k])) <= guard:
                return x
    # Where a line meets an arc, the joint goes ON THE ARC. A circle is the more constrained
    # shape and its radius is the thing that must survive: averaging the two projections puts
    # the joint a few px off the circle, and `extract_arcs` then refits the whole run through
    # that one bad vertex. Measured on the quarter-circle fixture, averaging moved the joint
    # 9 px off a 290 px circle, which read back as r = 318.8 and failed
    # `arc_max_residual_px`. A line is tangent to the arc it runs into, so this costs the
    # line nothing -- it simply ends at the tangent point.
    if a["kind"] == "arc" and b["kind"] != "arc":
        return pa
    if b["kind"] == "arc" and a["kind"] != "arc":
        return pb
    return (pa + pb) / 2.0


def run_vertices(P: np.ndarray, st: List[dict], config: RuntimeConfig,
                 eps: Optional[float] = None,
                 thick_at: Optional[ThickAt] = None) -> Tuple[List[np.ndarray], List[float]]:
    """Fitted vertices for a whole run, plus the turn (degrees) at each interior joint."""
    eps = config.polyline_simplify_eps if eps is None else eps
    verts = [_project(st[0], P[0])]
    turns: List[float] = []
    for k in range(len(st) - 1):
        a, b = st[k], st[k + 1]
        j = _joint(P, a, b, a["j"], eps, thick_at)
        ta, tb = _tangent(a, j), _tangent(b, j)
        turns.append(math.degrees(math.acos(max(-1.0, min(1.0, float(ta @ tb))))))
        verts.append(j)
    verts.append(_project(st[-1], P[-1]))
    return verts, turns


def _arc_points(st: dict, v0: np.ndarray, v1: np.ndarray, eps: float) -> List[np.ndarray]:
    """The arc between two joints, sampled so no chord bows more than `eps` off it."""
    ctr = np.array([st["cx"], st["cy"]])
    r = st["r"]
    a0 = math.atan2(float(v0[1] - ctr[1]), float(v0[0] - ctr[0]))
    a1 = math.atan2(float(v1[1] - ctr[1]), float(v1[0] - ctr[0]))
    ccw = (st["a1"] - st["a0"]) > 0
    while (a1 - a0) * (1 if ccw else -1) < 0:
        a1 += 2 * math.pi * (1 if ccw else -1)
    step = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - eps / r))) if r > eps else math.pi / 8
    step = max(step, math.radians(2.0))
    n = max(2, int(abs(a1 - a0) / step) + 1)
    return [ctr + r * np.array([math.cos(t), math.sin(t)])
            for t in np.linspace(a0, a1, n + 1)]


def fit_run_segments(
    polylines: Sequence[Sequence[Point]],
    config: RuntimeConfig,
    eps: Optional[float] = None,
    thick_at: Optional[ThickAt] = None,
    arcs: bool = True,
) -> Tuple[List[Segment], List[int], List[bool]]:
    """Drop-in for `to_run_segments`: (segments, run_ids, curved), built from fits.

    A run is broken at a genuine corner — a joint turning by more than `arc_max_turn_deg` —
    which is the same rule, and the same constant, `to_run_segments` uses. Everything
    shallower stays inside the run and is rejoined later by `run_id`.

    It is also broken where the run stops being a line and becomes an arc, or the reverse.
    That is not a cut in the sense the no-cut rule forbids: `extract_arcs` already emits an
    arc as its own trace with `kind == "arc"`, so a curve and the wall it runs out of were
    always going to be two records. Keeping them in one run instead hands `extract_arcs` a
    trace flagged straight (the flag follows the surviving piece, which is the line) and the
    curve is never fitted at all — measured on the quarter-circle fixture, one 596 px trace
    and zero arcs where the stage should give a 309 px wall and one arc.
    """
    eps = config.polyline_simplify_eps if eps is None else eps
    segments: List[Segment] = []
    run_ids: List[int] = []
    curved: List[bool] = []
    run = 0
    for pl in polylines:
        P = np.asarray(pl, dtype=float)
        if len(P) < 2:
            continue
        st = fit_run(P, config, eps=eps, thick_at=thick_at, arcs=arcs)
        verts, turns = run_vertices(P, st, config, eps=eps, thick_at=thick_at)
        run += 1
        for k, s in enumerate(st):
            v0, v1 = np.asarray(verts[k]), np.asarray(verts[k + 1])
            if k > 0 and (turns[k - 1] > config.arc_max_turn_deg
                          or s["kind"] != st[k - 1]["kind"]):
                run += 1
            pts = _arc_points(s, v0, v1, eps) if s["kind"] == "arc" else [v0, v1]
            for a, b in zip(pts[:-1], pts[1:]):
                if math.hypot(float(b[0] - a[0]), float(b[1] - a[1])) < 1e-9:
                    continue
                segments.append(((float(a[0]), float(a[1])), (float(b[0]), float(b[1]))))
                run_ids.append(run)
                curved.append(s["kind"] == "arc")
    return segments, run_ids, curved
