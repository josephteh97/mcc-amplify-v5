"""Per-tile binary wall inference.

Vendored from wall-detector's wall_runtime/segmentation/infer.py. Runs the
trained UNet tile-by-tile, thresholding probabilities into binary wall masks.
Per-tile masks are handed to `stitch` which reassembles them before any
skeletonization.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

import numpy as np
from loguru import logger

from backend.services.walls.tiling import Tile
from backend.services.walls.unet import to_float01


@dataclass
class WallSegmenter:
    model: object  # torch.nn.Module
    model_checkpoint_id: str
    device: str
    in_channels: int = 1  # tiles must be fed with this many channels (1 = gray, 3 = colour)

    def infer_tile(self, tile_image: np.ndarray, threshold: float) -> np.ndarray:
        """Return a binary (uint8 {0,1}) wall mask for one tile.

        The tile is grayscale (HxW) for a 1-channel model or colour (HxWxC) for
        a 3-channel one; shape drives the layout so the two paths share code.
        """
        import torch

        with torch.no_grad():
            arr = to_float01(tile_image)
            if arr.ndim == 2:
                x = torch.from_numpy(arr)[None, None]
            else:  # HxWxC -> NCHW
                x = torch.from_numpy(arr).permute(2, 0, 1)[None]
            proba = torch.sigmoid(self.model(x.to(self.device)))[0, 0].cpu().numpy()
        return (proba >= threshold).astype(np.uint8)


def segment_tiles(segmenter: WallSegmenter, tiles: List[Tile], threshold: float) -> List[np.ndarray]:
    """Run inference over every tile, returning one binary mask per tile (tile-sized)."""
    masks = []
    for i, t in enumerate(tiles):
        masks.append(segmenter.infer_tile(t.image, threshold))
        if (i + 1) % 20 == 0 or i + 1 == len(tiles):
            logger.debug("Wall UNet: inferred {}/{} tiles", i + 1, len(tiles))
    return masks
