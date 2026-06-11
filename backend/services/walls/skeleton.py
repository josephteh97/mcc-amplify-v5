"""Mask cleanup and skeletonization to 1px centerlines.

Vendored from wall-detector's wall_runtime/vectorize/skeleton.py. Runs on the
stitched full-plan mask (never per tile). Morphological closing bridges the
small gaps left by dashed/incomplete segmentation; tiny components are
dropped; then the mask is thinned to a 1px skeleton with scikit-image.
"""
from __future__ import annotations

import cv2
import numpy as np
from skimage.morphology import skeletonize as _sk_skeletonize


def clean_mask(mask: np.ndarray, *, close_px: int = 3, min_area: int = 32) -> np.ndarray:
    """Close small gaps and remove specks. Returns binary uint8 {0,1}."""
    m = (mask > 0).astype(np.uint8)
    if close_px > 0:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_px, close_px))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, k)
    if min_area > 0:
        n, labels, stats, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
        # One lookup-table pass; a labels==i scan per component is quadratic on
        # full-plan masks.
        keep = stats[:, cv2.CC_STAT_AREA] >= min_area
        keep[0] = False  # background label
        m = keep[labels].astype(np.uint8)
    return m


def skeletonize_mask(mask: np.ndarray) -> np.ndarray:
    """Thin a binary mask to a 1px-wide skeleton (uint8 {0,1})."""
    return _sk_skeletonize(mask > 0).astype(np.uint8)
