"""Column sizes printed on the drawing are kept.

`DEFAULT_COLUMN_SIZE_MM` (800) is only the size for a column the drawing gives
no size for; the only floor is Revit's ~200 mm extrusion limit. Regression for
the bug where every annotated column smaller than 800 mm was built 800x800,
and near-square rectangles (e.g. 700x800) were forced into a square.
"""
import pytest

from backend.services.columns.geometry import build_pair_entries
from backend.services.geometry_generator import (
    DEFAULT_COLUMN_SIZE_MM,
    MIN_COLUMN_SIZE_MM,
    GeometryGenerator,
)
from backend.services.intelligence.grid_coords import grid_lines_world_mm


@pytest.fixture
def gen():
    return GeometryGenerator()


@pytest.fixture
def grid_info():
    return {
        "x_lines_px":    [100, 300, 500],
        "y_lines_px":    [100, 400],
        "x_spacings_mm": [3000, 3000],
        "y_spacings_mm": [4000],
        "x_labels":      ["1", "2", "3"],
        "y_labels":      ["A", "B"],
    }


def _column(mark, width=None, depth=None, at=(300, 100)):
    """A detected column centred on grid intersection (2, A), optionally
    carrying the size printed beside it on the drawing."""
    cx, cy = at
    col = {
        "id": mark, "type_mark": mark, "confidence": 0.9,
        "center": [cx, cy], "bbox": [cx - 5, cy - 5, cx + 5, cy + 5],
        "column_shape": "rectangular",
    }
    if width is not None:
        col["width_mm"], col["depth_mm"] = width, depth
    return col


def _built_size(gen, grid_info, col):
    out = gen._build_column_parameters([col], grid_info)
    assert len(out) == 1, "column was unexpectedly dropped"
    return out[0]["width"], out[0]["depth"]


def test_generator_defaults_separate_floor_from_default_size(gen):
    assert gen._min_column_mm == MIN_COLUMN_SIZE_MM == 200
    assert gen._default_column_mm == DEFAULT_COLUMN_SIZE_MM == 800


@pytest.mark.parametrize("w, d", [
    (600, 600),     # was built 800x800
    (300, 600),     # was built 800x800
    (700, 800),     # was forced square
    (650, 650),     # was snapped to a standard square size
    (1000, 1000),
    (900, 1200),
])
def test_printed_size_is_kept(gen, grid_info, w, d):
    assert _built_size(gen, grid_info, _column("C1", w, d)) == (w, d)


def test_printed_size_is_only_tidied_to_50mm(gen, grid_info):
    assert _built_size(gen, grid_info, _column("C1", 390, 800)) == (400, 800)


def test_column_without_printed_size_gets_default(gen, grid_info):
    assert _built_size(gen, grid_info, _column("C9")) == (
        DEFAULT_COLUMN_SIZE_MM, DEFAULT_COLUMN_SIZE_MM)


def test_revit_floor_still_applies(gen, grid_info):
    assert _built_size(gen, grid_info, _column("C1", 150, 150)) == (200, 200)


def test_profile_typical_size_sets_default_not_floor(gen, grid_info):
    gen.apply_profile({"typical_column_size_mm": 1000})
    assert _built_size(gen, grid_info, _column("C9")) == (1000, 1000)
    assert _built_size(gen, grid_info, _column("C1", 600, 600)) == (600, 600)


def test_pair_half_keeps_printed_size_and_defaults_missing_one(gen, grid_info):
    x_grid_mm, y_grid_mm, _, _ = grid_lines_world_mm(grid_info)
    col = {
        "id": "P1", "center": [300, 100], "pair_axis": "x",
        "pair_annotations": [
            {"type_mark": "C1", "width_mm": 400, "depth_mm": 600},
            {"type_mark": "C2"},                      # size not printed
        ],
    }
    halves = build_pair_entries(
        col, grid_info, x_grid_mm, y_grid_mm,
        grid_info["x_labels"], grid_info["y_labels"],
        px_to_world=gen._px_to_world,
        min_column_mm=gen._min_column_mm,
        default_wall_height=gen.default_wall_height,
        default_column_mm=gen._default_column_mm,
    )
    sizes = [sorted((h["width"], h["depth"])) for h in halves]
    assert sizes == [[400, 600], [DEFAULT_COLUMN_SIZE_MM, DEFAULT_COLUMN_SIZE_MM]]
