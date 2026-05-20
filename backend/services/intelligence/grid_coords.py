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


def rect_xyxy(rect) -> tuple[float, float, float, float] | None:
    """Coerce a PyMuPDF Rect, 4-tuple, or 4-list into ``(x0, y0, x1, y1)``.
    Returns ``None`` for missing or malformed input so callers can `continue`
    on bad rows. Five+ call sites used to inline this with `hasattr` checks.
    """
    if rect is None:
        return None
    try:
        x0 = float(getattr(rect, "x0", None) if hasattr(rect, "x0") else rect[0])
        y0 = float(getattr(rect, "y0", None) if hasattr(rect, "y0") else rect[1])
        x1 = float(getattr(rect, "x1", None) if hasattr(rect, "x1") else rect[2])
        y1 = float(getattr(rect, "y1", None) if hasattr(rect, "y1") else rect[3])
    except (TypeError, ValueError, AttributeError, IndexError):
        return None
    return x0, y0, x1, y1


def make_pt_to_mm(grid_info: dict, vector_data: dict, image_data: dict):
    """Return a closure ``(x_pt, y_pt) → (x_mm, y_mm)`` that converts PDF
    points to Revit-world mm. Y-flipped to match the recipe's Y-up convention.
    Rotation-aware: branches once at construction time and picks the matching
    rasterisation transform — the returned closure runs hundreds of thousands
    of times on large plans so the per-call branch cost matters.
    """
    page_rect = vector_data.get("page_rect") or [0.0, 0.0, 0.0, 0.0]
    rotation = int(vector_data.get("page_rotation", 0)) % 360
    scale = float(image_data.get("dpi", 300)) / 72.0

    page_x0 = float(page_rect[0])
    page_y0 = float(page_rect[1])
    page_w_pt = max(float(page_rect[2]) - page_x0, 1.0)
    page_h_pt = max(float(page_rect[3]) - page_y0, 1.0)

    if rotation == 90:
        def pt_to_px(x_pt: float, y_pt: float) -> tuple[float, float]:
            return (page_w_pt - (y_pt - page_y0)) * scale, (x_pt - page_x0) * scale
    elif rotation == 180:
        def pt_to_px(x_pt: float, y_pt: float) -> tuple[float, float]:
            return (page_w_pt - (x_pt - page_x0)) * scale, (page_h_pt - (y_pt - page_y0)) * scale
    elif rotation == 270:
        def pt_to_px(x_pt: float, y_pt: float) -> tuple[float, float]:
            return (y_pt - page_y0) * scale, (page_h_pt - (x_pt - page_x0)) * scale
    else:
        def pt_to_px(x_pt: float, y_pt: float) -> tuple[float, float]:
            return (x_pt - page_x0) * scale, (y_pt - page_y0) * scale

    x_lines_px = list(grid_info["x_lines_px"])
    y_lines_px = list(grid_info["y_lines_px"])
    x_sp = grid_info["x_spacings_mm"]
    y_sp = grid_info["y_spacings_mm"]
    x_world = [sum(x_sp[:i]) for i in range(len(x_lines_px))]
    y_world_raw = [sum(y_sp[:i]) for i in range(len(y_lines_px))]
    total_y = sum(y_sp)

    def pt_to_mm(x_pt: float, y_pt: float) -> tuple[float, float]:
        px, py = pt_to_px(x_pt, y_pt)
        x_mm = interp_sorted(px, x_lines_px, x_world)
        y_mm_raw = interp_sorted(py, y_lines_px, y_world_raw)
        return x_mm, total_y - y_mm_raw

    return pt_to_mm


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
