"""Column post-processing package.

Owns all column-specific logic that runs AFTER YOLO detection and BEFORE
final RVT/glTF export: annotation, pair policy, cross-page stamping,
geometry build, scoring, review-queue collection, sanitization, and mesh
generation. See /home/jiezhi/.claude/plans/rosy-shimmying-lecun.md for
the consolidation plan and migration phases.

The same module-layout (`annotator.py`, `pair_policy.py`,
`cross_page_mapper.py`, `enlarged.py`, `geometry.py`, `flags.py`,
`scoring.py`, `stamp_pass.py`, `review.py`, `sanitize.py`, `mesh.py`,
`pipeline.py`) will be replicated under `backend/services/beams/`,
`/slabs/`, `/lifts/`, `/stairs/` as those element pipelines come online.
"""

from backend.services.columns.flags import (
    FLAG_DIM_FALLBACK,
    FLAG_OVERALL_LABELLED,
    FLAG_REVIEW_REQUIRED,
)
from backend.services.columns.pipeline import (
    ColumnPipeline,
    ColumnPostProcessingResult,
)
from backend.services.columns.scoring import KEY_PLACEMENT_CONFIDENCE

__all__ = [
    "ColumnPipeline",
    "ColumnPostProcessingResult",
    "FLAG_DIM_FALLBACK",
    "FLAG_OVERALL_LABELLED",
    "FLAG_REVIEW_REQUIRED",
    "KEY_PLACEMENT_CONFIDENCE",
]
