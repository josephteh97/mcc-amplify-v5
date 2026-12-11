"""The profile panel shows what the pipeline uses, and saving it unchanged
changes nothing.

Regression for the bug where GET /project_profile served 3000 mm floor-to-floor
while the pipeline built at DEFAULT_STOREY_HEIGHT_MM (5000) until a profile was
saved, so the first Save silently dropped every model by 2 m — and where the
profile's typical column size raised the column floor to 800 mm.
"""
from backend.services.geometry_generator import (
    DEFAULT_STOREY_HEIGHT_MM,
    GeometryGenerator,
)
from backend.services.project_profile import DEFAULT_PROFILE, ProjectProfileModel


def _model_state(gen):
    return {
        "levels":         gen._build_default_levels({}),
        "wall_height":    gen.default_wall_height,
        "wall_thickness": gen.default_wall_thickness,
        "sill_height":    gen.default_sill_height,
        "column_floor":   gen._min_column_mm,
        "column_default": gen._default_column_mm,
    }


def test_no_profile_builds_at_default_storey_height():
    levels = GeometryGenerator()._build_default_levels({})
    assert levels[1]["elevation"] == DEFAULT_STOREY_HEIGHT_MM


def test_served_defaults_match_pipeline_defaults():
    gen = GeometryGenerator()
    assert DEFAULT_PROFILE["floor_to_floor_height_mm"] == DEFAULT_STOREY_HEIGHT_MM
    assert DEFAULT_PROFILE["typical_wall_height_mm"] == gen.default_wall_height
    assert DEFAULT_PROFILE["typical_wall_thickness_mm"] == gen.default_wall_thickness
    assert DEFAULT_PROFILE["typical_sill_height_mm"] == gen.default_sill_height
    assert DEFAULT_PROFILE["typical_column_size_mm"] == gen._default_column_mm


def test_save_schema_defaults_match_served_defaults():
    assert ProjectProfileModel().model_dump() == DEFAULT_PROFILE


def test_saving_the_default_profile_changes_nothing():
    untouched = GeometryGenerator()
    saved = GeometryGenerator()
    saved.apply_profile(ProjectProfileModel().model_dump())
    assert _model_state(saved) == _model_state(untouched)
