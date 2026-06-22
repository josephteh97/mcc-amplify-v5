"""Column min-size clamp — Revit rejects structural-column families below ~200 mm."""
from backend.services.columns.sanitize import _COL_MIN_MM, clamp_column_min_size


def test_undersize_width_and_depth_clamped():
    recipe = {"columns": [{"width": 150.0, "depth": 100.0}]}
    _, actions = clamp_column_min_size(recipe)
    assert recipe["columns"][0]["width"] == _COL_MIN_MM
    assert recipe["columns"][0]["depth"] == _COL_MIN_MM
    assert len(actions) == 2


def test_at_threshold_is_not_clamped():
    recipe = {"columns": [{"width": _COL_MIN_MM, "depth": _COL_MIN_MM}]}
    _, actions = clamp_column_min_size(recipe)
    assert actions == []


def test_oversize_untouched():
    recipe = {"columns": [{"width": 800.0, "depth": 565.0}]}
    _, actions = clamp_column_min_size(recipe)
    assert recipe["columns"][0]["width"] == 800.0
    assert recipe["columns"][0]["depth"] == 565.0
    assert actions == []


def test_missing_dims_use_default_and_are_not_clamped():
    recipe = {"columns": [{}]}
    _, actions = clamp_column_min_size(recipe)
    assert actions == []


def test_no_columns_key():
    recipe = {}
    out, actions = clamp_column_min_size(recipe)
    assert out is recipe
    assert actions == []
