#!/usr/bin/env python3
"""
Wall UNet Checkpoint Import — provenance-tracked transfer from the training repo.

Training and labeling live in the standalone wall-detector project; v5 only
runs inference. This script copies the newest trained checkpoint into
backend/ml/weights/ and records where it came from, so the pipeline's
wall-detection phase gate can verify the file before every run.

Usage (run from the project root):
    python scripts/import_wall_checkpoint.py
    python scripts/import_wall_checkpoint.py --source ~/Documents/wall-detector/models

Output (all local-only — every file in ml/weights/ is gitignored):
    backend/ml/weights/wall_unet.pt         — the checkpoint (copied verbatim)
    backend/ml/weights/wall_unet.meta.json  — provenance: source path/mtime,
                                              SHA256, import timestamp, and the
                                              checkpoint's architecture metadata
    backend/ml/weights/sam_*.pth            — synced alongside when present in
                                              the source dir (wall labeling
                                              tooling; not loaded by the pipeline)

The checkpoint must be a dict with at least {encoder_name, state_dict} whose
state_dict rebuilds and strictly loads into smp.Unet — anything else is a
hard failure and nothing is written.

A `*_last` file is REFUSED (override with --allow-last). The trainer writes two
checkpoints per run — the best-F1 one and the final epoch — differing by one word
in a ~98 MB filename, and this pipeline has already run a whole job on the wrong
one: `wall_unet.meta.json` recorded a source of `wall_unet_resnet34_last.zip`.
GeometryStudio's "Save the trained model…" export deliberately never copies the
`_last` sibling for the same reason; this is the other half of that guard.

When a `model.json` sits beside the checkpoint (a GeometryStudio export folder),
its `checkpointSha256` is VERIFIED before anything is copied, and its metrics are
carried into the provenance file — so the receiving box can answer "how good is
this model" without the training repo.
"""

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.walls.unet import sha256_file  # noqa: E402

WEIGHTS_DIR = PROJECT_ROOT / "backend" / "ml" / "weights"
DEFAULT_SOURCE = Path.home() / "Documents" / "wall-detector" / "models"


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def sync_sam_weights(source_dir: Path) -> None:
    """Copy SAM weights (wall labeling tooling) into ml/weights when present.

    Advisory only — SAM is never loaded by the v5 pipeline, so absence is a
    note, not a failure. Keeps all wall-related weights in the one canonical
    weights folder.
    """
    sams = sorted(source_dir.glob("sam_*.pth"))
    if not sams:
        print("No sam_*.pth in source dir — skipping SAM sync")
        return
    for sam in sams:
        dest = WEIGHTS_DIR / sam.name
        src_stat = sam.stat()
        # copy2 preserves mtime, so size+mtime equality means "same file" —
        # cheap (two stats) yet catches a replaced source, unlike size alone.
        if dest.exists():
            dst_stat = dest.stat()
            if (dst_stat.st_size, dst_stat.st_mtime) == (src_stat.st_size, src_stat.st_mtime):
                print(f"SAM already in place: {dest.name}")
                continue
        shutil.copy2(sam, dest)
        print(f"Synced SAM weight -> {dest} ({src_stat.st_size / 1e6:.1f} MB)")


LAST_EPOCH_MARKER = "_last"


def is_last_epoch(path: Path) -> bool:
    """The final-epoch sibling, whatever extension it arrived with.

    Matched on the STEM, not the whole name: the file that got imported by
    mistake was `wall_unet_resnet34_last.zip` — torch's zip serialisation
    downloaded under its archive extension — and an `endswith("_last.pt")`
    test would have waved it straight through."""
    return path.stem.endswith(LAST_EPOCH_MARKER)


