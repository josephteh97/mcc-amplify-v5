"""Column flag taxonomy + idempotent mark/unmark helpers.

These three flags drive cross-cutting downstream behaviour:
  • the post-stamp drop filter (which columns survive)
  • glTF mesh colour (red / amber / grey)
  • the EditPanel review queue

The frontend mirrors these string values in
`frontend/src/constants/flags.js`. Rename one side → rename the other.
"""

__all__ = [
    "FLAG_REVIEW_REQUIRED",
    "FLAG_OVERALL_LABELLED",
    "FLAG_DIM_FALLBACK",
    "mark_review",
    "mark_overall_labelled",
    "mark_dim_fallback",
    "unmark_dim_fallback",
]


# Stamped on column entries whose YOLO bbox does not inscribe the nearest
# grid intersection — surfaces them for human review in the 3D viewer
# (rendered in a distinct colour by the glTF exporter).
FLAG_REVIEW_REQUIRED: str = "review_required"

# Stamped on column entries whose -00 column_annotator already supplied a
# real type_mark. Enlarged extraction is a dimension fallback, not a
# gate — a column carrying this flag survives the post-stamp drop filter
# in _v5_stamp_columns even when no enlarged page confirmed it.
FLAG_OVERALL_LABELLED: str = "overall_labelled"

# Stamped on column entries whose dimension came from the safe structural
# default (Pass 5 of column_annotator: no nearby dim text, no schedule
# match, vision LLM exhausted or empty). The column is placed at the
# correct location but its size is a guess — the operator must confirm
# it in the review queue before the Revit recipe is trusted.
FLAG_DIM_FALLBACK: str = "dim_fallback"


def _mark_flag(col: dict, flag: str) -> None:
    """Idempotently append `flag` to a recipe column's flag list."""
    flags = col.setdefault("flags", [])
    if flag not in flags:
        flags.append(flag)


def _unmark_flag(col: dict, flag: str) -> None:
    """Idempotently remove `flag` from a recipe column's flag list."""
    flags = col.get("flags")
    if flags and flag in flags:
        col["flags"] = [f for f in flags if f != flag]


def mark_review(col: dict) -> None:
    _mark_flag(col, FLAG_REVIEW_REQUIRED)


def mark_overall_labelled(col: dict) -> None:
    _mark_flag(col, FLAG_OVERALL_LABELLED)


def mark_dim_fallback(col: dict) -> None:
    _mark_flag(col, FLAG_DIM_FALLBACK)


def unmark_dim_fallback(col: dict) -> None:
    _unmark_flag(col, FLAG_DIM_FALLBACK)
