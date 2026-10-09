"""
Admittance rule for columns.

Off-grid and isolated columns are SURFACED FOR REVIEW, never deleted. An
off_grid / isolated flag from CrossElementValidator is a question for the
operator about a column's *position*, not grounds to drop a real column —
the flag rides along on the detection and drives placement_confidence (→
red/yellow in the viewer) and the review queue downstream. This reverses
the earlier off-grid-deletion directive ("place wrongly is worse than
missing one column"): we would rather keep a mis-placed column the operator
can nudge than silently delete real structure.

No geometry fixes are applied; columns are always admitted (clean or flagged).
"""
from __future__ import annotations

from backend.services.intelligence.admittance.context import ElementContext
from backend.services.intelligence.admittance.scoring import Decision, admit


def judge(det: dict, siblings: list[dict], ctx: ElementContext) -> Decision:
    flags = det.get("validation_flags") or []
    if flags:
        # Any CrossElementValidator flag (off-grid, isolated, duplicate) is a
        # question about the column for the operator — keep it and carry the flag
        # through so it is surfaced for review, never removed.
        return admit("flagged_for_review", flags=list(flags))
    return admit("clean")
