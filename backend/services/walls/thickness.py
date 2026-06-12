"""Per-segment wall thickness from a distance transform of the mask.

Vendored from wall-detector's wall_runtime/vectorize/thickness.py. The
Euclidean distance transform gives, at each wall pixel, the distance to the
nearest non-wall pixel — i.e. roughly half the local wall thickness. Sampling
it along a centerline and taking 2x the median yields a robust thickness in
pixels.
"""
from __future__ import annotations

from typing import List, Sequence, Tuple

import numpy as np
from scipy.ndimage import distance_transform_edt, median_filter

from backend.services.walls.types import WallTrace

Point = Tuple[float, float]


def _sample_along(dt: np.ndarray, centerline: List[Point], stride: int) -> List[float]:
    """Sample 2*EDT (nearest pixel) every `stride` px along the polyline -> thickness px."""
    h, w = dt.shape
    samples: List[float] = []
    for (x0, y0), (x1, y1) in zip(centerline[:-1], centerline[1:]):
        seg_len = float(np.hypot(x1 - x0, y1 - y0))
        n = max(1, int(seg_len // max(1, stride)))
        for k in range(n + 1):
            t = k / n
            x = int(round(x0 + t * (x1 - x0)))
            y = int(round(y0 + t * (y1 - y0)))
            if 0 <= y < h and 0 <= x < w:
                samples.append(2.0 * float(dt[y, x]))
    return samples


def _median_smooth(samples: Sequence[float], window: int) -> np.ndarray:
    arr = np.asarray(samples, dtype=float)
    if arr.size == 0 or window <= 1:
        return arr
    win = window if window % 2 == 1 else window + 1
    win = min(win, arr.size if arr.size % 2 == 1 else arr.size - 1)
    if win <= 1:
        return arr
    return median_filter(arr, size=win, mode="nearest")


def sample_thickness(
    dt: np.ndarray,
    centerline: List[Point],
    *,
    stride: int = 3,
    smooth_window: int = 5,
) -> float:
    """Median thickness (px) along one centerline from a precomputed EDT.

    Cheap per call — used by graph_regularize for in-loop phantom/duplicate
    decisions without re-running the full-plan distance transform.
    """
    smoothed = _median_smooth(_sample_along(dt, centerline, stride), smooth_window)
    return float(np.median(smoothed)) if smoothed.size else 0.0


def compute_thickness(
    mask: np.ndarray,
    traces: List[WallTrace],
    *,
    stride: int = 3,
    smooth_window: int = 5,
    dt: np.ndarray | None = None,
) -> List[WallTrace]:
    """Fill `thickness_px` and `thickness_samples` on each trace.

    Pass a precomputed `dt` (EDT of mask > 0) to avoid recomputing the
    full-plan distance transform when the caller already has it.
    """
    if dt is None:
        dt = distance_transform_edt(mask > 0)
    for t in traces:
        samples = _sample_along(dt, t.centerline, stride)
        t.thickness_samples = samples
        smoothed = _median_smooth(samples, smooth_window)
        t.thickness_px = float(np.median(smoothed)) if smoothed.size else 0.0
    return traces


def thickness_is_confident(trace: WallTrace, max_rel_spread: float) -> bool:
    """Trust the EDT estimate only when samples agree (tight IQR around the median).

    Wide spread means the centerline crosses merged blobs or runs along a
    partially-detected wall — better to fall back to the project default
    thickness than emit an outlier.
    """
    samples = np.asarray(trace.thickness_samples, dtype=float)
    if samples.size < 3 or trace.thickness_px <= 0:
        return False
    q1, q3 = np.percentile(samples, [25, 75])
    return bool((q3 - q1) / trace.thickness_px <= max_rel_spread)
