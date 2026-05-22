"""Per-column placement-confidence score and tunable weights.

Stamped only on flagged columns; clean columns are implicit 1.0. Surfaced
in transaction.json per-column and in review.json `entries[].details` so
the EditPanel can sort by it. Frontend mirror of the field name lives in
`frontend/src/constants/flags.js`.
"""

from backend.services.columns.flags import (
    FLAG_REVIEW_REQUIRED,
    FLAG_DIM_FALLBACK,
)


# Key under which placement_confidence is stamped on flagged column dicts,
# emitted into review.json entries, and (later) sorted on in the EditPanel.
KEY_PLACEMENT_CONFIDENCE: str = "placement_confidence"

# Colour-bucket thresholds + names. Drive the glTF column colour and the
# review-banner row tint (mirrored on the frontend at `constants/flags.js`).
# Boundary at 0.98 (not 1.0) lets a near-perfect score read as clean even
# when one minor signal is absent.
PC_BUCKET_RED_MAX:    float = 0.80
PC_BUCKET_YELLOW_MAX: float = 0.98

# Bucket name strings are the cross-language contract: they key
# `_BUCKET_RGBA` in mesh.py and `ROW_STYLE` on the frontend. Rename here
# → rename `frontend/src/constants/flags.js` in the same diff.
PC_BUCKET_RED:    str = "red"
PC_BUCKET_YELLOW: str = "yellow"
PC_BUCKET_GREY:   str = "grey"


def placement_bucket(pc: float | None) -> str:
    """Map a 0..1 placement_confidence to a bucket name. Any non-numeric
    input (including None) collapses to grey, matching the frontend
    `placementBucket` helper's null branch."""
    try:
        score = float(pc)
    except (TypeError, ValueError):
        return PC_BUCKET_GREY
    if score < PC_BUCKET_RED_MAX:
        return PC_BUCKET_RED
    if score < PC_BUCKET_YELLOW_MAX:
        return PC_BUCKET_YELLOW
    return PC_BUCKET_GREY

# Weights for the five-term placement_confidence formula. Promoted out of
# the function body so retuning is a single-line diff with a clear audit
# trail. They sum to 1.0; YOLO dominates because detector confidence is
# the strongest single discriminator between real columns and graphic
# misreads on the test fixtures.
_PC_WEIGHT_YOLO:   float = 0.35
_PC_WEIGHT_SNAP:   float = 0.20
_PC_WEIGHT_ANCHOR: float = 0.20
_PC_WEIGHT_DIM:    float = 0.15
_PC_WEIGHT_LABEL:  float = 0.10
# YOLO confidence is missing for cross-page-mapper-promoted orphans (YOLO
# never saw them); 0.5 is the neutral prior so they're not penalised below
# nor credited above what the other four terms say.
_PC_DEFAULT_YOLO:  float = 0.5


def placement_confidence(
    col: dict,
    *,
    nearest_mm: float | None,
    bay_mm:     float = 8400.0,
) -> float:
    """0..1 score for "how much should the reviewer trust this column's
    placement?". Computed only for flagged columns; the clean rest are
    implicit 1.0. Blends five signals already on the recipe column:

      • YOLO detector confidence (primary signal)
      • silhouette snap to grid (review_required absent → 1, else 0)
      • proximity to nearest slanted column-callout anchor,
        linearly fading 1→0 across one bay
      • has a real dimension (FLAG_DIM_FALLBACK absent → 1, else 0)
      • has a type_mark label
    """
    flags = set(col.get("flags") or [])

    yolo = col.get("confidence")
    yolo_s = float(yolo) if isinstance(yolo, (int, float)) else _PC_DEFAULT_YOLO

    snap_s  = 0.0 if FLAG_REVIEW_REQUIRED in flags else 1.0
    dim_s   = 0.0 if FLAG_DIM_FALLBACK    in flags else 1.0
    label_s = 1.0 if col.get("type_mark")          else 0.0

    if nearest_mm is None:
        anchor_s = 0.0
    else:
        anchor_s = max(0.0, 1.0 - float(nearest_mm) / max(bay_mm, 1.0))

    score = (
        _PC_WEIGHT_YOLO   * yolo_s
        + _PC_WEIGHT_SNAP   * snap_s
        + _PC_WEIGHT_ANCHOR * anchor_s
        + _PC_WEIGHT_DIM    * dim_s
        + _PC_WEIGHT_LABEL  * label_s
    )
    return round(max(0.0, min(1.0, score)), 3)
