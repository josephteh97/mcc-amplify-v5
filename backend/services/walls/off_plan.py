"""Keep detections that are not on the plan out of the model.

A wall detection is a pixel position on a sheet, and a sheet holds more than a
plan: a title block, a legend, a key plan, a north arrow, drawing notes. Every
one of those is linework, the UNet fires on some of it, and `pixel_to_world`
then projects it through the grid into world millimetres like anything else.

Measured on job d1a772db: 981 of 3220 walls — **30.5%** — landed outside the
gridded area, spanning x = -121542 mm to +92400 mm on a building 92 m wide.
In Revit that is a model whose extent is two and a half times the building, with
the building itself a small cluster inside it. It is most of what "only a portion
of the drawing is generated, and it does not line up" looks like from the viewer:
the geometry is there, framed against junk.

Half of that was the transform (`GridDetector._interp_world`, since fixed —
it clamped past the last grid line and extrapolated without bound before the
first). This module is the other half: the transform can only be honest about
where a detection is, it cannot know that the detection should not exist.

The margin is deliberately generous. Buildings do extend past their outermost
grid lines — canopies, balconies, external walls — so a tight box would delete
real geometry to tidy up a plot. One median bay is wider than any of those and
still far tighter than a title block's distance from the plan.

Nothing here is silent: the caller logs the count and it lands in
`wall_inspection.json`. A drop nobody can see is worse than the junk.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class PlanBounds:
    """The pixel box a detection must touch to be considered part of the plan."""
    x0: float
    y0: float
    x1: float
    y1: float

    def contains(self, x: float, y: float) -> bool:
        return self.x0 <= x <= self.x1 and self.y0 <= y <= self.y1


def _median(values: Sequence[float]) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def plan_bounds(grid_info: dict, margin_bays: float = 1.0) -> Optional[PlanBounds]:
    """The gridded area grown by `margin_bays` median bays on every side.

    Returns None when the grid cannot support the judgement — an untrusted grid,
    or fewer than two lines on an axis, which means there is no bay to measure a
    margin in and a guess there would delete real walls. No bounds means no
    dropping, which is the behaviour this pipeline had before and is the safe
    direction to fail.
    """
    # An untrusted grid may delete nothing. This is the whole lesson of job
    # d1bf265f: a grid taken from a legend column culled 221 of 238 columns and
    # 1587 of 3342 walls — about half the building — and every one of those
    # deletions was reported as a success. `grid_trusted` is set by
    # `grid_detector.grid_trust`; ABSENT counts as untrusted, so a caller that
    # has not been taught about trust keeps everything rather than culling on a
    # default it never chose.
    if not grid_info.get("grid_trusted", False):
        return None

    xs = [float(v) for v in grid_info.get("x_lines_px", []) or []]
    ys = [float(v) for v in grid_info.get("y_lines_px", []) or []]
    if len(xs) < 2 or len(ys) < 2:
        return None

    xs.sort()
    ys.sort()
    mx = _median([b - a for a, b in zip(xs, xs[1:])]) * margin_bays
    my = _median([b - a for a, b in zip(ys, ys[1:])]) * margin_bays
    return PlanBounds(xs[0] - mx, ys[0] - my, xs[-1] + mx, ys[-1] + my)


def partition_off_plan(
    detections: Iterable[dict], bounds: Optional[PlanBounds],
) -> Tuple[List[dict], List[dict]]:
    """Split detections into (on the plan, off it).

    A wall is kept when EITHER endpoint is inside the box, not only its centre:
    a long wall running off the edge of the gridded area is still that wall, and
    judging it by its midpoint would delete it for reaching too far.

    With `bounds` None nothing is dropped — see `plan_bounds`.
    """
    if bounds is None:
        return list(detections), []

    kept: List[dict] = []
    dropped: List[dict] = []
    for d in detections:
        pts = d.get("endpoints") or []
        if not pts:
            c = d.get("center")
            pts = [c] if c else []
        # No position at all is not evidence of being off-plan. Keep it and let
        # something that understands the shape decide.
        on = not pts or any(bounds.contains(float(p[0]), float(p[1])) for p in pts)
        (kept if on else dropped).append(d)
    return kept, dropped
