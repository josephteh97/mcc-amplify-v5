"""Pixel-space door openings — an INPUT to vectorization, never something it detects.

A door is the strongest ground truth a floor plan offers about walls: wherever there is a
door there must be a wall to hang it in. The vectorizer uses that to close a gap it would
otherwise leave open. Cutting the wall to install the door is a later, downstream stage.

This record is deliberately stdlib-only and deliberately dumb. `wall_runtime` must not gain
a detector — `tests/runtime/test_boundary.py` already forbids `wall_factory`, SAM and
PyMuPDF for the same reason, and a YOLO dependency would be the same mistake — so doors
arrive as an optional argument produced somewhere else (`scripts/detect_doors.py`, or
mcc-amplify-v5's class-agnostic `yolo_runner`). With none supplied the pipeline runs exactly
as before.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class DoorOpening:
    """One detected door, as a pixel-space axis-aligned box.

    `bbox` is `(x0, y0, x1, y1)` with origin top-left and +y down, in the SAME pixel frame
    as the stitched wall mask. `swing` is the leaf's hinge direction in degrees from +x when
    the producer knows it, and None when it does not — nothing in the vectorizer requires it,
    but the downstream cutting stage does, and dropping it here would mean re-detecting.
    """

    bbox: Tuple[float, float, float, float]
    confidence: float = 1.0
    label: str = "door"
    source: str = "unknown"  # which producer/checkpoint emitted this
    swing: Optional[float] = None

    def __post_init__(self) -> None:
        x0, y0, x1, y1 = self.bbox
        if x1 < x0 or y1 < y0:
            raise ValueError(f"door bbox is inside out: {self.bbox!r}")

    @property
    def center(self) -> Tuple[float, float]:
        x0, y0, x1, y1 = self.bbox
        return ((x0 + x1) / 2.0, (y0 + y1) / 2.0)

    def contains(self, x: float, y: float) -> bool:
        x0, y0, x1, y1 = self.bbox
        return x0 <= x <= x1 and y0 <= y <= y1
