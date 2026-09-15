"""Thickness compatibility — is this one wall, or two walls meeting?

A 100 mm partition running into a 300 mm structural wall is TWO walls. Nothing in this
pipeline used to notice: `_collapse_chains` merged on direction alone, `_close_corners`
read a neighbour's thickness only to size its search radius, and the one place that did
compare thickness (`_dedup_parallel`) used it as a tie-break for which duplicate survives,
never as a veto. So the partition was silently absorbed and its connection point moved.

This module is the veto. Every join — collinear merge, corner closure, gap bridge, arc
chaining — asks it first (see `openspec/.../never-cut-traced-walls/design.md` D12, case T3).

It lives in its own module rather than in `graph_regularize` because `arcs` needs it too,
and `arcs` is imported BY `graph_regularize`.

Threshold, measured rather than picked: on the 931 two-arm junctions of the L101 sheet the
thickness ratio has p25 = 0.61 and p50 = 0.78, so 0.6 marks roughly the bottom quartile as
"different walls" (218 junctions, 23%). Raising it to 0.8 would call 54% of junctions a
thickness step, i.e. claim the typical junction joins two different walls, which is not
plausible for a floor plan.

An absolute-slack term was measured and deliberately omitted: at ratio 0.6 it changes
nothing (identical counts at slack 0, 2, 3 and 4 px), because any pair below that ratio at
these wall thicknesses already differs by more than 4 px. It only starts to matter near
0.8; add it then, with its own measurement, rather than shipping an inert tunable.
"""

from __future__ import annotations

from backend.services.walls.runtime.config import RuntimeConfig


def thickness_compatible(th_a: float, th_b: float, config: RuntimeConfig) -> bool:
    """True when two runs measuring `th_a` and `th_b` px may be joined.

    An unmeasured thickness (<= 0) is compatible with anything: thickness is filled in by a
    later stage, and refusing to join on a value nobody has measured yet would silently
    change behaviour depending on where in the pipeline the question is asked.
    """
    if th_a <= 0.0 or th_b <= 0.0:
        return True
    lo, hi = (th_a, th_b) if th_a <= th_b else (th_b, th_a)
    return lo / hi >= config.join_thickness_ratio
