"""Magenta-phase suppression for wall inference.

Whitens the magenta (new-construction) strokes before the wall UNet, leaving the
existing structure and the rest of the linework intact. Ported from
wall-detector's ``scripts/run_detect.py`` magenta filter.

The raster is RGB (``DetectionContext.image``), so the HSV conversion uses
``COLOR_RGB2HSV`` rather than the vendor's ``COLOR_BGR2HSV`` — feeding an RGB
array to ``BGR2HSV`` swaps R and B and can move the magenta hue band onto the
wrong colour.

The model input is matched to the checkpoint's channel count: grayscale for a
1-channel UNet, **BGR** colour for a 3-channel one. The colour model was trained
on ``cv2.imread`` (BGR) tiles, so the 3-channel return is BGR — handing it RGB
would swap red/blue and silently degrade inference.
"""
from __future__ import annotations

import cv2
import numpy as np
from loguru import logger

from backend.services.walls.config import WallConfig


def to_model_input(image_rgb: np.ndarray, in_channels: int) -> np.ndarray:
    """RGB drawing -> the model input array, no phase handling: grayscale (1-ch)
    or BGR colour (3-ch) to match the checkpoint's channel count."""
    if in_channels == 3:
        return cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR)
    return cv2.cvtColor(image_rgb, cv2.COLOR_RGB2GRAY)


def filter_magenta(image_rgb: np.ndarray, config: WallConfig,
                   in_channels: int = 1) -> np.ndarray:
    """Model input with magenta (new construction) whitened out, matched to the
    checkpoint's channel count: grayscale (1-ch) or BGR colour (3-ch)."""
    hsv = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2HSV)
    magenta = cv2.inRange(hsv, config.magenta_hsv_lo, config.magenta_hsv_hi) > 0
    logger.info("magenta filter: removed {} magenta px", int(magenta.sum()))
    out = to_model_input(image_rgb, in_channels)
    out[magenta] = 255
    return out
