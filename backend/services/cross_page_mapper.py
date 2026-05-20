"""Transitional re-export shim for backend/services/columns/cross_page_mapper.py.

Phase 1 of the column-consolidation refactor moved the column cross-page
mapper into the new `services/columns/` package. This module keeps the
old import path live until Phase 6 deletes it. Update callers to import
from `backend.services.columns.cross_page_mapper` and remove this file
once nothing references the old path.
"""
from backend.services.columns.cross_page_mapper import *  # noqa: F401,F403
