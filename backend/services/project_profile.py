"""Project profile: the defaults the API serves and the schema it saves.

The defaults come from the same constants GeometryGenerator falls back to when
no profile is saved, so the profile panel always shows the values the pipeline
actually uses — and saving it unchanged leaves the model unchanged.

Kept free of import-time side effects (unlike api/routes.py, which opens job
databases and builds the orchestrator) so tests can import it.
"""
from pydantic import BaseModel

from backend.services.geometry_generator import (
    DEFAULT_COLUMN_SIZE_MM,
    DEFAULT_SILL_HEIGHT_MM,
    DEFAULT_STOREY_HEIGHT_MM,
    DEFAULT_WALL_HEIGHT_MM,
    DEFAULT_WALL_THICKNESS_MM,
)

DEFAULT_PROFILE: dict = {
    "building_type":             "commercial",
    "typical_wall_height_mm":    float(DEFAULT_WALL_HEIGHT_MM),
    "typical_wall_thickness_mm": float(DEFAULT_WALL_THICKNESS_MM),
    "typical_column_size_mm":    float(DEFAULT_COLUMN_SIZE_MM),
    "floor_to_floor_height_mm":  float(DEFAULT_STOREY_HEIGHT_MM),
    "typical_door_width_mm":     900.0,
    "typical_sill_height_mm":    float(DEFAULT_SILL_HEIGHT_MM),
    # Revit commit confidence gate — warn user before sending a risky model.
    # gate_block_on_fallback_grid : block on fallback grid detection
    # gate_block_on_scanned_pdf   : block when PDF appears to be scanned
    # gate_low_conf_threshold     : fraction of low-confidence elements that triggers a warning
    "gate_block_on_fallback_grid": True,
    "gate_block_on_scanned_pdf":   True,
    "gate_low_conf_threshold":     0.30,
}


class ProjectProfileModel(BaseModel):
    building_type:             str   = DEFAULT_PROFILE["building_type"]
    typical_wall_height_mm:    float = DEFAULT_PROFILE["typical_wall_height_mm"]
    typical_wall_thickness_mm: float = DEFAULT_PROFILE["typical_wall_thickness_mm"]
    typical_column_size_mm:    float = DEFAULT_PROFILE["typical_column_size_mm"]
    floor_to_floor_height_mm:  float = DEFAULT_PROFILE["floor_to_floor_height_mm"]
    typical_door_width_mm:     float = DEFAULT_PROFILE["typical_door_width_mm"]
    typical_sill_height_mm:    float = DEFAULT_PROFILE["typical_sill_height_mm"]
    # Revit commit confidence gate
    gate_block_on_fallback_grid: bool  = DEFAULT_PROFILE["gate_block_on_fallback_grid"]
    gate_block_on_scanned_pdf:   bool  = DEFAULT_PROFILE["gate_block_on_scanned_pdf"]
    gate_low_conf_threshold:     float = DEFAULT_PROFILE["gate_low_conf_threshold"]
