"""VLM-based detection backend (replaces trained YOLO/UNet when
DETECTION_BACKEND=vlm).

Two sources, one output contract (the same detection dicts the YOLO/UNet
agents emit — ``{"id","type","bbox","center","confidence"}`` in ctx.image
pixel space, walls additionally carrying ``endpoints``):

- ``interactive`` — load detections authored by a human/Claude-Code operator
  from ``data/jobs/{job_id}/vlm_detections.json`` (free, no API).
- ``gemini``      — tiled Google Gemini detection (automated backup).

The detector instance is constructed once and shared across concurrent jobs,
so it holds no per-job state: ``job_id`` is always passed as an argument.
"""
from .detector import VlmDetector, bucket_by_type, nms_merge, load_interactive_detections

__all__ = [
    "VlmDetector",
    "bucket_by_type",
    "nms_merge",
    "load_interactive_detections",
]
