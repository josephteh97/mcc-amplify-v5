"""Reassemble per-tile masks into a single full-plan mask.

Vendored from wall-detector's wall_runtime/stitching/stitch.py. This runs
*before* skeletonization on purpose: skeletonizing each tile separately would
cut walls at tile boundaries and fabricate junctions there. Overlap regions are
resolved by logical OR (== max for a binary mask), which is idempotent — a
pixel covered by two tiles is never double-counted.
"""
from __future__ import annotations

from typing import List, Tuple

import numpy as np

from backend.services.walls.tiling import Tile


def stitch(tiles: List[Tile], masks: List[np.ndarray], plan_size: Tuple[int, int]) -> np.ndarray:
    """OR per-tile binary masks onto a full-plan canvas using each tile's recorded offset.

    `plan_size` is (width, height). Each mask is cropped to its tile's valid
    (un-padded) region before being placed, so edge padding never leaks into
    the stitched result.
    """
    if len(tiles) != len(masks):
        raise ValueError("tiles and masks must be the same length")
    w, h = plan_size
    canvas = np.zeros((h, w), dtype=np.uint8)
    for tile, mask in zip(tiles, masks):
        vh, vw = tile.valid_h, tile.valid_w
        region = (mask[:vh, :vw] > 0).astype(np.uint8)
        y0, x0 = tile.y0, tile.x0
        np.maximum(canvas[y0 : y0 + vh, x0 : x0 + vw], region, out=canvas[y0 : y0 + vh, x0 : x0 + vw])
    return canvas
