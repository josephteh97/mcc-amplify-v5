"""Column review-queue entry builders.

Today this houses the dim-fallback review pass; future review collectors
(e.g. orphan-promotion explanations) live here too. Cross-page mapper
review entries are built inside `apply_stamp_pass` because they need
the mapper's intermediate state.
"""

from backend.services.columns.flags import FLAG_DIM_FALLBACK
from backend.services.columns.scoring import KEY_PLACEMENT_CONFIDENCE
from backend.services.columns.stamp_pass import _has_v5_type_mark
from backend.services.columns.cross_page_mapper import (
    REASON_DIM_FALLBACK,
    ReviewEntry,
    review_to_dict,
)


def collect_dim_fallback_review(recipe: dict) -> list[dict]:
    """Build review entries for columns whose dimension is a Pass-5
    safe-default guess no v5 stamp rescued. Returns the same shape as
    cross_page_mapper.review_to_dict so the merged entries list is
    homogeneous for the frontend."""
    entries: list[dict] = []
    for idx, c in enumerate(recipe.get("columns", [])):
        flags = c.get("flags") or []
        if FLAG_DIM_FALLBACK not in flags or _has_v5_type_mark(c):
            continue
        loc = c.get("location") or {}
        review = ReviewEntry(
            center_mm=(float(loc.get("x", 0.0)), float(loc.get("y", 0.0))),
            reason=REASON_DIM_FALLBACK,
            primary=None,
            others=[],
            details={
                "index":     idx,
                "type_mark": c.get("type_mark"),
                "width":     c.get("width"),
                "depth":     c.get("depth"),
                "shape":     c.get("shape"),
                KEY_PLACEMENT_CONFIDENCE: c.get(KEY_PLACEMENT_CONFIDENCE),
                "note":      "Dimension is a structural default (800×800). Confirm or correct in the Edit Panel.",
            },
        )
        entries.append(review_to_dict(review))
    return entries
