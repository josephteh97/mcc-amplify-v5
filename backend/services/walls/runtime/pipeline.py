"""Full-plan binary wall mask -> pixel-space WallTraceSet.

Vendored from wall-detector's `wall_runtime/pipeline.py` (`vectorize_mask` only: segmentation,
stitching and title-block blanking already happen in `walls/vectorize.py` and the agent). The
modules under `walls/runtime/` are verbatim copies with `wall_runtime.` imports rewritten to
`backend.services.walls.runtime.`, so they diff cleanly against upstream; change them there first.

Why it replaced v5's own vectorizer (2026-09-15, wall-detector `reports/frag_b101/summary.md`): on
one B101 mask from `wall_unet_rect22_e01.pt`, v5's vectorizer left 142 short slanted fragments and
566 free ends at centreline recall 78.5% / precision 94.1% (F1 0.856, 6 px, cores out); this one
leaves 60 and 477 at 91.4% / 92.4% (F1 0.919). v5 lacked run rejoin, facing-free-end bridging,
mid-span attach, kink rejection and axis flattening, and its corner closure reached only the weld
radius past a wall's end.

Order:
    clean -> skeletonize -> prune spurs -> trace MAXIMAL runs -> fit lines/arcs, tagged by run
    -> WELD -> off-plan rejection (grid box) -> graph_regularize (to fixpoint) -> thickness.
"""

from __future__ import annotations

from math import hypot
from typing import Optional, Sequence

import numpy as np

from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.grid.grid_detector import detect_grid_axes
from backend.services.walls.runtime.grid.plan_bounds import partition_off_plan, plan_bounds
from backend.services.walls.runtime.model_def.door import DoorOpening
from backend.services.walls.runtime.model_def.wall_trace import WallTraceSet
from backend.services.walls.runtime.vectorize.fitting import fit_run_segments
from backend.services.walls.runtime.vectorize.graph_regularize import graph_regularize
from backend.services.walls.runtime.vectorize.openings import make_gap_evidence, unmatched_doors
from backend.services.walls.runtime.vectorize.polylines import (
    build_traces_and_junctions,
    to_run_segments,
    trace_polylines,
)
from backend.services.walls.runtime.vectorize.prune import prune_spurs
from backend.services.walls.runtime.vectorize.skeleton import clean_mask, skeletonize_mask
from backend.services.walls.runtime.vectorize.thickness import (
    compute_thickness,
    sample_min_thickness,
    sample_thickness,
    wall_distance_transform,
)


def vectorize_mask(
    mask: np.ndarray,
    config: Optional[RuntimeConfig] = None,
    *,
    grid_image: Optional[np.ndarray] = None,
    doors: Optional[Sequence[DoorOpening]] = None,
    model_checkpoint_id: str = "unknown",
) -> WallTraceSet:
    """Vectorize a full-plan binary wall mask into a pixel-space WallTraceSet.

    `grid_image` (the grayscale plan) is used only to detect grid axes, which bound the plan for
    off-plan rejection and anchor the (3 px, trust-gated) snap; None skips both.
    """
    config = config or RuntimeConfig()
    h, w = mask.shape[:2]

    cleaned = clean_mask(mask, min_area=config.min_component_area)
    skel = skeletonize_mask(cleaned)
    skel = prune_spurs(skel, config.prune_min_length)
    polylines = trace_polylines(skel, config.through_max_turn_deg)
    dt = wall_distance_transform(cleaned)

    if config.fit_runs:
        _dh, _dw = dt.shape

        def thick_at(x: float, y: float) -> float:
            return 2.0 * float(dt[int(min(max(y, 0), _dh - 1)), int(min(max(x, 0), _dw - 1))])

        segments, run_ids, curved_runs = fit_run_segments(
            polylines, config, eps=config.polyline_simplify_eps, thick_at=thick_at)
    else:
        segments, run_ids, curved_runs = to_run_segments(
            polylines, config.polyline_simplify_eps, config.arc_max_turn_deg,
            curve_band_deg=(config.collinear_merge_angle_deg, config.arc_max_turn_deg),
        )

    def thickness_of(trace) -> float:
        return sample_thickness(
            dt, trace.centerline,
            stride=config.thickness_sample_stride,
            smooth_window=config.thickness_smooth_window,
            perp_search_px=config.junction_weld_radius,
            openings=trace.openings,
        )

    traces, junctions = build_traces_and_junctions(
        segments, weld_radius=config.junction_weld_radius, run_ids=run_ids,
        curved_runs=curved_runs,
    )

    grid_axes = detect_grid_axes(grid_image) if grid_image is not None else {"v_lines": [], "h_lines": []}

    counters: dict = {}
    bounds, why = plan_bounds(grid_axes, config)
    kept, off_plan = partition_off_plan(traces, bounds)
    counters["off_plan"] = {
        "runs": len(off_plan),
        "reason": why,
        "length_px": round(sum(hypot(t.centerline[-1][0] - t.centerline[0][0],
                                     t.centerline[-1][1] - t.centerline[0][1]) for t in off_plan)),
        "dropped": bool(config.reject_off_plan and off_plan and bounds is not None),
    }
    if config.reject_off_plan and off_plan:
        traces = kept
        referenced = {t.start_junction_id for t in traces} | {t.end_junction_id for t in traces}
        junctions = [j for j in junctions if j.id in referenced]

    def min_thickness_of(trace) -> float:
        return sample_min_thickness(
            dt, trace.centerline,
            stride=config.thickness_sample_stride,
            smooth_window=config.thickness_smooth_window,
            perp_search_px=config.junction_weld_radius,
        )

    gap_evidence = make_gap_evidence(cleaned, doors, config)
    traces, junctions = graph_regularize(traces, junctions, config, thickness_of, grid_axes,
                                         thickness_min_of=min_thickness_of,
                                         gap_evidence=gap_evidence,
                                         off_plan_trace_ids={t.id for t in off_plan}
                                         if not config.reject_off_plan else None,
                                         counters=counters)
    if doors:
        counters["doors"] = {"supplied": len(doors), "unmatched": len(unmatched_doors(traces, doors))}

    compute_thickness(
        cleaned,
        traces,
        stride=config.thickness_sample_stride,
        smooth_window=config.thickness_smooth_window,
        dt=dt,
        perp_search_px=config.junction_weld_radius,
    )

    return WallTraceSet(
        plan_size_px=(w, h),
        traces=traces,
        junctions=junctions,
        grid_lines=grid_axes,
        model_checkpoint_id=model_checkpoint_id,
        counters=counters,
    )