def newest_checkpoint(source_dir: Path, pattern: str, allow_last: bool) -> Path:
    if not source_dir.is_dir():
        fail(f"source directory not found: {source_dir}")
    candidates = sorted(source_dir.glob(pattern), key=lambda p: p.stat().st_mtime)
    if not candidates:
        fail(f"no checkpoint matching {pattern!r} found in {source_dir}")
    if not allow_last:
        kept = [c for c in candidates if not is_last_epoch(c)]
        if not kept:
            fail(f"the only checkpoint in {source_dir} is a final-epoch one "
                 f"({candidates[-1].name}). The best-F1 checkpoint is the one to "
                 f"deploy — get it from GeometryStudio's \"Save the trained "
                 f"model…\" export, or pass --allow-last if you mean it.")
        if len(kept) != len(candidates):
            skipped = [c.name for c in candidates if is_last_epoch(c)]
            print(f"Skipping final-epoch checkpoint(s): {', '.join(skipped)}")
        candidates = kept
    return candidates[-1]


def validate_checkpoint(path: Path) -> dict:
    """Prove the checkpoint rebuilds + strictly loads, using the exact loader
    the pipeline agent uses (single source of truth in walls/unet.py).

    Returns the architecture metadata for the meta file.
    """
    from backend.services.walls.unet import load_wall_model

    try:
        model, meta = load_wall_model(path, device="cpu")
    except Exception as e:
        fail(str(e))

    n_params = sum(p.numel() for p in model.parameters())
    print(f"Validated: smp.Unet({meta['encoder_name']!r}, "
          f"in_channels={meta['in_channels']}, classes={meta['classes']}), "
          f"{n_params:,} params, norm_scheme={meta['norm_scheme']!r}")
    return {k: meta[k] for k in
            ("encoder_name", "in_channels", "classes", "norm_scheme", "model_checkpoint_id")}


def export_provenance(src: Path, digest: str) -> dict:
    """Metrics + integrity from a GeometryStudio export folder, when there is one.

    `model.json` is written by TrainedModelExport at save time and carries the
    checkpoint's own SHA-256. Verifying it here is the only place in this repo
    that can catch a checkpoint truncated in transit — the agent's gate compares
    the file against the meta THIS script wrote, so a bad copy imported cleanly
    would be verified against its own corruption forever after.

    Absent (a bare checkpoint from the training repo) is normal, not an error.
    """
    manifest = src.parent / "model.json"
    if not manifest.exists():
        return {}
    try:
        m = json.loads(manifest.read_text())
    except (OSError, ValueError) as e:
        print(f"WARNING: {manifest} is unreadable ({e}) — importing without its metrics")
        return {}
    recorded = m.get("checkpointSha256")
    if recorded and recorded.lower() != digest.lower():
        fail(f"{src.name} does not match the SHA-256 in {manifest.name}: the file is "
             f"{digest[:16]}…, the export recorded {str(recorded)[:16]}… — the copy is "
             f"damaged or the two files are from different runs")
    if recorded:
        print(f"Verified against {manifest.name}: SHA-256 matches the studio export")
    return {k: m[k] for k in ("runId", "bestF1", "bestIou", "evalTiles", "trainTiles",
                              "evalDigest", "appVersion", "exportedUtc") if k in m}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                        help=f"directory holding trained checkpoints (default: {DEFAULT_SOURCE})")
    parser.add_argument("--pattern", default="*.pt",
                        help="glob for checkpoint files (default: *.pt)")
    parser.add_argument("--allow-last", action="store_true",
                        help="import a final-epoch (*_last) checkpoint anyway")
    args = parser.parse_args()

    source = args.source.expanduser()
    src = newest_checkpoint(source, args.pattern, args.allow_last)
    print(f"Newest checkpoint: {src} "
          f"(mtime {datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec='seconds')})")

    arch_meta = validate_checkpoint(src)

    WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = WEIGHTS_DIR / "wall_unet.pt"
    shutil.copy2(src, dest)
    digest = sha256_file(dest)

    meta = {
        "source_path": str(src),
        "source_mtime": datetime.fromtimestamp(src.stat().st_mtime,
                                               tz=timezone.utc).isoformat(),
        "sha256": digest,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        **arch_meta,
        **export_provenance(src, digest),
    }
    meta_path = WEIGHTS_DIR / "wall_unet.meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")

    print(f"Imported -> {dest} ({dest.stat().st_size / 1e6:.1f} MB)")
    print(f"Provenance -> {meta_path}")
    print(f"SHA256: {digest}")

    sync_sam_weights(source)


if __name__ == "__main__":
    main()
