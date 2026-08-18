"""
Validation Agent Middleware — DfMA bay-spacing + orphan detection.

Applies grid-level Singapore SS CP 65 rules that don't vary per element:
  - Minimum column spacing (min_bay_mm default: 3000 mm)
  - Maximum column spacing (max_bay_mm default: 12000 mm)
  - Orphan element detection (off_grid + isolated)

Per-element admit/reject judgment (including beam-column join conflicts,
off-grid column deletion, material tagging) now lives in
backend/services/intelligence/admittance/. See VALIDATION_AGENT.skill.md.

Element type vocabulary (aligns with Revit Structure panel):
  "column"            → Structural Column
  "structural_framing"→ Structural Framing (beam/lintel)
  "slab"              → Floor (Revit calls structural floor slabs "Floor")
  "wall"              → Structural Wall

Adds to each detection dict:
  dfma_violations: list[str]  — empty = compliant
  is_dfma_compliant: bool
  is_orphan: bool             — True = off_grid AND isolated

Does NOT remove elements (see remove_outside_grid for culling).
Does NOT modify coordinates.
"""
from __future__ import annotations

import os

from loguru import logger

from backend.services.walls.off_plan import partition_off_plan, plan_bounds

from backend.services.intelligence.cross_element_validator import OFF_GRID, ISOLATED

_MIN_BAY_MM = 3000.0
_MAX_BAY_MM = 12000.0
_GRID_BOUNDS_TOLERANCE_PX: float = float(os.getenv("GRID_BOUNDS_TOLERANCE_PX", "50"))


def enforce_rules(
    detections: list[dict],
    grid_info: dict | None = None,
    min_bay_mm: float = _MIN_BAY_MM,
    max_bay_mm: float = _MAX_BAY_MM,
) -> list[dict]:
    """
    Attach DfMA violation flags and orphan status to each detection.
    grid_info used to derive mm spacing between detected columns.
    Accepts a mixed list of columns + structural_framing for cross-type checks.
    """
    for det in detections:
        det["dfma_violations"] = []
        flags = det.get("validation_flags", [])
        det["is_orphan"] = OFF_GRID in flags and ISOLATED in flags

    if grid_info is not None:
        _check_bay_spacing(detections, grid_info, min_bay_mm, max_bay_mm)

    for det in detections:
        det["is_dfma_compliant"] = len(det["dfma_violations"]) == 0

    violations = sum(1 for d in detections if not d["is_dfma_compliant"])
    orphans = sum(1 for d in detections if d["is_orphan"])
    logger.info(
        "ValidationAgent: {} DfMA violations, {} orphan elements (of {} total)",
        violations, orphans, len(detections),
    )
    return detections


def remove_outside_grid(
    detections: list[dict],
    grid_info: dict,
    tolerance_px: float = _GRID_BOUNDS_TOLERANCE_PX,
) -> tuple[list[dict], list[str]]:
    """Drop detections that are not on the plan, using the one shared rule.

    Delegates to `walls.off_plan`, which was a second answer to this same
    question — walls judged by either endpoint against a margin of one median
    bay, columns judged by their centre against a fixed pixel tolerance. Two
    rules meant a wall and the column inside it could disagree about whether
    they were in the building.

    The shared rule also refuses to cull against an untrusted grid, which this
    one could not: on job d1bf265f it removed **221 of 238 columns** for sitting
    outside a rectangle derived from a legend column, and reported it as a
    normal day's work.

    `tolerance_px` is accepted for call-site compatibility and no longer used —
    the margin is one median bay, which scales with the drawing where a pixel
    constant does not.

    Returns (kept, actions), one human-readable reason per removal.

    TODO: polygon-aware culling — L-shaped / notched footprints have cells
    inside the outer grid rect but outside the building envelope. Extend with
    a boundary-polygon test once building-outline detection lands.
    """
    bounds = plan_bounds(grid_info or {})
    if bounds is None:
        logger.info(
            "remove_outside_grid: grid is untrusted or undefined — nothing culled"
        )
        return detections, []

    kept, dropped = partition_off_plan(detections, bounds)
    actions = [
        f"{d.get('type', '?')} id={d.get('id', '?')} outside the gridded plan area "
        f"[{bounds.x0:.0f},{bounds.y0:.0f}]-[{bounds.x1:.0f},{bounds.y1:.0f}]"
        for d in dropped
    ]
    if actions:
        logger.info("ValidationAgent: removed {} detection(s) outside the plan area",
                    len(actions))
    return kept, actions


def _check_bay_spacing(
    detections: list[dict],
    grid_info: dict,
    min_bay_mm: float,
    max_bay_mm: float,
) -> None:
    """
    Use grid_info spacing to flag grids that violate bay size rules.
    Falls back gracefully if spacing data is unavailable.
    """
    x_spacings: list[float] = grid_info.get("x_spacings_mm", [])
    y_spacings: list[float] = grid_info.get("y_spacings_mm", [])

    violations: list[str] = []
    for sp in x_spacings + y_spacings:
        if sp < min_bay_mm:
            violations.append(f"bay_too_narrow_{sp:.0f}mm")
            logger.warning("Bay spacing %.0f mm < minimum %.0f mm (SS CP 65)", sp, min_bay_mm)
        if sp > max_bay_mm:
            violations.append(f"bay_too_wide_{sp:.0f}mm")
            logger.warning("Bay spacing %.0f mm > maximum %.0f mm (SS CP 65)", sp, max_bay_mm)

    # Bay spacing is a grid-level property — applies to all detections
    if violations:
        for det in detections:
            det["dfma_violations"].extend(violations)
