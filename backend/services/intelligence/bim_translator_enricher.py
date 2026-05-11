"""
BIM Translator Enricher — post-geometry, pre-RVT export.

Takes the Revit recipe dict (built by GeometryGenerator) and the enriched
detection list (from Validation Agent), and merges type + validation metadata
into the recipe's column entries by matching on element index.

Appended fields per column in the Revit recipe:
  resolved_type:       str    ("circular" | "rectangular" | "L-shape" | "unknown")
  type_confidence:     float
  is_valid:            bool
  is_dfma_compliant:   bool
  is_orphan:           bool
  validation_flags:    list[str]
  dfma_violations:     list[str]

Never modifies: x, y, z, level, family, type_name, or any geometry field.
The Revit C# Add-in ignores unknown fields in the JSON — safe to add freely.
"""
from __future__ import annotations

from loguru import logger

_METADATA_KEYS = (
    "resolved_type", "type_confidence", "is_valid", "is_dfma_compliant",
    "is_orphan", "validation_flags", "dfma_violations",
)


def enrich_recipe(recipe: dict, detections: list[dict]) -> dict:
    """
    Merge detection metadata into the Revit recipe's column entries.

    recipe:     the dict returned by GeometryGenerator (keys: walls, columns, etc.)
    detections: the enriched list[dict] from ValidationAgent.enforce_rules()

    Matches by `id` rather than position — geometry_generator drops off-mat /
    no-vector / off-grid-no-annotation columns from the recipe while the
    detection list still carries them, so positional zip would misalign.

    Returns the mutated recipe dict (same object, safe to chain).
    """
    columns_in_recipe: list[dict] = recipe.get("columns", [])

    if not columns_in_recipe:
        logger.debug("BIMTranslatorEnricher: no columns in recipe to enrich")
        return recipe

    dets_by_id = {d.get("id"): d for d in detections if d.get("id")}
    matched = unmatched = 0
    for recipe_col in columns_in_recipe:
        det = dets_by_id.get(recipe_col.get("id"))
        if det is None:
            unmatched += 1
            continue
        for key in _METADATA_KEYS:
            recipe_col[key] = det.get(key)
        matched += 1

    if unmatched:
        logger.warning(
            "BIMTranslatorEnricher: {}/{} column(s) had no matching detection id "
            "— metadata left empty",
            unmatched, len(columns_in_recipe),
        )
    logger.info(
        "BIMTranslatorEnricher: enriched {} column entries in Revit recipe",
        matched,
    )
    return recipe
