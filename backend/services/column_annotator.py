"""Transitional re-export shim for backend/services/columns/annotator.py.

Phase 1 of the column-consolidation refactor moved the 5-pass column
annotator into the new `services/columns/` package. This module keeps
the old import path live until Phase 6 deletes it. Update callers to
import from `backend.services.columns.annotator` and remove this file
once nothing references the old path.
"""
from backend.services.columns.annotator import *  # noqa: F401,F403
from backend.services.columns.annotator import _BEAM_MARK_PREFIX  # noqa: F401
