"""Reassemble curved runs into arc WallTraces, welded to the straight-wall graph.

`fitting.fit_run_segments` emits each detected arc as many short chords sharing a
`run_id` and flagged curved. Rather than push those through v5's straight-wall
`graph_regularize` (which would snap/collapse them), the driver routes curved runs
here: each run is refit to a single circle, gated, and emitted as ONE `kind="arc"`
trace with a densely-sampled centerline. Endpoints are welded to the nearest
existing junction so the arc joins its neighbouring straight walls in Revit.

Keeping arcs entirely outside the straight-wall regularizer is deliberate — it is
the smallest change that yields curved walls with zero risk to the straight-wall
path that already works.
"""
from __future__ import annotations

import math
from typing import Dict, List, Sequence, Tuple

import numpy as np

from backend.services.walls.arcs import arc_gate, fit_circle_kasa
from backend.services.walls.config import WallConfig
from backend.services.walls.geometry import segment_angle_mod180
from backend.services.walls.types import JunctionPoint, Point, WallTrace


def split_curved_runs(
    segments: List[Tuple[Point, Point]], run_ids: List[int], curved: List[bool]
) -> Tuple[List[Tuple[Point, Point]], List[Tuple[int, List[Point]]]]:
    """Partition fit_run_segments output into straight segments and curved runs.

    Straight segments feed the normal build+regularize path unchanged. Each curved run
    becomes an ordered point list (consecutive chords rejoined by shared endpoints).
    """
    run_pts: Dict[int, List[Point]] = {}
    run_curved: Dict[int, bool] = {}
    run_order: List[int] = []
    for (a, b), rid, cv in zip(segments, run_ids, curved):
        pts = run_pts.get(rid)
        if pts is None:
            pts = [a]
            run_pts[rid] = pts
            run_order.append(rid)
        pts.append(b)
        run_curved[rid] = run_curved.get(rid, False) or cv

    straight: List[Tuple[Point, Point]] = []
    curved_runs: List[Tuple[int, List[Point]]] = []
    for rid in run_order:
        pts = run_pts[rid]
        if run_curved.get(rid):
            curved_runs.append((rid, pts))
        else:
            straight.extend(zip(pts[:-1], pts[1:]))
    return straight, curved_runs


def _arc_params(pts: Sequence[Point]) -> Tuple[float, float, float, float, float, float]:
    """(cx, cy, r, rms, start_deg, end_deg) for the circle through pts.

    Angles use unwrapped atan2 along the traversal, so end − start carries both the
    sweep magnitude and the bending direction (the sign the wire format needs).
    """
    cx, cy, r, rms = fit_circle_kasa(list(pts))
    ang = np.unwrap([math.atan2(y - cy, x - cx) for x, y in pts])
    return cx, cy, r, rms, math.degrees(float(ang[0])), math.degrees(float(ang[-1]))


def attach_arc_traces(
    traces: List[WallTrace],
    junctions: List[JunctionPoint],
    curved_runs: List[Tuple[int, List[Point]]],
    config: WallConfig,
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Append one arc trace per accepted curved run; weld endpoints into the graph.

    A run that fails `arc_gate` is re-emitted as straight segments so nothing is lost —
    it just returns to being polyline walls. Mutates and returns (traces, junctions).
    """
    if not curved_runs:
        return traces, junctions

    next_tid = (max((t.id for t in traces), default=-1)) + 1
    next_jid = (max((j.id for j in junctions), default=-1)) + 1
    weld = config.junction_weld_radius

    def weld_junction(p: Point) -> int:
        nonlocal next_jid
        for j in junctions:
            if math.hypot(p[0] - j.position[0], p[1] - j.position[1]) <= weld:
                return j.id
        jid = next_jid
        next_jid += 1
        junctions.append(JunctionPoint(id=jid, position=p, kind="endpoint",
                                       degree=1, member_trace_ids=[]))
        return jid

    for _rid, pts in curved_runs:
        if len(pts) < config.arc_min_vertices:
            traces.extend(_straight_fallback(pts, next_tid))
            next_tid += max(0, len(pts) - 1)
            continue
        cx, cy, r, rms, a0, a1 = _arc_params(pts)
        ok, _reason = arc_gate(list(pts), rms, config)
        # A curved structural wall bends over a large radius; a tight near-semicircle is a
        # door swing or a fixture the mask caught, not a wall.
        if r < config.arc_min_radius_px:
            ok = False
        if not ok or r <= 0.0:
            traces.extend(_straight_fallback(pts, next_tid))
            next_tid += max(0, len(pts) - 1)
            continue

        na = weld_junction(pts[0])
        nb = weld_junction(pts[-1])
        length = r * math.radians(abs(a1 - a0))
        trace = WallTrace(
            id=next_tid,
            centerline=[(float(x), float(y)) for x, y in pts],
            thickness_px=0.0,  # filled by compute_thickness
            length_px=length,
            orientation_deg=segment_angle_mod180((pts[0], pts[-1])),
            is_orthogonal=False,
            start_junction_id=na,
            end_junction_id=nb,
            kind="arc",
            arc_center=(cx, cy),
            arc_radius=r,
            arc_start_deg=a0,
            arc_end_deg=a1,
            curved_run=True,
        )
        traces.append(trace)
        for jid in (na, nb):
            jj = next(j for j in junctions if j.id == jid)
            if trace.id not in jj.member_trace_ids:
                jj.member_trace_ids.append(trace.id)
                jj.degree = len(jj.member_trace_ids)
        next_tid += 1

    return traces, junctions


def drop_thin_arcs(
    traces: List[WallTrace], junctions: List[JunctionPoint], min_thickness_px: float
) -> List[WallTrace]:
    """Drop arc traces measured thinner than a wall (the phantom filter, for curves).

    Straight walls get this inside graph_regularize; arcs bypass it, so apply the same
    floor here after compute_thickness. Only a POSITIVE measured thickness under the floor
    is dropped — an unmeasured (0.0) thickness is left alone, as for straight walls.
    Junction member lists lose the dropped ids so degrees stay honest.
    """
    dropped = {t.id for t in traces
               if t.kind == "arc" and 0.0 < t.thickness_px < min_thickness_px}
    if not dropped:
        return traces
    for j in junctions:
        if any(m in dropped for m in j.member_trace_ids):
            j.member_trace_ids = [m for m in j.member_trace_ids if m not in dropped]
            j.degree = len(j.member_trace_ids)
    return [t for t in traces if t.id not in dropped]


def _straight_fallback(pts: Sequence[Point], start_id: int) -> List[WallTrace]:
    """A rejected curve, re-emitted as its polyline chords (no arc, no data lost)."""
    out: List[WallTrace] = []
    for k, (a, b) in enumerate(zip(pts[:-1], pts[1:])):
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        out.append(WallTrace(
            id=start_id + k,
            centerline=[(float(a[0]), float(a[1])), (float(b[0]), float(b[1]))],
            thickness_px=0.0,
            length_px=length,
            orientation_deg=segment_angle_mod180((a, b)),
        ))
    return out
