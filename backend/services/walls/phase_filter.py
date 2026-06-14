"""Magenta-phase suppression for wall inference.

Whitens the magenta (new-construction) strokes before the wall UNet, leaving the
existing structure and the rest of the linework as grayscale. Ported from
wall-detector's ``scripts/run_detect.py`` magenta filter.

The raster is RGB (``DetectionContext.image``), so the HSV conversion uses
``COLOR_RGB2HSV`` rather than the vendor's ``COLOR_BGR2HSV`` — feeding an RGB
array to ``BGR2HSV`` swaps R and B and can move the magenta hue band onto the
wrong colour.
"""
from __future__ import annotations

import cv2
import numpy as np
from loguru import logger

from backend.services.walls.config import WallConfig


def filter_magenta(image_rgb: np.ndarray, config: WallConfig) -> np.ndarray:
    """Grayscale of the drawing with magenta (new construction) whitened out."""
    hsv = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2HSV)
    magenta = cv2.inRange(hsv, config.magenta_hsv_lo, config.magenta_hsv_hi) > 0
    gray = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2GRAY)
    gray[magenta] = 255
    logger.info("magenta filter: removed {} magenta px", int(magenta.sum()))
    return gray
