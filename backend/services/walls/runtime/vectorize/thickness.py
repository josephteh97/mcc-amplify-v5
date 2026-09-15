"""Per-segment wall thickness from a distance transform of the mask.

The Euclidean distance transform gives, at each wall pixel, the distance to the nearest
non-wall pixel — i.e. roughly half the local wall thickness. Sampling it along a centerline
and taking 2x the median yields a robust thickness in pixels. Sampling stride and the
smoothing window are tunable; the raw median is always the primary value, with an optional
mapping to a named band that never discards the raw number.
"""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

import cv2
import numpy as np
from scipy.ndimage import median_filter

def wall_distance_transform(mask: np.ndarray) -> np.ndarray:
    """Euclidean distance to the nearest background pixel, as float32.

    cv2 rather than scipy.ndimage.distance_transform_edt: on a 139 MP plan scipy takes 5.8 s,
    returns float64 (1.12 GB) and spikes peak RSS by ~4.4 GB -- on an 8 GB box that alone reads
    as a hang. cv2 with DIST_MASK_PRECISE is 0.8 s, float32, and no measurable RSS spike.
    Equivalence measured over 2000 real traces: max difference 1.9e-06 px and zero flips across
    the min_thickness_px threshold, so thickness decisions are unchanged.
    """
    return cv2.distanceTransform((mask > 0).astype(np.uint8), cv2.DIST_L2, cv2.DIST_MASK_PRECISE)


from backend.services.walls.runtime.model_def.wall_trace import OpeningSpan, WallTrace

Point = Tuple[float, float]


def _sample_along(
    dt: np.ndarray, centerline: List[Point], stride: int, perp_search_px: float = 0.0
) -> List[float]:
    """Sample 2*EDT (nearest pixel) every `stride` px along the polyline -> thickness px.

    `perp_search_px` > 0 takes the max EDT over that many px to each side,
    perpendicular to the local direction. Regularization (component solve,
    junction consolidation) moves centerlines off the skeleton ridge by up to
    about the weld radius; sampling only the drifted line systematically
    underestimates thickness, which would misclassify thin-but-real walls as
    phantoms. The search is bounded, so isolated pen strokes still read thin.
    """
    h, w = dt.shape
    r = int(round(perp_search_px))
    samples: List[float] = []
    for (x0, y0), (x1, y1) in zip(centerline[:-1], centerline[1:]):
        seg_len = float(np.hypot(x1 - x0, y1 - y0))
        px, py = (-(y1 - y0) / seg_len, (x1 - x0) / seg_len) if seg_len > 0 else (0.0, 0.0)
        n = max(1, int(seg_len // max(1, stride)))
        for k in range(n + 1):
            t = k / n
            cx = x0 + t * (x1 - x0)
            cy = y0 + t * (y1 - y0)
            best = -1.0
            for d in range(-r, r + 1):
                x = int(round(cx + d * px))
                y = int(round(cy + d * py))
                if 0 <= y < h and 0 <= x < w:
                    best = max(best, float(dt[y, x]))
            if best >= 0:
                samples.append(2.0 * best)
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


def map_band(thickness_px: float, band_table: Optional[List[Tuple[float, float, str]]]) -> Optional[str]:
    """Map a raw px thickness to a named band via [(lo, hi, label), ...]; None if no table."""
    if not band_table:
        return None
    for lo, hi, label in band_table:
        if lo <= thickness_px < hi:
            return label
    return None


def _outside_openings(
    n: int, openings: Optional[Sequence[OpeningSpan]]
) -> Optional[np.ndarray]:
    """Boolean mask over `n` evenly-spaced samples, False inside any opening span.

    Returns None when nothing is excluded, so the common path allocates nothing.
    """
    if not openings or n == 0:
        return None
    t = (np.arange(n) + 0.5) / n
    keep = np.ones(n, dtype=bool)
    for o in openings:
        keep &= ~((t >= o.t0) & (t <= o.t1))
    return keep if not keep.all() else None


def sample_thickness(
    dt: np.ndarray,
    centerline: List[Point],
    *,
    stride: int = 3,
    smooth_window: int = 5,
    perp_search_px: float = 0.0,
    openings: Optional[Sequence[OpeningSpan]] = None,
) -> float:
    """Median thickness (px) along one centerline from a precomputed EDT.

    Cheap per call — used by graph_regularize for in-loop phantom/duplicate
    decisions without re-running the full-plan distance transform.

    `openings` are parametric spans where this run was deliberately closed over a door.
    There is no wall under those samples and the EDT reads ~0, so a short wall with a wide
    door medians below `min_thickness_px` and the phantom filter deletes the very wall the
    bridge just built. They are dropped from the median. Note what this is NOT: discarding
    zero samples wholesale would also hide a genuine phantom, which is the one thing that
    filter exists to catch — only a span we ourselves recorded as an opening is excluded.
    """
    samples = _sample_along(dt, centerline, stride, perp_search_px)
    keep = _outside_openings(len(samples), openings)
    if keep is not None:
        samples = [v for v, k in zip(samples, keep) if k]
    smoothed = _median_smooth(samples, smooth_window)
    return float(np.median(smoothed)) if smoothed.size else 0.0


def sample_min_thickness(
    dt: np.ndarray,
    centerline: List[Point],
    *,
    stride: int = 3,
    smooth_window: int = 5,
    perp_search_px: float = 0.0,
) -> float:
    """MINIMUM thickness along a centerline, not the median.

    The median answers "how thick is this wall". The minimum answers a different question:
    "is there a wall under this line for its WHOLE length". A path that leaves the wall for a
    tenth of its run still has a healthy median — that is exactly what medians are for — so
    only the minimum can catch it. Used to test whether a fitted arc stays on the wall.
    """
    smoothed = _median_smooth(
        _sample_along(dt, centerline, stride, perp_search_px), smooth_window
    )
    return float(np.min(smoothed)) if smoothed.size else 0.0


def compute_thickness(
    mask: np.ndarray,
    traces: List[WallTrace],
    *,
    stride: int = 3,
    smooth_window: int = 5,
    band_table: Optional[List[Tuple[float, float, str]]] = None,
    dt: Optional[np.ndarray] = None,
    perp_search_px: float = 0.0,
) -> List[WallTrace]:
    """Fill `thickness_px`, `thickness_samples`, and optional `thickness_band` on each trace.

    Pass a precomputed `dt` (EDT of mask > 0) to avoid recomputing the full-plan
    distance transform when the caller already has it.

    A run's own `openings` are excluded from the median for the reason given in
    `sample_thickness`: there is no wall under a door, and letting those samples vote makes
    a bridged wall measure as a phantom. `thickness_samples` keeps every sample, opening
    included — it is the raw record, and hiding part of it would make the artifact lie about
    what was measured.
    """
    if dt is None:
        dt = wall_distance_transform(mask)
    for t in traces:
        samples = _sample_along(dt, t.centerline, stride, perp_search_px)
        t.thickness_samples = samples
        keep = _outside_openings(len(samples), getattr(t, "openings", None))
        voting = [v for v, k in zip(samples, keep) if k] if keep is not None else samples
        smoothed = _median_smooth(voting, smooth_window)
        t.thickness_px = float(np.median(smoothed)) if smoothed.size else 0.0
        t.thickness_band = map_band(t.thickness_px, band_table)
    return traces
