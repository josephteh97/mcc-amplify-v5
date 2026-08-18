"""Colour suppression for wall inference: phase strokes, and room washes.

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

``whiten_area_fills`` is the second filter and exists for a measured failure. The
training sheets are essentially monochrome — 0.45% coloured pixels on the family
the checkpoint actually learned — while the drawings this pipeline is handed have
pale room-function washes over most of the plan. The model was never taught that a
wash is not a wall and fills it: on job d1a772db, 36.6% of the mask sat on colour,
and 87.7% of the segments over a wash came out as stubs against 46.5% elsewhere.

The filter is keyed on THICKNESS, not on hue, and that is the whole point. This
project's phase convention colours *linework* — cyan = existing structure, magenta
= new construction — and a filter that whitened saturated pixels outright would
erase the cyan walls it exists to protect. A coloured stroke is a few pixels wide;
a room wash is hundreds. Only regions with a core too fat to be any wall are
whitened, so no stroke can ever be caught by it.
"""
from __future__ import annotations

import cv2
import numpy as np
from loguru import logger

from backend.services.walls.config import WallConfig


def to_model_input(image_rgb: np.ndarray, in_channels: int) -> np.ndarray:
    """RGB drawing -> the model input array, no phase handling: grayscale (1-ch)
    or BGR colour (3-ch) to match the checkpoint's channel count."""
    code = cv2.COLOR_RGB2BGR if in_channels == 3 else cv2.COLOR_RGB2GRAY
    return cv2.cvtColor(image_rgb, code)


def filter_magenta(image_rgb: np.ndarray, config: WallConfig,
                   in_channels: int) -> np.ndarray:
    """Model input with magenta (new construction) whitened out, matched to the
    checkpoint's channel count: grayscale (1-ch) or BGR colour (3-ch)."""
    hsv = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2HSV)
    magenta = cv2.inRange(hsv, config.magenta_hsv_lo, config.magenta_hsv_hi) > 0
    logger.info("magenta filter: removed {} magenta px", int(magenta.sum()))
    out = to_model_input(image_rgb, in_channels)
    out[magenta] = 255
    return out


def area_fill_mask(image_rgb: np.ndarray, config: WallConfig) -> np.ndarray:
    """Boolean mask of saturated regions too thick to be linework.

    A morphological OPENING by half the widest plausible wall — erode, then
    dilate by the same disc. That is the physical claim stated exactly: a region
    survives only where the disc fits inside it, so a wash body is kept and every
    thin structure is dropped, whatever its hue.

    Two shapes were wrong before this one:

      * an erosion alone keeps only the wash's core, leaving a coloured fringe in
        the shape of the room for the model to trace — the false wall being
        removed, drawn as an outline.
      * expanding the surviving cores to their whole CONNECTED COMPONENT looks
        like the fix and is worse: a cyan wall stroke that merely touches a wash
        joins its component and is erased end to end. `test_a_wall_stroke_
        crossing_a_wash_still_survives_as_linework` is that failure.

    Known and bounded: where a coloured stroke runs THROUGH a wash body, the wash
    wins and that overlap is whitened. Nothing thinner than a wall is removed
    anywhere else, and washes in these drawings are laid between walls rather
    than over them, so the cost is the crossing itself and not the wall.
    """
    hsv = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2HSV)
    coloured = ((hsv[:, :, 1] > config.area_fill_min_sat)
                & (hsv[:, :, 2] > config.area_fill_min_val)).astype(np.uint8)
    if not coloured.any():
        return np.zeros(coloured.shape, dtype=bool)

    r = max(1, int(round(config.area_fill_max_wall_px / 2.0)))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    opened = cv2.morphologyEx(coloured, cv2.MORPH_OPEN, kernel)

    # An opening by a disc rounds off convex corners: a rectangular wash keeps
    # four coloured slivers, each up to r*(sqrt(2)-1) ~= 0.41r deep, which are
    # exactly the room-shaped scraps this filter exists to remove. One more
    # dilation by HALF the radius reclaims them — deep enough for any such
    # sliver, and short enough that it cannot run away down a stroke that merely
    # touches the wash, which is what the whole-component version did.
    reach = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (r + 1, r + 1))
    return (cv2.dilate(opened, reach) & coloured).astype(bool)


def whiten_area_fills(image_rgb: np.ndarray, config: WallConfig) -> np.ndarray:
    """RGB page with room-function washes whitened, linework untouched."""
    fills = area_fill_mask(image_rgb, config)
    if not fills.any():
        return image_rgb
    logger.info("area-fill filter: whitened {} px ({:.1%} of the page)",
                int(fills.sum()), float(fills.mean()))
    out = image_rgb.copy()
    out[fills] = 255
    return out


def prepare_model_input(image_rgb: np.ndarray, config: WallConfig,
                        in_channels: int) -> np.ndarray:
    """The one entry point: every enabled colour filter, then the channel match.

    Order matters — both filters read hue, and both are cheaper and clearer on
    the RGB page than on whatever the model happens to eat. The channel
    conversion is last so it stays the only place that knows about BGR.
    """
    page = image_rgb
    if config.area_fill_filter:
        page = whiten_area_fills(page, config)
    if config.magenta_filter:
        return filter_magenta(page, config, in_channels)
    return to_model_input(page, in_channels)
