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


def sha256_file(path: str | Path) -> str:
    """Chunked SHA256 of a file — shared by the import script and the agent's gate."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_unet(encoder_name: str, in_channels: int = 1):
    """Binary UNet (raw logits; sigmoid applied at inference)."""
    import segmentation_models_pytorch as smp

    return smp.Unet(
        encoder_name=encoder_name,
        encoder_weights=None,  # weights come from the checkpoint, not the hub
        in_channels=in_channels,
        classes=1,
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
    net = build_unet(encoder_name, in_channels)
    net.load_state_dict(ckpt["state_dict"], strict=True)
    net.to(device).eval()

    n_params = sum(p.numel() for p in net.parameters())
    logger.info(
        "Wall UNet loaded: smp.Unet({!r}, in_channels={}) — {:,} params, checkpoint id {!r}",
        encoder_name, in_channels, n_params, ckpt.get("model_checkpoint_id", "unknown"),
    )
    meta = {
        "encoder_name": encoder_name,
        "in_channels": in_channels,
        "model_checkpoint_id": ckpt.get("model_checkpoint_id", "unknown"),
        "device": device,
    }
    return net, meta
