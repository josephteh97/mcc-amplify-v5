"""Column post-processing pipeline.

Public entrypoint for everything that happens to the column slice of a
Revit recipe AFTER `GeometryGenerator.build()` has emitted the recipe
and BEFORE `sanitize_recipe`. The orchestrator calls
`ColumnPipeline.run_post_processing(...)` once and gets back the mutated
recipe + a list of review entries.

Internal stage order (identical to the inlined orchestrator block this
replaces, kept verbatim so the byte-identical baseline holds):

  6.5  enrich_recipe         — merge detection metadata into recipe rows
  6.5b dedup_by_location     — Revit rejects identical-location columns
  6.6  apply_stamp_pass      — v5 enlarged-quadrant stamp (when present)
  6.6b placement_confidence fallback — score flagged cols when stamp skipped
  6.7  collect_dim_fallback_review — review entries for safe-default dims

The same shape (`beams/pipeline.py`, `slabs/pipeline.py`) will host the
beam/slab post-processing chain when those element types come online.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from loguru import logger

from backend.services.columns.scoring import (
    KEY_PLACEMENT_CONFIDENCE,
    placement_confidence,
)
from backend.services.columns.stamp_pass import apply_stamp_pass
from backend.services.columns.review import collect_dim_fallback_review
from backend.services.intelligence.bim_translator_enricher import enrich_recipe


@dataclass
class ColumnPostProcessingResult:
    """Return type for `ColumnPipeline.run_post_processing`. The recipe
    is mutated in place; carried in the dataclass so callers can chain."""
    recipe: dict
    review_entries: list[dict] = field(default_factory=list)


class ColumnPipeline:
    """Orchestrates the column-only post-build chain."""

    async def run_post_processing(
        self,
        recipe:           dict,
        column_dets:      list[dict],
        grid_info:        dict,
        enlarged_results: list,
        joints_00:        list,
        vector_data:      Optional[dict],
        image_data:       Optional[dict],
        job_id:           str,
        *,
        checkpoint: Callable[[str, str, object], None],
    ) -> ColumnPostProcessingResult:
        """Run Stages 6.5 → 6.7 on the recipe's column slice."""

        # ── Stage 6.5: BIM Translator Enrichment ──────────────────────
        if column_dets:
            recipe = enrich_recipe(recipe, column_dets)

        # ── Stage 6.5b: dedupe identical-location columns ────────────
        # Done AFTER enrich_recipe so intelligence metadata is already
        # merged. Revit rejects identical-location instances ("identical
        # instances in the same place" warning). Round to 1 dp to handle
        # float near-equals from the grid snap.
        cols = recipe.get("columns", [])
        if cols:
            seen: set = set()
            unique: list[dict] = []
            for c in cols:
                loc = c.get("location", {})
                key = (round(loc.get("x", 0), 1), round(loc.get("y", 0), 1))
                if key not in seen:
                    seen.add(key)
                    unique.append(c)
            if len(unique) < len(cols):
                logger.info(
                    f"Deduplicated {len(cols)} → {len(unique)} columns after grid snap"
                )
                recipe["columns"] = unique

        # ── Stage 6.6: v5 enlarged-plan stamp pass ────────────────────
        review_entries: list[dict] = []
        if enlarged_results:
            review_entries = await apply_stamp_pass(
                recipe, grid_info, enlarged_results, joints_00, job_id,
                checkpoint=checkpoint,
                vector_data=vector_data, image_data=image_data,
            )
        else:
            # No-stamp-pass fallback for placement_confidence: anchor
            # proximity is unavailable but the other four terms still
            # are. Stamp here so review entries carry the score whether
            # or not enlarged pages were uploaded.
            for col in recipe.get("columns", []):
                if col.get("flags"):
                    col[KEY_PLACEMENT_CONFIDENCE] = placement_confidence(
                        col, nearest_mm=None,
                    )

        # ── Stage 6.7: dim-fallback review ────────────────────────────
        # Any column whose dimension came from column_annotator Pass 5
        # (safe default) and was not rescued by a stamp belongs in the
        # review queue. Applies whether enlarged pages were uploaded or
        # not — operator must confirm guessed dims before trusting RVT.
        review_entries.extend(collect_dim_fallback_review(recipe))

        return ColumnPostProcessingResult(
            recipe=recipe, review_entries=review_entries,
        )
