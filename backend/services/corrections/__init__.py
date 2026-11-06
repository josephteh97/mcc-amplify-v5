"""Human-guided correction apply layer.

A pure (no I/O, no DB) recipe-editing core the conversational corrector uses:
an engine (Claude Code operator, or Gemini) turns a natural-language
instruction into one or more structured `actions`; `apply_correction` mutates
the recipe; the caller (the /correct endpoint) then logs to corrections.db and
calls `orchestrator.rebuild_gltf`.
"""
from .apply import (
    apply_correction,
    apply_corrections,
    CorrectionError,
    TYPE_TO_ARRAY,
)

__all__ = ["apply_correction", "apply_corrections", "CorrectionError", "TYPE_TO_ARRAY"]
