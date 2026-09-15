"""Skeleton graph primitives: pixel degree and neighbour lookup.

A skeleton pixel's degree is its number of 8-connected skeleton neighbours:
  * degree 1  -> a free endpoint
  * degree 2  -> a regular path pixel
  * degree >=3 -> a junction (T at 3, cross at 4+)

Junction pixels often clump (a fat intersection is several pixels); `trace_polylines`
groups degree>=3 pixels into connected clusters reduced to one node at the centroid.
"""

from __future__ import annotations

from typing import List, Tuple

import numpy as np
from scipy.ndimage import convolve

_NEIGHBOR_KERNEL = np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=np.uint8)


def neighbor_degree(skel: np.ndarray) -> np.ndarray:
    """Per-pixel count of 8-connected skeleton neighbours (0 off the skeleton)."""
    s = (skel > 0).astype(np.uint8)
    deg = convolve(s, _NEIGHBOR_KERNEL, mode="constant", cval=0)
    return deg * s


def neighbors(skel: np.ndarray, y: int, x: int) -> List[Tuple[int, int]]:
    h, w = skel.shape
    out = []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            ny, nx = y + dy, x + dx
            if 0 <= ny < h and 0 <= nx < w and skel[ny, nx]:
                out.append((ny, nx))
    return out
