"""Spur pruning on the skeleton.

Vendored from wall-detector's wall_runtime/vectorize/prune.py. Skeletonization
leaves short "spurs" — little branches hanging off a wall where the mask was
locally bumpy. A spur is a branch that runs from a free endpoint to a junction
and is shorter than `min_len`. We delete such branches (keeping the junction
pixel) and repeat until stable, so genuine short walls that connect two
junctions or stand alone are never removed.
"""
from __future__ import annotations

from typing import List, Tuple

import numpy as np

from backend.services.walls.junctions import neighbor_degree, neighbors


def _branch_from_endpoint(skel: np.ndarray, deg: np.ndarray, y0: int, x0: int) -> List[Tuple[int, int]]:
    """Walk from an endpoint along degree-2 pixels until a non-path pixel; include the stop."""
    path = [(y0, x0)]
    prev, cur = None, (y0, x0)
    while True:
        nbrs = [n for n in neighbors(skel, *cur) if n != prev]
        if len(nbrs) != 1:
            break
        nxt = nbrs[0]
        path.append(nxt)
        if deg[nxt] != 2:  # reached a junction (>=3) or another endpoint (1)
            break
        prev, cur = cur, nxt
    return path


def _path_length(path: List[Tuple[int, int]]) -> float:
    pts = np.asarray(path, dtype=float)
    if len(pts) < 2:
        return 0.0
    return float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))


def prune_spurs(skel: np.ndarray, min_len: float, max_iter: int = 50) -> np.ndarray:
    """Remove endpoint->junction branches shorter than `min_len`. Returns a new skeleton."""
    s = (skel > 0).astype(np.uint8).copy()
    for _ in range(max_iter):
        deg = neighbor_degree(s)
        endpoints = list(zip(*np.where((deg == 1) & (s > 0))))
        changed = False
        for y, x in endpoints:
            if s[y, x] == 0:
                continue  # already removed this pass
            branch = _branch_from_endpoint(s, deg, int(y), int(x))
            stop = branch[-1]
            ends_at_junction = deg[stop] >= 3
            if ends_at_junction and _path_length(branch) < min_len:
                for py, px in branch[:-1]:  # keep the junction pixel
                    s[py, px] = 0
                changed = True
        if not changed:
            break
    return s
