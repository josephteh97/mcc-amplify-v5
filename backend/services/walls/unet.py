"""Binary wall-segmentation UNet: architecture factory + checkpoint loader.

Vendored from wall-detector's wall_runtime/segmentation/model.py and the
load_segmenter pattern in segmentation/infer.py. The checkpoint is a dict
carrying its own architecture metadata ({encoder_name, in_channels,
state_dict, model_checkpoint_id}); the loader rebuilds the exact architecture
from those keys and strictly loads the weights — a bare state_dict or a key
mismatch raises rather than degrading.

Input convention: grayscale float32 in [0, 1] (`to_float01`); NO ImageNet
normalization — this must match training exactly.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
from loguru import logger


def to_float01(gray: np.ndarray) -> np.ndarray:
    """Normalize a uint8 grayscale image to float32 in [0, 1]."""
    return gray.astype(np.float32) / 255.0


# ── Model-input normalization ────────────────────────────────────────────────
# Ported verbatim from wall-detector's wall_runtime/segmentation/preprocess.py:
# the scheme string IS the version of the constants below. A checkpoint records
# which scheme it was trained under (`norm_scheme`) and inference MUST feed the
# matching one — a mismatch degrades the mask silently instead of crashing.
# Change a mean/std and you must mint a NEW scheme name.
NORM_LEGACY_255 = "legacy255"  # img/255; channel order unchanged (BGR as loaded)
NORM_IMAGENET = "imagenet"     # BGR->RGB, then (x/255 - mean) / std in RGB order
NORM_SCHEMES = (NORM_LEGACY_255, NORM_IMAGENET)
DEFAULT_NORM_SCHEME = NORM_LEGACY_255  # what a checkpoint with no recorded scheme means

# Matches smp.encoders.get_preprocessing_params("resnet34"): RGB, range [0,1], these stats.
IMAGENET_MEAN_RGB = (0.485, 0.456, 0.406)
IMAGENET_STD_RGB = (0.229, 0.224, 0.225)
# Grayscale-ImageNet stats: the unweighted mean of the three channels above, for the
# in_channels=1 stem (smp sums the pretrained conv1 RGB columns). Not luminance-weighted.
IMAGENET_MEAN_GRAY = 0.449
IMAGENET_STD_GRAY = 0.226


def validate_norm_scheme(scheme: str, where: str = "") -> str:
    """Raise unless `scheme` is one known here. Returns it, so callers assign inline."""
    if scheme not in NORM_SCHEMES:
        at = f"{where} declares " if where else ""
        raise ValueError(f"{at}unknown norm_scheme {scheme!r}; expected one of {NORM_SCHEMES}")
    return scheme


def normalize_model_input(img: np.ndarray, scheme: str) -> np.ndarray:
    """uint8 BGR (H,W,3) or grayscale (H,W) -> float32 in the model's input space.

    Returned channel order is the MODEL's: RGB under `imagenet`, unchanged (BGR) under
    `legacy255`. Keep the BGR->RGB swap here, the last step before the tensor — anything
    upstream that reads colour (the HSV phase filters) assumes BGR.
    """
    import cv2

    validate_norm_scheme(scheme)
    if scheme == NORM_LEGACY_255:
        return to_float01(img)
    if img.ndim == 2:
        return (to_float01(img) - IMAGENET_MEAN_GRAY) / IMAGENET_STD_GRAY
    # cv2.cvtColor (not img[..., ::-1]): a reversed slice is negative-strided and
    # torch.from_numpy rejects it.
    arr = to_float01(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
    return (arr - np.asarray(IMAGENET_MEAN_RGB, np.float32)) / np.asarray(IMAGENET_STD_RGB, np.float32)


def to_model_chw(img: np.ndarray, scheme: str) -> np.ndarray:
    """`normalize_model_input` arranged to CHW float32, C-contiguous, no batch dim.

    A 2-D grayscale input becomes (1, H, W). Contiguity matters: both the BGR->RGB swap
    and the transpose produce non-contiguous arrays that torch.from_numpy refuses.
    """
    arr = normalize_model_input(img, scheme)
    chw = arr[None] if arr.ndim == 2 else arr.transpose(2, 0, 1)
    return np.ascontiguousarray(chw, dtype=np.float32)


def sha256_file(path: str | Path) -> str:
    """Chunked SHA256 of a file — shared by the import script and the agent's gate."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_unet(encoder_name: str, in_channels: int = 1, classes: int = 1):
    """Wall UNet (raw logits; per-channel sigmoid applied at inference).

    `classes` is the head width, read back from the checkpoint: 1 is the stroke mask
    alone (the centerline the vectorizer consumes), 2 adds a rectangular mask on
    channel 1. A checkpoint's head must be rebuilt at its own width or the strict load
    fails on `segmentation_head.0.weight` — a good failure, but only if `classes` is recorded.
    """
    import segmentation_models_pytorch as smp

    return smp.Unet(
        encoder_name=encoder_name,
        encoder_weights=None,  # weights come from the checkpoint, not the hub
        in_channels=in_channels,
        classes=classes,
        activation=None,
    )


def pick_device() -> str:
    import torch

    device = "cuda" if torch.cuda.is_available() else "cpu"
    logger.info("Wall UNet inference device: {}", device)
    return device


def load_wall_model(checkpoint_path: str | Path, device: str | None = None):
    """Rebuild the architecture from the checkpoint's own metadata and load weights.

    Returns (model, checkpoint_meta_dict). Raises on any mismatch — callers
    (the agent's phase gate, the import script) decide how the failure surfaces.
    This is the single source of truth for "is this a valid wall checkpoint?".
    """
    import torch

    device = device or pick_device()
    ckpt = torch.load(str(checkpoint_path), map_location=device, weights_only=False)
    if not isinstance(ckpt, dict) or "encoder_name" not in ckpt or "state_dict" not in ckpt:
        raise RuntimeError(
            f"{Path(checkpoint_path).name} is not a valid wall checkpoint: expected a "
            "dict with {encoder_name, state_dict}; got "
            + (f"keys {sorted(ckpt.keys())}" if isinstance(ckpt, dict) else type(ckpt).__name__)
        )

    encoder_name = ckpt["encoder_name"]
    in_channels = int(ckpt.get("in_channels", 1))
    # Both absent on every checkpoint written before two masks / recorded normalization
    # existed — all of those are 1-class legacy255, so they keep running byte-identically.
    # An unknown norm_scheme must fail loudly: a mis-normalized input degrades quietly.
    classes = int(ckpt.get("classes", 1))
    norm_scheme = validate_norm_scheme(
        ckpt.get("norm_scheme", DEFAULT_NORM_SCHEME), f"checkpoint {Path(checkpoint_path).name}"
    )
    net = build_unet(encoder_name, in_channels, classes)
    net.load_state_dict(ckpt["state_dict"], strict=True)
    net.to(device).eval()

    n_params = sum(p.numel() for p in net.parameters())
    logger.info(
        "Wall UNet loaded: smp.Unet({!r}, in_channels={}, classes={}) — {:,} params, "
        "norm_scheme={!r}, checkpoint id {!r}",
        encoder_name, in_channels, classes, n_params, norm_scheme,
        ckpt.get("model_checkpoint_id", "unknown"),
    )
    meta = {
        "encoder_name": encoder_name,
        "in_channels": in_channels,
        "classes": classes,
        "norm_scheme": norm_scheme,
        "model_checkpoint_id": ckpt.get("model_checkpoint_id", "unknown"),
        "device": device,
    }
    return net, meta
