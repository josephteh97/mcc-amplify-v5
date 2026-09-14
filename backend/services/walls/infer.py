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
from backend.services.walls.unet import DEFAULT_NORM_SCHEME, to_model_chw


@dataclass
class WallSegmenter:
    model: object  # torch.nn.Module
    model_checkpoint_id: str
    device: str
    in_channels: int = 1  # tiles must be fed with this many channels (1 = gray, 3 = colour)
    classes: int = 1      # head width: 1 = stroke only, 2 = stroke + rectangular mask
    norm_scheme: str = DEFAULT_NORM_SCHEME  # must match what the checkpoint was trained under
    channel: int = 0      # which head to read: 0 = stroke mask (what the vectorizer consumes)

    def infer_tile(self, tile_image: np.ndarray, threshold: float) -> np.ndarray:
        """Return a binary (uint8 {0,1}) wall mask for one tile.

        The tile is grayscale (HxW) for a 1-channel model or colour (HxWxC) for a
        3-channel one; `to_model_chw` applies the checkpoint's normalization and channel
        order. `self.channel` picks the head — asking a 1-class checkpoint for channel 1
        raises rather than returning channel 0 with a different meaning.
        """
        import torch

        if self.channel >= self.classes:
            raise ValueError(
                f"checkpoint {self.model_checkpoint_id} has {self.classes} output channel(s); "
                f"channel {self.channel} was asked for"
            )
        with torch.no_grad():
            x = torch.from_numpy(to_model_chw(tile_image, self.norm_scheme))[None]
            proba = torch.sigmoid(self.model(x.to(self.device)))[0, self.channel].cpu().numpy()
        return (proba >= threshold).astype(np.uint8)


def segment_tiles(segmenter: WallSegmenter, tiles: List[Tile], threshold: float) -> List[np.ndarray]:
    """Run inference over every tile, returning one binary mask per tile (tile-sized)."""
    masks = []
    for i, t in enumerate(tiles):
        masks.append(segmenter.infer_tile(t.image, threshold))
        if (i + 1) % 20 == 0 or i + 1 == len(tiles):
            logger.debug("Wall UNet: inferred {}/{} tiles", i + 1, len(tiles))
    return masks
