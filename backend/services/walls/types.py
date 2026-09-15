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
    """A single wall as a centerline polyline plus pixel-space thickness.

    `kind` is "line" (default) or "arc". Arc traces additionally carry
    `arc_center`, `arc_radius`, `arc_start_deg`, `arc_end_deg` (angles in degrees
    from +x, image coords +y down; signed sweep = end − start, negative = clockwise
    in image coords), and their `centerline` is a densely-sampled arc polyline so a
    consumer reading only `centerline` still shows the true curve.
    """

    id: int
    centerline: List[Point]
    thickness_px: float
    length_px: float
    orientation_deg: float  # 0 == horizontal, mod 180
    is_orthogonal: bool = False
    thickness_samples: List[float] = field(default_factory=list)
    start_junction_id: Optional[int] = None
    end_junction_id: Optional[int] = None
    kind: str = "line"  # "line" | "arc"
    arc_center: Optional[Point] = None
    arc_radius: Optional[float] = None
    arc_start_deg: Optional[float] = None
    arc_end_deg: Optional[float] = None
    # The traced run this piece came from — the solver cuts a run into 2-point
    # segments and rejoins them BY THIS ID, never re-guessed from geometry. Internal.
    run_id: Optional[int] = None
    # The tracer saw this run bending steadily one way; a curved wall is never
    # snapped onto a grid axis. Internal bookkeeping, like run_id.
    curved_run: bool = False
