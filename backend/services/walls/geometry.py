"""Small shared geometry helpers for segments (single source of truth for angles).

Vendored from wall-detector's wall_runtime/vectorize/geometry.py. Centralizing
the segment-angle math here keeps the orthogonality logic identical everywhere
it is needed (vectorization, regularization, and the is_orthogonal flag).
"""
from __future__ import annotations

import math

from backend.services.walls.types import Segment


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
