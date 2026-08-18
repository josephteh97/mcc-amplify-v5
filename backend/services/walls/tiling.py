"""Tile a full-plan image into overlapping square tiles and record their offsets.

Vendored from wall-detector's wall_runtime/segmentation/tiling.py. The recorded
offsets are what lets `stitch` reassemble per-tile masks into one full-plan mask
*before* skeletonization — which is how we avoid fabricating junctions at tile
seams.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

import numpy as np

# White paper, matching the training tiler's DefaultPadValue.
# Named rather than inlined so the disagreement is greppable from both repos.
PAD_VALUE = 255


@dataclass(frozen=True)
class Tile:
    index: int
    x0: int  # left offset in the full plan (pixels)
    y0: int  # top offset in the full plan (pixels)
    image: np.ndarray  # the tile pixels (tile_size x tile_size, padded at edges)
    valid_w: int  # un-padded width (content width) within the tile
    valid_h: int  # un-padded height within the tile


@dataclass(frozen=True)
class TileGrid:
    plan_size: Tuple[int, int]  # (width, height) of the source plan
    tile_size: int
    overlap: int
    offsets: List[Tuple[int, int]]  # (x0, y0) per tile, in tile order


def _starts(length: int, tile: int, overlap: int) -> List[int]:
    """Start offsets covering [0, length) with the given tile size and overlap."""
    if length <= tile:
        return [0]
    step = tile - overlap
    if step <= 0:
        raise ValueError("overlap must be smaller than tile_size")
    starts = list(range(0, length - tile + 1, step))
    if starts[-1] != length - tile:
        starts.append(length - tile)  # ensure the right/bottom edge is fully covered
    return starts


def tile_image(image: np.ndarray, tile_size: int, overlap: int) -> Tuple[List[Tile], TileGrid]:
    """Split `image` into overlapping tiles, padding edge tiles to `tile_size`."""
    if image.ndim == 2:
        h, w = image.shape
        ch = None
    else:
        h, w, ch = image.shape

    xs = _starts(w, tile_size, overlap)
    ys = _starts(h, tile_size, overlap)

    tiles: List[Tile] = []
    offsets: List[Tuple[int, int]] = []
    idx = 0
    for y0 in ys:
        for x0 in xs:
            valid_w = min(tile_size, w - x0)
            valid_h = min(tile_size, h - y0)
            crop = image[y0 : y0 + valid_h, x0 : x0 + valid_w]
            if (valid_h, valid_w) != (tile_size, tile_size):
                shape = (tile_size, tile_size) if ch is None else (tile_size, tile_size, ch)
                # PAD WHITE, NOT BLACK. The training tiler (system-family-training,
                # TilingParameters.DefaultPadValue = 255) pads edge tiles with white
                # paper, so a black band is something the model has never seen and it
                # responds to the false edge. np.zeros here disagreed with training on
                # every right-hand and bottom tile of every sheet.
                padded = np.full(shape, PAD_VALUE, dtype=image.dtype)
                padded[:valid_h, :valid_w] = crop
                crop = padded
            tiles.append(Tile(idx, x0, y0, crop, valid_w, valid_h))
            offsets.append((x0, y0))
            idx += 1
    grid = TileGrid((w, h), tile_size, overlap, offsets)
    return tiles, grid
