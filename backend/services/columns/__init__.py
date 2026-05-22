"""Column post-processing package.

Owns all column-specific logic that runs AFTER YOLO detection and BEFORE
final RVT/glTF export: annotation, pair policy, cross-page stamping,
geometry build, scoring, review-queue collection, sanitization, and mesh
generation.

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
from backend.services.columns.pipeline import ColumnPipeline
from backend.services.columns.scoring import (
    KEY_PLACEMENT_CONFIDENCE,
    PC_BUCKET_GREY,
    PC_BUCKET_RED,
    PC_BUCKET_YELLOW,
    placement_bucket,
)

# Threshold constants (PC_BUCKET_*_MAX) stay package-internal — the
# cross-language contract is the bucket *name* strings plus the
# `placement_bucket` decision function. Re-exporting the thresholds
# would invite callers to reproduce the bucket ladder outside the
# helper, defeating the single-source-of-truth.
__all__ = [
    "ColumnPipeline",
    "FLAG_DIM_FALLBACK",
    "FLAG_OVERALL_LABELLED",
    "FLAG_REVIEW_REQUIRED",
    "KEY_PLACEMENT_CONFIDENCE",
    "PC_BUCKET_GREY",
    "PC_BUCKET_RED",
    "PC_BUCKET_YELLOW",
    "placement_bucket",
]
