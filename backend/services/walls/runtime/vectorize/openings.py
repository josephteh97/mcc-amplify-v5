"""Evidence that a gap between two wall ends should be closed (case E2, tiers 1 and 2).

`graph_regularize` decides whether to merge two runs; this module answers the one question
it cannot answer from the graph alone — *what is actually in the gap*. It is handed the
stitched mask and the door set once, and hands back a callable. The regularizer never sees
the mask array and never sees a `DoorOpening`, which keeps image handling and door formats
out of the graph code entirely.

Two of the three evidence tiers live here:

  1. **the mask is continuous** across the gap — the vectorizer broke a wall the segmenter
     got right, and rejoining it invents nothing;
  2. **a door overlaps the gap** — wherever there is a door there must be a wall.

Tier 3 (door-frame jambs) is a question about neighbouring runs, so it lives with the graph.

Nothing here applies a threshold. Coverage is measured and returned; the decision about how
much of a gap may be unexplained belongs with the merge, next to the other conditions.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import hypot
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.model_def.door import DoorOpening

Point = Tuple[float, float]

# Doors are sparse and boxes are small next to a full plan; one bucket per this many px
# keeps the index a few hundred entries on a 14k x 10k sheet.
_INDEX_CELL_PX = 512


@dataclass(frozen=True)
class BridgeEvidence:
    """What was found in the straight gap between two free wall ends."""

    gap_px: float
    samples: int
    mask_covered: int  # samples inside the stitched wall mask
    door_covered: int  # samples inside a door box (may overlap mask_covered)
    uncovered_px: float  # length of the gap explained by neither
    uncovered_frac: float
    mask_continuous: bool  # every sample inside the mask -> tier 1
    door_label: Optional[str] = None  # the door covering the most samples -> tier 2
    door_confidence: float = 0.0

    @property
    def tier(self) -> Optional[int]:
        """1 (mask), 2 (door), or None — leaving jambs to the caller. Thresholds are NOT applied."""
        if self.mask_continuous:
            return 1
        if self.door_label is not None:
            return 2
        return None


class DoorIndex:
    """Uniform-grid spatial index over door boxes; `at(x, y)` returns the doors containing it."""

    def __init__(self, doors: Sequence[DoorOpening], cell: int = _INDEX_CELL_PX) -> None:
        self.cell = max(1, int(cell))
        self.doors: List[DoorOpening] = list(doors)
        self._buckets: Dict[Tuple[int, int], List[int]] = {}
        for i, d in enumerate(self.doors):
            x0, y0, x1, y1 = d.bbox
            for cx in range(int(x0) // self.cell, int(x1) // self.cell + 1):
                for cy in range(int(y0) // self.cell, int(y1) // self.cell + 1):
                    self._buckets.setdefault((cx, cy), []).append(i)

    def __len__(self) -> int:
        return len(self.doors)

    def at(self, x: float, y: float) -> List[DoorOpening]:
        idx = self._buckets.get((int(x) // self.cell, int(y) // self.cell))
        if not idx:
            return []
        return [self.doors[i] for i in idx if self.doors[i].contains(x, y)]


GapEvidenceFn = Callable[[Point, Point], BridgeEvidence]


def make_gap_evidence(
    mask: np.ndarray,
    doors: Optional[Sequence[DoorOpening]],
    config: RuntimeConfig,
) -> GapEvidenceFn:
    """Bind the mask and doors into a `(end_a, end_b) -> BridgeEvidence` callable.

    Samples the straight line between the two ends at the thickness sampler's stride, so
    "continuous" here means the same resolution the rest of the vectorizer measures at. The
    endpoints themselves are not sampled — they sit on wall by construction and would only
    inflate every coverage figure by a constant.
    """
    h, w = mask.shape[:2]
    filled = mask > 0
    index = DoorIndex(doors or ())
    stride = max(1, int(config.thickness_sample_stride))

    def evidence(a: Point, b: Point) -> BridgeEvidence:
        gap = hypot(b[0] - a[0], b[1] - a[1])
        n = max(1, int(round(gap / stride)))
        mask_hits = 0
        door_hits = 0
        uncovered = 0
        best: Dict[str, float] = {}
        for i in range(n):
            t = (i + 0.5) / n
            x = a[0] + (b[0] - a[0]) * t
            y = a[1] + (b[1] - a[1]) * t
            xi = min(w - 1, max(0, int(round(x))))
            yi = min(h - 1, max(0, int(round(y))))
            in_mask = bool(filled[yi, xi])
            hit = index.at(x, y)
            if in_mask:
                mask_hits += 1
            if hit:
                door_hits += 1
                for d in hit:
                    best[d.label] = max(best.get(d.label, 0.0), d.confidence)
            if not in_mask and not hit:
                uncovered += 1
        frac = uncovered / n
        label, conf = (None, 0.0)
        if best:
            label = max(best, key=lambda k: best[k])
            conf = best[label]
        return BridgeEvidence(
            gap_px=gap,
            samples=n,
            mask_covered=mask_hits,
            door_covered=door_hits,
            uncovered_px=frac * gap,
            uncovered_frac=frac,
            mask_continuous=mask_hits == n,
            door_label=label,
            door_confidence=conf,
        )

    return evidence


def _point_at(centerline: Sequence[Point], t: float) -> Point:
    """The point a fraction `t` of the way along a polyline, by arc length."""
    pts = list(centerline)
    if len(pts) < 2:
        return pts[0] if pts else (0.0, 0.0)
    segs = [hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])]
    total = sum(segs)
    if total <= 0.0:
        return pts[0]
    want = max(0.0, min(1.0, t)) * total
    for (a, b), L in zip(zip(pts, pts[1:]), segs):
        if want <= L or L <= 0.0:
            f = (want / L) if L > 0.0 else 0.0
            return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
        want -= L
    return pts[-1]


def unmatched_doors(traces, doors: Optional[Sequence[DoorOpening]]) -> List[DoorOpening]:
    """Doors that closed nothing.

    A door is proof that a wall belongs there, but it can only ever CLOSE a gap between two
    wall ends that are already present — never conjure geometry. So a door with wall on one
    side, or on neither, produces nothing, and saying so is the only way anyone finds out
    that the segmenter missed a wall the door detector is certain about.
    """
    if not doors:
        return []
    index = DoorIndex(doors)
    matched = set()
    for t in traces:
        for o in getattr(t, "openings", ()) or ():
            if o.source != "door":
                continue
            x, y = _point_at(t.centerline, (o.t0 + o.t1) / 2.0)
            for d in index.at(x, y):
                matched.add(id(d))
    return [d for d in doors if id(d) not in matched]
