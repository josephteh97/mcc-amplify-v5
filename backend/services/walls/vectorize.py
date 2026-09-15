"""End-to-end wall inference driver: grayscale plan image -> wall traces.

Adapted from wall-detector's wall_runtime/pipeline.py, with one structural
inversion (v5): junction welding runs FIRST, because welding fixes the
topology — which endpoints are the same point — and every geometric
consistency pass depends on that adjacency. The upstream pre-weld passes
(`merge_collinear`, `regularize_segments`, pre-weld orthogonality flags)
are therefore not called by this driver; `graph_regularize` establishes
all of their invariants once, on the final graph, where welding can no
longer invalidate them. The vendored functions remain in their modules
untouched for upstream diffability.

Order:
    tile -> per-tile binary infer -> STITCH to one full-plan mask
    -> skeletonize the stitched mask only -> prune spurs
    -> trace polylines (split at junctions) -> simplify to segments
    -> WELD (build_traces_and_junctions: topology now final)
    -> graph_regularize (chain collapse -> classify -> component solve)
    -> thickness -> min-length filter.

Output is pixel-space only — geometry_generator does the world transform.
"""
from __future__ import annotations

from typing import List, Tuple

import numpy as np
from loguru import logger

from backend.services.walls.arc_traces import (
    attach_arc_traces,
    drop_thin_arcs,
    split_curved_runs,
)
from backend.services.walls.config import WallConfig
from backend.services.walls.fitting import fit_run_segments
from backend.services.walls.graph_regularize import graph_regularize
from backend.services.walls.infer import WallSegmenter, segment_tiles
from backend.services.walls.polylines import (
    build_traces_and_junctions,
    to_segments,
    trace_polylines,
)
from backend.services.walls.prune import prune_spurs
from scipy.ndimage import distance_transform_edt

from backend.services.walls.skeleton import clean_mask, skeletonize_mask
from backend.services.walls.stitch import stitch
from backend.services.walls.thickness import compute_thickness, sample_thickness
from backend.services.walls.tiling import tile_image
from backend.services.walls.types import JunctionPoint, WallTrace


def segment_plan(
    image: np.ndarray, segmenter: WallSegmenter, config: WallConfig
) -> np.ndarray:
    """Full-plan model input (grayscale HxW or colour HxWxC) -> stitched binary
    wall mask (uint8 {0,1})."""
    tiles, grid = tile_image(image, config.tile_size, config.tile_overlap)
    logger.info("Wall UNet: {} tiles of {}px", len(tiles), config.tile_size)
    masks = segment_tiles(segmenter, tiles, config.infer_threshold)
    return stitch(tiles, masks, grid.plan_size)


def vectorize_mask(
    mask: np.ndarray,
    config: WallConfig,
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Vectorize a full-plan binary wall mask into pixel-space wall traces."""
    cleaned = clean_mask(mask, min_area=config.min_component_area)
    skel = skeletonize_mask(cleaned)
    skel = prune_spurs(skel, config.prune_min_length)

    polylines = trace_polylines(skel)

    # EDT once for the whole job — the stage samples it for phantom/duplicate
    # decisions, the final thickness measurement reuses it, and (when fit_runs is
    # on) the arc fitter reads it for the sagitta-vs-thickness gate.
    dt = distance_transform_edt(cleaned > 0)

    # Arc fitting (fit_runs) decomposes each run into lines + circular arcs so a curve
    # survives instead of fragmenting into short chords the min-length filter drops.
    # Curved runs are pulled out here and reassembled AFTER graph_regularize — arcs never
    # enter the straight-wall regularizer, so the straight path is byte-identical to before.
    if config.fit_runs:
        dh, dw = dt.shape

        def thick_at(x: float, y: float) -> float:
            return 2.0 * float(dt[int(min(max(y, 0), dh - 1)), int(min(max(x, 0), dw - 1))])

        segs, run_ids, curved = fit_run_segments(polylines, config, thick_at=thick_at)
        segments, curved_runs = split_curved_runs(segs, run_ids, curved)
    else:
        segments = to_segments(polylines, config.polyline_simplify_eps)
        curved_runs = []

    def thickness_of(trace) -> float:
        return sample_thickness(
            dt, trace.centerline,
            stride=config.thickness_sample_stride,
            smooth_window=config.thickness_smooth_window,
        )

    # Weld first — topology is final from here on (v5 inversion).
    traces, junctions = build_traces_and_junctions(
        segments, weld_radius=config.junction_weld_radius
    )
    traces, junctions = graph_regularize(traces, junctions, config, thickness_of)

    if curved_runs:
        traces, junctions = attach_arc_traces(traces, junctions, curved_runs, config)

    # Min-length / phantom / duplicate filtering happens INSIDE
    # graph_regularize: removing traces changes junction degrees, so those
    # passes must iterate with the collapse, not run after the stage.
    compute_thickness(
        cleaned,
        traces,
        stride=config.thickness_sample_stride,
        smooth_window=config.thickness_smooth_window,
        dt=dt,
    )
    # Arcs bypass graph_regularize's phantom filter, so apply the thickness floor to them
    # here, once thickness is measured (straight walls were already filtered in the stage).
    if curved_runs:
        traces = drop_thin_arcs(traces, junctions, config.min_thickness_px)
    logger.info("Wall vectorize: {} traces, {} junctions", len(traces), len(junctions))
    return traces, junctions
