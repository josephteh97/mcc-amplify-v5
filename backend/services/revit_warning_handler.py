"""
Revit Warning Handler — deterministic pattern-based correction before the AI fallback.

The orchestrator calls handle_warnings() on every non-final correction attempt.
It matches warning strings against known Revit error patterns and applies surgical
recipe edits without an LLM call.  Any warnings it cannot handle are returned as
*unresolved* so SemanticAnalyzer can take a second pass.

Known patterns handled
──────────────────────
  Fixes (recipe edited / rebuild wanted):
  "cannot keep elements joined"        → remove the framing element whose endpoint
                                         overlaps a column bounding box the most.
  "ExternalEvent" / "Pending"          → Revit modal-dialog state; no recipe fix,
                                         but the rebuild IS the retry — stays a fix.
  "one or more unresolved references"  → family not loaded; remove that element type.
  "the column is too short"            → raise column height to MIN_COLUMN_HEIGHT_MM.
  "highlights elements whose"          → Revit join-highlight alias → same as join error.

  Accepted as benign (no recipe change, no rebuild, no AI):
  "wall is slightly off axis"          → cosmetic sub-degree tilt; the vectorizer's
                                         junction squaring prevents recurrence.
  "identical instances in the same"    → already deduped pre-export.
"""
from __future__ import annotations

import os
import re
from typing import Callable
from loguru import logger

from backend.services.intelligence.recipe_sanitizer import _col_centers

_MIN_COLUMN_HEIGHT_MM: float = float(os.getenv("MIN_COLUMN_HEIGHT_MM", "1000"))

# Singular keywords found in Revit warning text → recipe element-type keys.
# Explicit (no rstrip("s") tricks — "structural_framing" would not singularize)
# and many-to-one ("beam"/"framing", "floor"/"slab" are aliases). The single
# source of truth for warning-text → element-type inference: used here by
# _fix_missing_family and by the orchestrator to scope AI corrections.
WARNING_TYPE_KEYWORDS: dict[str, str] = {
    "wall":    "walls",
    "column":  "columns",
    "framing": "structural_framing",
    "beam":    "structural_framing",
    "stair":   "stairs",
    "lift":    "lifts",
    "slab":    "slabs",
    "floor":   "slabs",
}


def handle_warnings(
    warnings: list[str],
    recipe: dict,
) -> tuple[dict, list[str], list[str], list[str]]:
    """
    Apply deterministic fixes for known Revit warning patterns.

    Mutates *recipe* in place; returns the same object.  The caller (orchestrator)
    already owns an isolated copy — no deepcopy needed here.

    Returns
    -------
    (recipe, applied_actions, accepted, unresolved_warnings)
        applied_actions     — human-readable description of each deterministic fix;
                              the recipe changed (or a rebuild is wanted) → rebuild.
        accepted            — warnings classified benign: recipe untouched and a
                              rebuild would be pointless. If a build produced ONLY
                              accepted warnings, the caller should stop correcting.
        unresolved_warnings — warnings that matched no pattern; pass to SemanticAnalyzer.
    """
    applied:    list[str] = []
    accepted:   list[str] = []
    unresolved: list[str] = []

    # Build column geometry once for all handlers that need it (_fix_join_error).
    col_boxes = _col_centers(recipe)

    for warn in warnings:
        matched = False
        for pattern, accept_msg in _ACCEPT_PATTERNS:
            if pattern.search(warn):
                accepted.append(f"{accept_msg}: {warn}")
                matched = True
                break
        if matched:
            continue

        for pattern, handler in _PATTERNS:
            if pattern.search(warn):
                recipe, action = handler(recipe, warn, col_boxes)
                if action:
                    applied.append(action)
                matched = True
                break

        if not matched:
            unresolved.append(warn)

    if applied:
        logger.info("RevitWarningHandler: {} deterministic fix(es) applied", len(applied))
        for a in applied:
            logger.debug("  • {}", a)
    if accepted:
        logger.info("RevitWarningHandler: {} warning(s) accepted as benign", len(accepted))
        for a in accepted:
            logger.debug("  • {}", a)
    if unresolved:
        logger.info(
            "RevitWarningHandler: {} warning(s) unresolved → passed to AI",
            len(unresolved),
        )

    return recipe, applied, accepted, unresolved


# ── Handlers ──────────────────────────────────────────────────────────────────
# Signature: (recipe, warning_text, col_boxes) → (recipe, action_str | None)

