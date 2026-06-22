"""Synthetic recipe fixtures for the pure-function suite.

Deliberately self-contained — no dependency on gitignored job artifacts
(backend/data/**), so the suite is deterministic and runs anywhere.
"""
import pytest


def _pt(x, y, z=0.0):
    return {"x": float(x), "y": float(y), "z": float(z)}


@pytest.fixture
def make_wall():
    """Build a recipe wall (centreline + thickness) in Revit world mm."""
    def _make(x0, y0, x1, y1, thickness=200.0, wid="w1", **extra):
        w = {
            "id": wid,
            "start_point": _pt(x0, y0),
            "end_point": _pt(x1, y1),
            "thickness": float(thickness),
            "height": 2800.0,
        }
        w.update(extra)
        return w
    return _make


@pytest.fixture
def col_rect():
    """Pack a column as reconcile_walls_columns expects it: the
    (cx, cy, half_w, half_d) tuple produced by recipe_sanitizer._col_centers.
    Takes full width/depth for readability and halves them."""
    def _make(cx, cy, width, depth):
        return (float(cx), float(cy), float(width) / 2.0, float(depth) / 2.0)
    return _make
