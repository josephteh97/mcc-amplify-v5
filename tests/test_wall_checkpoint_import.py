"""The import script's two guards: refuse the final-epoch file, verify the export's SHA.

Both mutation-checked. Loaded by path because `scripts/` is not a package — the
alternative is an `__init__.py` that exists only to make a test importable.
"""
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "import_wall_checkpoint",
    Path(__file__).resolve().parent.parent / "scripts" / "import_wall_checkpoint.py")
imp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(imp)


@pytest.mark.parametrize("name", [
    "wall_unet_resnet34_last.pt",
    "wall_unet_resnet34_last.zip",      # what actually got imported by mistake
    "wall_unet_last.pt",
])
def test_a_final_epoch_checkpoint_is_recognised_whatever_it_is_called(name):
    assert imp.is_last_epoch(Path(name))


@pytest.mark.parametrize("name", [
    "wall_unet_resnet34.pt",
    "wall_unet.pt",
    "wall_unet_lastest.pt",             # not the marker, merely starts like it
])
def test_a_best_f1_checkpoint_is_never_mistaken_for_the_last_epoch(name):
    assert not imp.is_last_epoch(Path(name))


def test_the_last_epoch_file_is_skipped_when_a_real_one_is_there(tmp_path):
    import os

    best = tmp_path / "wall_unet_resnet34.pt"
    best.write_bytes(b"best")
    (tmp_path / "wall_unet_resnet34_last.pt").write_bytes(b"last")
    os.utime(best, (10 ** 9, 10 ** 9))   # the best one is now the OLDER file,
                                         # so only the exclusion can pick it
    assert imp.newest_checkpoint(tmp_path, "*.pt", allow_last=False).name \
        == "wall_unet_resnet34.pt"
    assert imp.newest_checkpoint(tmp_path, "*.pt", allow_last=True).name \
        == "wall_unet_resnet34_last.pt"


def test_a_folder_holding_only_a_last_epoch_file_is_refused(tmp_path):
    (tmp_path / "wall_unet_resnet34_last.pt").write_bytes(b"last")
    with pytest.raises(SystemExit) as e:
        imp.newest_checkpoint(tmp_path, "*.pt", allow_last=False)
    assert e.value.code == 1


def test_a_studio_export_whose_sha_disagrees_is_refused(tmp_path):
    """THE ONE THAT MATTERS. The agent's own gate compares the deployed file
    against the meta THIS script wrote — so a checkpoint truncated in transit,
    imported cleanly, is verified against its own corruption every run after."""
    ckpt = tmp_path / "wall_unet_resnet34.pt"
    ckpt.write_bytes(b"weights")
    (tmp_path / "model.json").write_text(json.dumps({"checkpointSha256": "deadbeef" * 8}))
    with pytest.raises(SystemExit) as e:
        imp.export_provenance(ckpt, "cafebabe" * 8)
    assert e.value.code == 1


def test_a_matching_export_contributes_its_metrics(tmp_path):
    ckpt = tmp_path / "wall_unet_resnet34.pt"
    ckpt.write_bytes(b"weights")
    digest = "ab" * 32
    (tmp_path / "model.json").write_text(json.dumps({
        "checkpointSha256": digest.upper(),          # case must not matter
        "runId": "20260817-044253", "bestF1": 0.9624, "bestIou": 0.9295,
        "evalTiles": 86, "trainTiles": 162, "somethingElse": "not carried",
    }))
    out = imp.export_provenance(ckpt, digest)
    assert out["bestF1"] == 0.9624 and out["evalTiles"] == 86
    assert "somethingElse" not in out


def test_a_bare_checkpoint_with_no_export_manifest_is_fine(tmp_path):
    ckpt = tmp_path / "wall_unet.pt"
    ckpt.write_bytes(b"weights")
    assert imp.export_provenance(ckpt, "ab" * 32) == {}
