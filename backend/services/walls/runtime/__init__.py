"""wall-detector's current vectorizer, vendored (see `pipeline.py` for why and how it is kept in sync)."""
from backend.services.walls.runtime.config import RuntimeConfig
from backend.services.walls.runtime.pipeline import vectorize_mask

__all__ = ["RuntimeConfig", "vectorize_mask"]
