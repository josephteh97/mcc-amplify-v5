"""Pixel-space data model for detected walls.

Every coordinate in these records is in **pixel space** (origin top-left, +y down).
There are deliberately no world-coordinate fields here: the wall-detection capability
stops at pixel space and never performs a pixel-to-world transform.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

# (x_px, y_px) — pixel coordinates, origin top-left, +y down.
Point = Tuple[float, float]

# Allowed junction kinds. "endpoint" is a free wall end (degree 1).
JUNCTION_KINDS = ("L", "T", "cross", "endpoint")

SCHEMA_VERSION = "wall-trace/2.1"


@dataclass(frozen=True)
class OpeningSpan:
    """Where along a run the wall was closed over an opening — the downstream cut list.

    `t0`/`t1` are normalised arc-length positions along the run's own centerline (0 at its
    first vertex, 1 at its last). A door is proof that a wall belongs there, so the wall is
    made continuous through the opening HERE and cut at exactly these spans by a later stage;
    a consumer that re-detects doors and cuts again will double-cut.

    Only a run bridged over something that is NOT wall carries a span. Rejoining two pieces
    of a wall the tracer broke (the mask is continuous across the gap) records nothing —
    there is no opening there, and putting one in the cut list would punch a hole in a solid
    wall.
    """

    t0: float
    t1: float
    source: str  # "door" | "jamb" — which evidence closed it
    confidence: float = 1.0


@dataclass
class JunctionPoint:
    """A point where wall centerlines meet (or a free endpoint)."""

    id: int
    position: Point
    kind: str  # one of JUNCTION_KINDS
    degree: int  # number of incident centerlines
    member_trace_ids: List[int] = field(default_factory=list)
    # Parallel to member_trace_ids: where this junction sits along each member, 0.0 at that
    # trace's start, 1.0 at its end, strictly between for an INTERIOR attachment — a branch
    # meeting a wall part-way along it, recorded rather than cut into the wall. Empty means
    # "every member is at an end", which is what a schema 2.0 artifact meant.
    member_positions: List[float] = field(default_factory=list)
    # Which of the fifteen recognised connections this is (E1-E4, C1-C4, T1-T3, X1-X3, S1),
    # and what looks wrong about it. `kind` stays the renderers' field and keeps its four
    # values; `case` is the diagnostic underneath it. None/empty is what a 2.0 artifact
    # meant: nobody classified this junction.
    case: Optional[str] = None
    flags: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.kind not in JUNCTION_KINDS:
            raise ValueError(f"invalid junction kind {self.kind!r}; expected one of {JUNCTION_KINDS}")


@dataclass
class WallTrace:
    """A single wall as a centerline polyline plus pixel-space thickness.

    `kind` is "line" (default) or "arc".  Arc traces carry four additional fields:
    `arc_center`, `arc_radius`, `arc_start_deg`, `arc_end_deg`.  Angles are in
    degrees, measured from the +x axis (standard math convention, image coords
    +y down).  The arc sweeps from `arc_start_deg` to `arc_end_deg`; the signed
    difference (end − start) encodes both the extent and the bending direction
    (negative = clockwise in image coords).  `centerline` is a densely-sampled
    arc polyline so renderers that only consume `centerline` show true curves.
    """

    id: int
    centerline: List[Point]  # ordered polyline, post-regularization
    thickness_px: float  # median thickness in pixels (raw, primary value)
    length_px: float
    orientation_deg: float  # dominant run angle, 0 == horizontal
    is_orthogonal: bool = False  # snapped to a detected grid axis?
    thickness_band: Optional[str] = None  # optional mapped standard band; raw kept regardless
    thickness_samples: List[float] = field(default_factory=list)  # per-sample, pre-smoothing
    start_junction_id: Optional[int] = None
    end_junction_id: Optional[int] = None
    kind: str = "line"  # "line" | "arc"
    arc_center: Optional[Point] = None
    arc_radius: Optional[float] = None
    arc_start_deg: Optional[float] = None
    arc_end_deg: Optional[float] = None
    # Spans where this run was closed over an opening (see OpeningSpan). Empty for every run
    # that was never bridged, and for one rejoined across a continuous mask.
    openings: List[OpeningSpan] = field(default_factory=list)
    # Which traced RUN this piece came from. The solver needs straight 2-point segments, so a
    # run is cut into them for the loop and rejoined afterwards BY THIS ID — never re-guessed
    # from geometry, which is what discards the ordering and continuity a cut destroyed.
    # Internal bookkeeping: it is not part of the JSON contract.
    run_id: Optional[int] = None
    # The tracer saw this run turning steadily in one direction. A curved wall is not a
    # structural grid member, so it is never pulled onto an axis. Internal, like `run_id`.
    curved_run: bool = False
    # The direction this wall was TRACED at, captured once at welding and never written
    # again. `orientation_deg` is the current direction and moves with the solve; this is the
    # audit trail for D10 — a snap or a solve may translate a run, never rotate it — so the
    # difference between the two is a number a reader can check rather than a promise.
    # None only for a trace built before this field existed.
    traced_orientation_deg: Optional[float] = None


@dataclass
class WallTraceSet:
    """The terminal output of the pipeline — all pixel space."""

    plan_size_px: Tuple[int, int]  # (width, height) of the stitched plan
    traces: List[WallTrace] = field(default_factory=list)
    junctions: List[JunctionPoint] = field(default_factory=list)
    # Detected structural grid axes (image pixel frame) used for regularization.
    grid_lines: dict = field(default_factory=lambda: {"v_lines": [], "h_lines": []})
    model_checkpoint_id: str = "unknown"
    schema_version: str = SCHEMA_VERSION
    coordinate_space: str = "pixel"  # always "pixel" — asserted on serialize
    # What the run DID, in one place: bridges by evidence tier, off-plan drops, doors in and
    # unmatched, arc candidates rejected by reason, the junction case histogram and the flag
    # counts. Every one of these is otherwise visible only as a `progress` line, which is
    # None for tests, eval_runtime, parity_harness and the notebook — so for those callers a
    # wall invented, a wall dropped or an arc refused left no trace at all. Free-form by
    # design: a counter that stops being produced simply stops appearing.
    counters: dict = field(default_factory=dict)
