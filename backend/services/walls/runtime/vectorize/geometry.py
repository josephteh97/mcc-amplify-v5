"""Small shared geometry helpers for segments (single source of truth for angles).

Centralizing the segment-angle math here keeps the orthogonality logic identical everywhere
it is needed (vectorization, regularization, and the pipeline's `is_orthogonal` flag).
"""

from __future__ import annotations

import math
from typing import Protocol, Tuple

Point = Tuple[float, float]
Segment = Tuple[Point, Point]


class _HasJunctionIds(Protocol):
    start_junction_id: int
    end_junction_id: int


def segment_angle_mod180(seg: Segment) -> float:
    """Direction of a 2-point segment in degrees, folded to [0, 180). 0 == horizontal."""
    (x0, y0), (x1, y1) = seg
    return math.degrees(math.atan2(y1 - y0, x1 - x0)) % 180.0


def is_near_horizontal(seg: Segment, tol_deg: float) -> bool:
    a = segment_angle_mod180(seg)
    return min(a, 180.0 - a) <= tol_deg


def is_near_vertical(seg: Segment, tol_deg: float) -> bool:
    return abs(segment_angle_mod180(seg) - 90.0) <= tol_deg


def is_orthogonal(seg: Segment, tol_deg: float) -> bool:
    return is_near_horizontal(seg, tol_deg) or is_near_vertical(seg, tol_deg)


def other_end(t: _HasJunctionIds, jid: int) -> int:
    """Junction at the far end of t (the end that is not jid)."""
    return t.end_junction_id if t.start_junction_id == jid else t.start_junction_id


def signed_turn_rad(p1: Point, pj: Point, p2: Point) -> float:
    """Signed turn in radians at pj when arriving from p1 and leaving to p2."""
    dx_in  = pj[0] - p1[0];  dy_in  = pj[1] - p1[1]
    dx_out = p2[0] - pj[0];  dy_out = p2[1] - pj[1]
    return math.atan2(dx_in * dy_out - dy_in * dx_out,
                      dx_in * dx_out + dy_in * dy_out)


def line_intersection(a0: Point, a1: Point, b0: Point, b1: Point):
    """Intersection of infinite lines a0-a1 and b0-b1; None when near-parallel."""
    d1 = (a1[0] - a0[0], a1[1] - a0[1])
    d2 = (b1[0] - b0[0], b1[1] - b0[1])
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 1e-9:
        return None
    t = ((b0[0] - a0[0]) * d2[1] - (b0[1] - a0[1]) * d2[0]) / den
    return (a0[0] + t * d1[0], a0[1] + t * d1[1])


def nearest_on_polyline(pts, p: Point):
    """(perp distance, segment index, position along that segment, foot, arc-length, total).

    Shared rather than private to `graph_regularize` because the taxonomy asks the same
    question of every junction — where along this run does it sit, and which way does the
    run leave from there — and `graph_regularize` imports the taxonomy, not the reverse.
    """
    best = (float("inf"), 0, 0.0, pts[0], 0.0)
    walked = 0.0
    total = 0.0
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        vx, vy = b[0] - a[0], b[1] - a[1]
        L2 = vx * vx + vy * vy
        seg = L2 ** 0.5
        if L2 > 0.0:
            u = max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / L2))
            f = (a[0] + vx * u, a[1] + vy * u)
            d = math.hypot(p[0] - f[0], p[1] - f[1])
            if d < best[0]:
                best = (d, i, u, f, walked + u * seg)
        walked += seg
        total += seg
    return (*best, total)


def angle_between_deg(a_deg: float, b_deg: float) -> float:
    """Unsigned angle between two directions in degrees, folded to [0, 180]."""
    d = abs(a_deg - b_deg) % 360.0
    return d if d <= 180.0 else 360.0 - d
