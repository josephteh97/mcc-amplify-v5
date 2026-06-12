"""End-to-end wall inference driver: grayscale plan image -> wall traces.

Adapted from wall-detector's wall_runtime/pipeline.py. Order is deliberate:
    tile -> per-tile binary infer -> STITCH to one full-plan mask
    -> skeletonize the stitched mask only -> prune spurs
    -> trace polylines (split at junctions) -> segment + merge collinear
    -> orthogonal-regularize against grid axes -> re-merge -> thickness.

Grid axes (optional) are plain pixel coordinates from v5's GridDetector
(x_lines_px -> v_lines, y_lines_px -> h_lines); pass None to skip snapping.
Output is pixel-space only — geometry_generator does the world transform.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
from loguru import logger

from backend.services.walls.config import WallConfig
from backend.services.walls.geometry import is_orthogonal
from backend.services.walls.infer import WallSegmenter, segment_tiles
from backend.services.walls.polylines import (
    build_traces_and_junctions,
    merge_collinear,
    to_segments,
    trace_polylines,
)
from backend.services.walls.prune import prune_spurs
from backend.services.walls.regularize import regularize_segments
from backend.services.walls.skeleton import clean_mask, skeletonize_mask
from backend.services.walls.square import square_junctions
from backend.services.walls.stitch import stitch
from backend.services.walls.thickness import compute_thickness
from backend.services.walls.tiling import tile_image
from backend.services.walls.types import JunctionPoint, WallTrace


def segment_plan(
    image: np.ndarray, segmenter: WallSegmenter, config: WallConfig
) -> np.ndarray:
    """Grayscale full-plan image -> stitched binary wall mask (uint8 {0,1})."""
    tiles, grid = tile_image(image, config.tile_size, config.tile_overlap)
    logger.info("Wall UNet: {} tiles of {}px", len(tiles), config.tile_size)
    masks = segment_tiles(segmenter, tiles, config.infer_threshold)
    return stitch(tiles, masks, grid.plan_size)


def vectorize_mask(
    mask: np.ndarray,
    config: WallConfig,
    grid_axes: Optional[Dict[str, List[float]]] = None,
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Vectorize a full-plan binary wall mask into pixel-space wall traces."""
    cleaned = clean_mask(mask, min_area=config.min_component_area)
    skel = skeletonize_mask(cleaned)
    skel = prune_spurs(skel, config.prune_min_length)

    polylines = trace_polylines(skel)
    segments = to_segments(polylines, config.polyline_simplify_eps)
    segments = merge_collinear(segments, config.collinear_merge_angle_deg)

    segments = regularize_segments(
        segments,
        grid_axes or {"v_lines": [], "h_lines": []},
        tol_deg=config.ortho_tolerance_deg,
        snap_max_dist=config.ortho_snap_max_dist,
    )
    segments = merge_collinear(segments, config.collinear_merge_angle_deg)

    # Classify orthogonality on the final geometry (regularization already
    # straightened near-orthogonal walls to exact 0/90, so a tight tolerance
    # is correct here).
    flags = [is_orthogonal(s, config.ortho_classify_tol_deg) for s in segments]
    traces, junctions = build_traces_and_junctions(
        segments, flags, weld_radius=config.junction_weld_radius
    )
    # Welding tilts regularized walls off-axis; square them back (v5 addition)
    # before thickness so the EDT samples the final geometry.
    square_junctions(traces, junctions)
    compute_thickness(
        cleaned,
        traces,
        stride=config.thickness_sample_stride,
        smooth_window=config.thickness_smooth_window,
    )
    traces = [t for t in traces if t.length_px >= config.min_segment_length_px]
    logger.info("Wall vectorize: {} traces, {} junctions", len(traces), len(junctions))
    return traces, junctions
