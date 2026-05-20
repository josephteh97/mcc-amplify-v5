"""Transitional re-export shim for backend/services/columns/pair_policy.py.

Phase 1 of the column-consolidation refactor moved the column pair-policy
into the new `services/columns/` package. This module keeps the old
import path live until Phase 6 deletes it. Update callers to import from
`backend.services.columns.pair_policy` and remove this file once nothing
references the old path.
"""
from backend.services.columns.pair_policy import *  # noqa: F401,F403
