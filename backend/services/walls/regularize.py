"""Orthogonal regularization against grid axes.

Vendored from wall-detector's wall_runtime/vectorize/regularize.py. In
construction the structural grid *is* the coordinate system, so a wall segment
that is nearly horizontal/vertical is straightened to exactly
horizontal/vertical and, when a grid axis sits within `snap_max_dist`, snapped
onto that axis. Segments that are not near-orthogonal (genuinely diagonal
walls) are left untouched.

Grid axes here are plain pixel coordinates ({"v_lines": [...x...],
"h_lines": [...y...]}); v5's GridDetector x_lines_px / y_lines_px map onto
them directly.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from backend.services.walls.geometry import is_near_horizontal, is_near_vertical
from backend.services.walls.types import Segment


def _nearest(lines: List[float], value: float, max_dist: float) -> Optional[float]:
    if not lines:
        return None
    best = min(lines, key=lambda c: abs(c - value))
    return best if abs(best - value) <= max_dist else None


def regularize_segments(
    segments: List[Segment],
    grid_axes: Dict[str, List[float]],
    *,
    tol_deg: float,
    snap_max_dist: float,
) -> List[Segment]:
    v_lines = list(grid_axes.get("v_lines", []))
    h_lines = list(grid_axes.get("h_lines", []))
    out: List[Segment] = []
    for seg in segments:
        (x0, y0), (x1, y1) = seg
        if is_near_horizontal(seg, tol_deg):
            y = (y0 + y1) / 2.0
            y = _nearest(h_lines, y, snap_max_dist) or y
            out.append(((x0, y), (x1, y)))
        elif is_near_vertical(seg, tol_deg):
            x = (x0 + x1) / 2.0
            x = _nearest(v_lines, x, snap_max_dist) or x
            out.append(((x, y0), (x, y1)))
        else:
            out.append(seg)
    return out
