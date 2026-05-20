"""Column review-queue entry builders + reviewer JSON persistence.

Today this houses the dim-fallback review pass and the review.json
writer; future review collectors (e.g. orphan-promotion explanations)
live here too. Cross-page mapper review entries are built inside
`apply_stamp_pass` because they need the mapper's intermediate state.
"""

import json
from pathlib import Path
from typing import Optional

from loguru import logger

from backend.services.columns.flags import FLAG_DIM_FALLBACK
from backend.services.columns.scoring import KEY_PLACEMENT_CONFIDENCE
from backend.services.columns.stamp_pass import _has_v5_type_mark
from backend.services.columns.cross_page_mapper import (
    REASON_DIM_FALLBACK,
    REASON_LABEL_CONFLICT,
    REASON_LABEL_MISSING,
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


def write_review_file(
    job_id:         str,
    pdf_filename:   str,
    recipe:         dict,
    review_entries: list[dict],
    output_dir:     Optional[Path] = None,
) -> Optional[Path]:
    """Write `{job_id}_review.json` summarising the column review queue.

    No-op when `review_entries` is empty. Returns the written path (or
    `None` when nothing was written) so callers can log it. Storey stem
    is parsed from `pdf_filename` for the report header; falls back to
    `job_id` when the filename doesn't parse.
    """
    if not review_entries:
        return None

    # Imported lazily so the columns package doesn't pull batch-validation
    # machinery just to define `write_review_file`.
    from backend.services.storey_filename import parse_filename
    parsed_overall = parse_filename(pdf_filename) if pdf_filename else None
    storey_stem = parsed_overall.stem if parsed_overall else job_id

    target_dir = output_dir or Path("data/models/rvt")
    review_path = target_dir / f"{job_id}_review.json"
    review_path.parent.mkdir(parents=True, exist_ok=True)

    with open(review_path, "w") as f:
        json.dump({
            "storey":             storey_stem,
            "canonical_count":    len(recipe.get("columns", [])),
            "labelled_count":     sum(1 for c in recipe.get("columns", [])
                                      if c.get("type_mark")),
            "missing_count":      sum(1 for r in review_entries
                                      if r["reason"] == REASON_LABEL_MISSING),
            "conflict_count":     sum(1 for r in review_entries
                                      if r["reason"] == REASON_LABEL_CONFLICT),
            "dim_fallback_count": sum(1 for r in review_entries
                                      if r["reason"] == REASON_DIM_FALLBACK),
            "entries":            review_entries,
        }, f, indent=2, default=str)

    logger.info(f"v5 review written → {review_path}")
    return review_path