def _fix_join_error(
    recipe: dict,
    warning: str,
    col_boxes: list[tuple[float, float, float, float]],
) -> tuple[dict, str | None]:
    """
    "Cannot keep elements joined" — remove the framing element whose endpoint is
    deepest inside a column bounding box.

    RecipeSanitizer's endpoint-snapping pass should prevent this, but a join error
    can still occur when two columns are very close together.  Removing the
    offending beam is the safe fallback.
    """
    framing = recipe.get("structural_framing", [])
    if not framing:
        logger.debug("_fix_join_error: no structural_framing in recipe — skipping")
        return recipe, None

    worst_idx:   int | None = None
    worst_score: float      = 0.0

    for i, beam in enumerate(framing):
        for pt_key in ("start_point", "end_point"):
            pt = beam.get(pt_key, {})
            px = float(pt.get("x", 0.0))
            py = float(pt.get("y", 0.0))
            for cx, cy, hw, hd in col_boxes:
                # Skip entirely-outside boxes without computing overlap
                if abs(px - cx) >= hw or abs(py - cy) >= hd:
                    continue
                score = min(hw - abs(px - cx), hd - abs(py - cy))
                if score > worst_score:
                    worst_score = score
                    worst_idx   = i

    if worst_idx is not None:
        removed = framing.pop(worst_idx)
        recipe["structural_framing"] = framing
        sp = removed.get("start_point", {})
        ep = removed.get("end_point",   {})
        return recipe, (
            f"framing[{worst_idx}] removed — endpoint {worst_score:.0f} mm inside column; "
            f"span ({sp.get('x',0):.0f},{sp.get('y',0):.0f})→"
            f"({ep.get('x',0):.0f},{ep.get('y',0):.0f}) mm"
        )

    # Pattern matched but no overlapping beam found — let AI handle it.
    logger.warning(
        "RevitWarningHandler: join-error pattern matched but no "
        "overlapping framing endpoint found — warning passed to AI"
    )
    return recipe, None


def _fix_transient(
    recipe: dict,
    warning: str,
    col_boxes: list[tuple[float, float, float, float]],
) -> tuple[dict, str | None]:
    # No recipe change is possible — Revit has a modal dialog open.
    # The 25 s base back-off in RevitClient gives the user time to dismiss it.
    logger.warning(
        "RevitWarningHandler: ExternalEvent/Pending — Revit may have a modal dialog open. "
        "Dismiss it in Revit then the next retry will succeed.  No recipe change made."
    )
    return recipe, "ExternalEvent/Pending: transient Revit state — no recipe fix; retry will proceed"


def _fix_missing_family(
    recipe: dict,
    warning: str,
    col_boxes: list[tuple[float, float, float, float]],
) -> tuple[dict, str | None]:
    lower = warning.lower()
    for keyword, key in WARNING_TYPE_KEYWORDS.items():
        if keyword in lower or key in lower:
            count_before = len(recipe.get(key, []))
            if count_before:
                recipe[key] = []
                return recipe, (
                    f"missing-family: cleared {count_before} {key} entry/entries "
                    "— family RFA not in project"
                )
    return recipe, None


def _fix_short_column(
    recipe: dict,
    warning: str,
    col_boxes: list[tuple[float, float, float, float]],
) -> tuple[dict, str | None]:
    patched = 0
    for col in recipe.get("columns", []):
        h = float(col.get("height", _MIN_COLUMN_HEIGHT_MM))
        if h < _MIN_COLUMN_HEIGHT_MM:
            col["height"] = _MIN_COLUMN_HEIGHT_MM
            patched += 1
    if patched:
        return recipe, (
            f"short-column: raised height to {_MIN_COLUMN_HEIGHT_MM:.0f} mm "
            f"on {patched} column(s)"
        )
    return recipe, None


# ── Accepted-as-benign registry ──────────────────────────────────────────────
# Pattern → short accept message. Checked BEFORE the fix patterns: the recipe
# is never modified and the warning never reaches the AI. If a build returns
# ONLY accepted warnings, the orchestrator stops the correction loop — there
# is nothing to rebuild for.
_ACCEPT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"slightly off axis", re.I),
     "off-axis: cosmetic sub-degree wall tilt — vectorizer squaring prevents recurrence"),
    (re.compile(r"identical.*instance|instance.*identical", re.I),
     "identical-instances: pre-export dedup already applied"),
]

# ── Pattern → handler registry ────────────────────────────────────────────────
# Defined after the handler functions so function references resolve correctly.
# Tried in order; first match wins.
_PATTERNS: list[tuple[re.Pattern, Callable]] = [
    (re.compile(r"cannot (be )?kept? (elements )?joined|cannot keep.*joined|"
                r"highlights elements whose.*join", re.I),   _fix_join_error),
    (re.compile(r"ExternalEvent.*[Pp]ending|event.*rejected.*pending", re.I), _fix_transient),
    (re.compile(r"unresolved references?|missing.*family|family.*not.*load", re.I), _fix_missing_family),
    (re.compile(r"column is too short|too short to",         re.I),   _fix_short_column),
]
