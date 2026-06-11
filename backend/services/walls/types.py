"""Pixel-space data model for detected walls.

Every coordinate here is in pixel space (origin top-left, +y down). The
wall-detection stage stops at pixel space; geometry_generator performs the
pixel-to-world transform like it does for every other element type.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

Point = Tuple[float, float]
Segment = Tuple[Point, Point]

JUNCTION_KINDS = ("L", "T", "cross", "endpoint")


@dataclass
class JunctionPoint:
    """A point where wall centerlines meet (or a free endpoint)."""

    id: int
    position: Point
    kind: str  # one of JUNCTION_KINDS
    degree: int
    member_trace_ids: List[int] = field(default_factory=list)


@dataclass
class WallTrace:
    """A single wall as a 2-point centerline plus pixel-space thickness."""

    id: int
    centerline: List[Point]
    thickness_px: float
    length_px: float
    orientation_deg: float  # 0 == horizontal, mod 180
    is_orthogonal: bool = False
    thickness_samples: List[float] = field(default_factory=list)
    start_junction_id: Optional[int] = None
    end_junction_id: Optional[int] = None
