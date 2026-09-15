"""End-to-end wall inference driver: plan image -> wall traces.

    tile -> per-tile binary infer -> STITCH to one full-plan mask   (segment_plan, here)
    -> vectorize the stitched mask                                  (walls/runtime, vendored)

Vectorization is wall-detector's current `wall_runtime` vectorizer, vendored under
`walls/runtime/` (2026-09-15). v5's earlier copy — `graph_regularize.py`, `polylines.py`,
`arc_traces.py` and friends in this package — is no longer called by the pipeline; it stays for its
tests and for diffing. On the same B101 mask the vendored vectorizer took centreline F1 from 0.856
to 0.919 and short slanted fragments from 142 to 60 (`walls/runtime/pipeline.py` has the numbers).

Output is pixel-space only — geometry_generator does the world transform.
"""
from __future__ import annotations

import dataclasses
from typing import List, Optional, Tuple

import numpy as np
from loguru import logger

from backend.services.walls.config import WallConfig
from backend.services.walls.infer import WallSegmenter, segment_tiles
from backend.services.walls.runtime import RuntimeConfig
from backend.services.walls.runtime import vectorize_mask as _runtime_vectorize
from backend.services.walls.runtime.model_def.wall_trace import JunctionPoint, WallTrace
from backend.services.walls.stitch import stitch
from backend.services.walls.tiling import tile_image


def segment_plan(
    image: np.ndarray, segmenter: WallSegmenter, config: WallConfig
) -> np.ndarray:
    """Full-plan model input (grayscale HxW or colour HxWxC) -> stitched binary
    wall mask (uint8 {0,1})."""
    tiles, grid = tile_image(image, config.tile_size, config.tile_overlap)
    logger.info("Wall UNet: {} tiles of {}px", len(tiles), config.tile_size)
    masks = segment_tiles(segmenter, tiles, config.infer_threshold)
    return stitch(tiles, masks, grid.plan_size)


def runtime_config(config: WallConfig) -> RuntimeConfig:
    """The vendored vectorizer's config: every WallConfig field it shares by name, its own
    defaults for the rest (bridging, kinks, off-plan box, anchors — tuned in wall-detector)."""
    shared = {f.name for f in dataclasses.fields(RuntimeConfig)}
    return RuntimeConfig(**{k: v for k, v in dataclasses.asdict(config).items() if k in shared})


def vectorize_mask(
    mask: np.ndarray,
    config: WallConfig,
    grid_image: Optional[np.ndarray] = None,
) -> Tuple[List[WallTrace], List[JunctionPoint]]:
    """Vectorize a full-plan binary wall mask into pixel-space wall traces.

    `grid_image` is the grayscale plan; its grid axes bound the plan (walls wholly outside it —
    legends, key plans — are dropped) and anchor a 3 px snap. None skips both.
    """
    wts = _runtime_vectorize(mask, runtime_config(config), grid_image=grid_image)
    logger.info("Wall vectorize: {} traces, {} junctions, off-plan {}",
                len(wts.traces), len(wts.junctions), wts.counters.get("off_plan"))
    return wts.traces, wts.junctions
