"""
Shared grid-coordinate helpers used by sanitizer + debug overlay.

`grid_info` arrays from grid_detector arrive sorted (post `_sort_lines`), so
both helpers assume monotonically increasing inputs and use bisect — avoids
re-sorting tens of thousands of times inside the recipe sanitizer's vector
feature extraction hot loop.
"""
from __future__ import annotations

from bisect import bisect_left
from itertools import accumulate


def cumulative_zero(spacings: list[float]) -> list[float]:
    """Cumulative sum prefixed with 0, mirroring the V/H grid-line positions in
    page-local mm (the first line sits at 0, subsequent at running sums of the
    inter-line spacings). Consumers truncate to `len(x_lines_px)` so trailing
    spacings without a paired line are dropped."""
    return [0.0, *accumulate(spacings)]


def page_xy_grids_mm(grid: dict) -> tuple[list[float], list[float]]:
    """Page-local cumulative V/H grid line positions in mm, truncated to the
    number of detected lines on each axis."""
    x_mm = cumulative_zero(grid["x_spacings_mm"])[:len(grid["x_lines_px"])]
    y_mm = cumulative_zero(grid["y_spacings_mm"])[:len(grid["y_lines_px"])]
    return x_mm, y_mm


def grid_total_y_mm(grid_info: dict) -> float:
    """Total page height in mm, derived from the sum of detected H-line
    spacings. `or [0.0]` guards against a `None` or empty list — same idiom
    used at all sites that reverse-Y from image-down to Revit-Y-up coords."""
    return sum(grid_info.get("y_spacings_mm", []) or [0.0])


def bbox_px_to_overall_mm(
    grid_info: dict,
    page_offset_00: tuple[float, float],
):
    """Build a closure mapping a page-local pixel bbox (4-tuple) to overall
    -00 mm coords. Combines `interp_sorted` for the per-axis pixel→local-mm
    transform with the page's `compute_page_offset` translation."""
    x_lines = grid_info["x_lines_px"]; y_lines = grid_info["y_lines_px"]
    x_cum   = cumulative_zero(grid_info["x_spacings_mm"])
    y_cum   = cumulative_zero(grid_info["y_spacings_mm"])
    ox, oy = page_offset_00

    def to_mm(bbox_px):
        x0, y0, x1, y1 = bbox_px
        return (interp_sorted(x0, x_lines, x_cum) + ox,
                interp_sorted(y0, y_lines, y_cum) + oy,
                interp_sorted(x1, x_lines, x_cum) + ox,
                interp_sorted(y1, y_lines, y_cum) + oy)
    return to_mm


def interp_sorted(v: float, xs: list[float], ys: list[float]) -> float:
    """Piecewise-linear interpolate v through (xs → ys); xs must be sorted."""
    n = len(xs)
    if n == 0:
        return 0.0
    if n == 1:
        return float(ys[0])
    if v <= xs[0]:
        x0, x1, y0, y1 = xs[0], xs[1], ys[0], ys[1]
    elif v >= xs[-1]:
        x0, x1, y0, y1 = xs[-2], xs[-1], ys[-2], ys[-1]
    else:
        i = bisect_left(xs, v)
        if xs[i] == v:
            return float(ys[i])
        x0, x1, y0, y1 = xs[i - 1], xs[i], ys[i - 1], ys[i]
    if x1 == x0:
        return float(y0)
    return y0 + (y1 - y0) * (v - x0) / (x1 - x0)


def grid_lines_world_mm(
    grid_info: dict | None,
) -> tuple[list[float], list[float], float, float]:
    """
    Return (x_lines_mm, y_lines_mm, dx_median, dy_median) in Revit world coords.

    y_lines_mm is Y-flipped (image-Y-down → Revit-Y-up) so it matches what
    `geometry_generator._px_to_world` produces for beam endpoints.

    Returns four empty/zero values when grid_info is missing or incomplete.
    """
    if not grid_info:
        return [], [], 0.0, 0.0
    x_lines_px = grid_info.get("x_lines_px") or []
    y_lines_px = grid_info.get("y_lines_px") or []
    x_sp = grid_info.get("x_spacings_mm") or []
    y_sp = grid_info.get("y_spacings_mm") or []
    if len(x_lines_px) < 2 or len(y_lines_px) < 2 or not x_sp or not y_sp:
        return [], [], 0.0, 0.0
    x_lines_mm = [sum(x_sp[:i]) for i in range(len(x_lines_px))]
    total_y = sum(y_sp)
    y_lines_mm = [total_y - sum(y_sp[:i]) for i in range(len(y_lines_px))]
    dx = sum(x_sp) / len(x_sp)
    dy = sum(y_sp) / len(y_sp)
    return x_lines_mm, y_lines_mm, dx, dy
