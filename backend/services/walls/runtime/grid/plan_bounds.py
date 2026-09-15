"""Keep linework that is not on the plan out of the wall model (case E4).

A sheet holds more than a plan: a title block, a legend, a key plan, a north arrow,
drawing notes, a revision table. All of it is linework, the UNet fires on some of it, and
the vectorizer then traces it into walls that are indistinguishable from real ones by
shape alone. What separates them is *where they are*: the structural grid rings the
building, and anything the grid does not reach is not part of it.

The margin is deliberately generous. Buildings do extend past their outermost grid lines —
canopies, balconies, external walls — so a tight box would delete real geometry to tidy up
a plot. One median bay is wider than any of those and still far tighter than a title
block's distance from the plan.

Nothing here is silent, and nothing here is trusted by default: with no bounds, nothing is
dropped. mcc-amplify-v5 learned the cost of the other default on job ``d1bf265f``, where a
grid taken from a legend column culled 221 of 238 columns and 1587 of 3342 walls — about
half the building — and reported every deletion as a success.

Ported in shape from that pipeline's ``walls/off_plan.py``, re-expressed over `WallTrace`
centerlines and this repo's grid-trust evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.model_def.wall_trace import WallTrace


@dataclass(frozen=True)
class PlanBounds:
    """The pixel box a run must touch to be considered part of the plan."""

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


# A structural grid repeats its bay; clutter does not repeat at the same scale. Measured on
# the three cached sheets, the detector confirms a lot of non-grid linework on the vertical
# axis (interior walls and hatching read as chain-dash), which drags the MEDIAN gap far below
# the real bay: L101 median 119 px against a true 248, L501 median 42 px against the same
# 248. TGCH's grid is clean and its median already is the bay, so this is a no-op there.
_BAY_TOL_FRAC = 0.05  # gaps within 5% of each other are the same bay
_BAY_MIN_SUPPORT = 3  # a spacing seen fewer times than this is a missed line, not the bay
_BAY_MAX_COUNT = 100  # a "bay" implying more bays than this across the plan is clutter


def _typical_bay(lines: Sequence[float]) -> float:
    """The grid's bay: the most repeated spacing between consecutive lines, at grid scale.

    Two guards, because either alone is fragile on the measured sheets:

      * **scale** — a spacing that would put more than ``_BAY_MAX_COUNT`` bays across the
        plan is clutter. L501's vertical axis carries a 7 px spacing 21 times against the
        real bay's 28; 7 px over that axis's 9921 px span is 1417 "bays", and no structural
        grid is that. The cached sheets draw 42.
      * **support** — a spacing seen once or twice is a line the detector missed (integer
        multiples of the bay show up exactly like that), not the bay. TGCH's vertical axis
        repeats 331 px — two bays — three times, next to 165 px thirteen times.

    Past those, the most supported spacing wins, which is the bay on all six measured axes
    by a wide margin: 248(20), 248(15), 248(28), 248(20), 165(13), 165(10) against
    runners-up of 10, 2, 21, 3, 5 and 1. Those are the drawn 8400 mm bays.
    """
    gaps = sorted(b - a for a, b in zip(lines, lines[1:]))
    if not gaps:
        return 0.0
    span = lines[-1] - lines[0]
    floor = span / _BAY_MAX_COUNT
    best, support = 0.0, 0
    for g in gaps:
        if g < floor:
            continue
        cluster = [x for x in gaps if abs(x - g) <= max(2.0, _BAY_TOL_FRAC * g)]
        if len(cluster) >= _BAY_MIN_SUPPORT and len(cluster) > support:
            best, support = _median(cluster), len(cluster)
    return best if support else _median(gaps)


def _trim_isolated(lines: Sequence[float], bay: float, max_bays: float) -> List[float]:
    """Drop outermost lines standing more than `max_bays` bays clear of the rest.

    A structural grid is contiguous: consecutive lines are one bay apart, or a small number
    of bays where a line was missed. A line standing five bays clear of every other one is a
    title-block rule or a legend border that happened to pass the chain-dash gate, and it is
    the single thing that most distorts the plan box — on L101 one such line at x=12966 (1415
    px, 5.7 bays past the last real grid line at 11550) pushed the box's right edge INTO the
    title block, which is precisely the region E4 exists to reject.

    Only the extremes are trimmed. An interior gap of several bays is a grid line the
    detector missed, not evidence about where the plan ends.
    """
    ls = list(lines)
    while len(ls) > 2 and (ls[1] - ls[0]) > max_bays * bay:
        ls = ls[1:]
    while len(ls) > 2 and (ls[-1] - ls[-2]) > max_bays * bay:
        ls = ls[:-1]
    return ls


def plan_bounds(
    grid_axes: Optional[dict], config: RuntimeConfig,
) -> Tuple[Optional[PlanBounds], str]:
    """The gridded area grown by `off_plan_margin_bays` median bays on every side.

    Returns ``(bounds, reason)``. ``bounds`` is None — meaning *drop nothing* — when the
    grid cannot support the judgement:

      * no grid at all (``vectorize_mask(grid_image=None)``, which is how the eval and
        parity harnesses run, so E4 is inert there by construction);
      * trust below ``grid_trust_cull_floor``, including the 0.0 that
        ``grid_detector.grid_trust`` returns when the line-count or span conditions fail;
      * fewer than two lines on an axis, which leaves no bay to measure a margin in, and a
        guessed margin deletes real walls.

    ``reason`` names which of those fired, so a run that drops nothing says why.
    """
    if not grid_axes:
        return None, "no grid image"

    trust = float(grid_axes.get("trust", 0.0) or 0.0)
    if trust < config.grid_trust_cull_floor:
        label = grid_axes.get("trust_label", "Fallback")
        return None, f"grid untrusted ({label}, {trust:.2f} < {config.grid_trust_cull_floor:.2f})"

    xs = sorted(float(v) for v in grid_axes.get("v_lines", []) or [])
    ys = sorted(float(v) for v in grid_axes.get("h_lines", []) or [])
    if len(xs) < 2 or len(ys) < 2:
        return None, "fewer than two grid lines on an axis"

    bay_x, bay_y = _typical_bay(xs), _typical_bay(ys)
    tx = _trim_isolated(xs, bay_x, config.off_plan_outlier_bays)
    ty = _trim_isolated(ys, bay_y, config.off_plan_outlier_bays)
    mx = bay_x * config.off_plan_margin_bays
    my = bay_y * config.off_plan_margin_bays

    trimmed = (len(xs) - len(tx)) + (len(ys) - len(ty))
    reason = "trusted" if not trimmed else f"trusted, {trimmed} isolated grid line(s) trimmed"
    return PlanBounds(tx[0] - mx, ty[0] - my, tx[-1] + mx, ty[-1] + my), reason


def partition_off_plan(
    traces: Iterable[WallTrace], bounds: Optional[PlanBounds],
) -> Tuple[List[WallTrace], List[WallTrace]]:
    """Split runs into (on the plan, off it).

    A run is kept when EITHER endpoint is inside the box, not only its midpoint: a long
    wall running off the edge of the gridded area is still that wall, and judging it by its
    centre would delete it for reaching too far. This is also why the test is on the run's
    two ends rather than every vertex — under the no-cut rule a run is a whole wall, and a
    wall with one end on the plan belongs to the plan.

    With `bounds` None nothing is dropped — see `plan_bounds`.
    """
    traces = list(traces)
    if bounds is None:
        return traces, []

    kept: List[WallTrace] = []
    dropped: List[WallTrace] = []
    for t in traces:
        pts = [t.centerline[0], t.centerline[-1]] if t.centerline else []
        # No position at all is not evidence of being off-plan.
        on = not pts or any(bounds.contains(float(p[0]), float(p[1])) for p in pts)
        (kept if on else dropped).append(t)
    return kept, dropped
