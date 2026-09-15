"""Circle-fit math for curved-wall detection.

Ported from wall-detector's wall_runtime/vectorize/arcs.py — the pure numerical
core (`fit_circle_kasa`, `fit_two_lines`, `arc_gate`) that decides whether a
traced run is a genuine curve or two straight walls meeting at a corner. The
graph-coupled post-weld chain logic (`extract_arcs`/`find_arc_chains`) is NOT
ported: v5 fits arcs per-run in `fitting.py` and reassembles them in
`arc_traces.py`, keeping curves out of the straight-wall regularizer entirely.
"""
from __future__ import annotations

import math
from typing import List, Tuple

import numpy as np

from backend.services.walls.config import WallConfig
from backend.services.walls.geometry import signed_turn_rad
from backend.services.walls.types import Point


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
        A[i, 0] = x
        A[i, 1] = y
        A[i, 2] = 1.0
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


def fit_two_lines(points: List[Point]) -> float:
    """RMS residual of the best two-straight-segments fit, split at the sharpest vertex.

    This is the hypothesis a circle has to beat. Two segments joined at a corner have FOUR
    free parameters against a circle's three, so on genuinely straight data the two-line
    model always fits at least as well — which is why the ratio comparison is decisive and
    an absolute residual gate is not (`arc_max_residual_px` does not scale with run length).

    Returns `inf` when the points cannot be split into two OVER-DETERMINED sides (each side
    needs ≥3 points), so the caller's ratio test abstains rather than reject every minimal
    chain for an arithmetic reason. Below six vertices the turn-uniformity check discriminates.
    """
    n = len(points)
    if n < 6:
        return math.inf
    P = np.asarray(points, dtype=float)

    best_k, best_turn = -1, -1.0
    for k in range(1, n - 1):
        turn = abs(signed_turn_rad(points[k - 1], points[k], points[k + 1]))
        if turn > best_turn:
            best_turn, best_k = turn, k
    if best_k < 2 or best_k > n - 4:
        return math.inf  # a side with fewer than 3 points is interpolated, not fitted

    def _perp_residuals(block: np.ndarray) -> np.ndarray:
        # Total-least-squares line: the smallest right-singular vector is the normal.
        c = block.mean(axis=0)
        _, _, vt = np.linalg.svd(block - c, full_matrices=False)
        normal = vt[-1]
        return (block - c) @ normal

    a = _perp_residuals(P[: best_k + 1])
    b = _perp_residuals(P[best_k + 1:])
    return float(math.sqrt((np.sum(a ** 2) + np.sum(b ** 2)) / n))


def arc_gate(points: List[Point], rms: float, config: WallConfig) -> Tuple[bool, str]:
    """Is this chain a curved wall, or two straight walls that meet?

    Returns (accepted, reason). The reason is recorded so a rejected curve can be
    argued with rather than guessed at.
    """
    n = len(points)
    if n < config.arc_min_vertices:
        return False, "too_few_vertices"

    turns = [abs(math.degrees(signed_turn_rad(points[k - 1], points[k], points[k + 1])))
             for k in range(1, n - 1)]
    if turns:
        med = sorted(turns)[len(turns) // 2]
        # A curve turns a little at every vertex; a corner disguised as a curve puts most
        # of its sweep into ONE turn, so the spread gives it away.
        if med > 1e-9 and max(turns) > config.arc_turn_uniformity * med:
            return False, "turn_concentrated_in_one_vertex"

    lines_rms = fit_two_lines(points)
    if rms > config.arc_vs_lines_ratio * lines_rms:
        return False, "two_straight_walls_fit_better"
    return True, ""
