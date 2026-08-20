"""Revit ElementId → recipe stamping (revit_client helpers).

The add-in returns, per build, each created element's Revit ElementId in recipe
order (gzip+base64'd in a header, because thousands of ids overflow the client's
16 KB header-block limit). These helpers decode that and stamp `revit_id` onto
the recipe so the UI can resolve a Revit warning id (e.g. 210445) to its mesh.

Pinned here: the header round-trips, -1 (skipped) never stamps, index alignment
holds against the recipe arrays, and a missing/garbage header degrades to a
no-op rather than breaking the build.
"""
import base64
import gzip
import json

from backend.services.revit_client import (
    _parse_element_ids_header, _stamp_revit_ids,
)


def _encode(id_map: dict) -> dict:
    """Build the headers the add-in would send for this id map."""
    payload = base64.b64encode(gzip.compress(json.dumps(id_map).encode())).decode()
    return {
        "x-revit-element-ids": payload,
        "x-revit-element-ids-encoding": "gzip+base64",
    }


def test_parse_roundtrip():
    id_map = {"columns": [210001, -1, 210003], "walls": [211000, 211001]}
    assert _parse_element_ids_header(_encode(id_map)) == id_map


def test_parse_absent_header_is_empty():
    assert _parse_element_ids_header({}) == {}


def test_parse_garbage_is_empty_not_raise():
    assert _parse_element_ids_header({
        "x-revit-element-ids": "not-base64-!!",
        "x-revit-element-ids-encoding": "gzip+base64",
    }) == {}


def test_stamp_aligns_by_index_and_skips_minus_one(tmp_path):
    recipe = {
        "columns": [{"id": "c0"}, {"id": "c1"}, {"id": "c2"}],
        "walls":   [{"id": "w0"}, {"id": "w1"}],
        "structural_framing": [{"id": "b0"}],
    }
    path = tmp_path / "tx.json"
    path.write_text(json.dumps(recipe))

    id_map = {
        "columns": [210001, -1, 210003],   # middle one skipped
        "walls":   [211000, 211001],
        "structural_framing": [212000],
    }
    n = _stamp_revit_ids(str(path), id_map)
    assert n == 5

    out = json.loads(path.read_text())
    assert out["columns"][0]["revit_id"] == 210001
    assert "revit_id" not in out["columns"][1]      # -1 leaves it unstamped
    assert out["columns"][2]["revit_id"] == 210003
    assert out["walls"][1]["revit_id"] == 211001
    assert out["structural_framing"][0]["revit_id"] == 212000


def test_stamp_empty_map_is_noop(tmp_path):
    path = tmp_path / "tx.json"
    path.write_text(json.dumps({"columns": [{"id": "c0"}]}))
    before = path.read_text()
    assert _stamp_revit_ids(str(path), {}) == 0
    assert path.read_text() == before  # file untouched


def test_stamp_non_dict_element_skipped_not_break(tmp_path):
    # A stray non-dict in the middle of an array must be skipped, and the dict
    # elements AFTER it must still get stamped (continue, not break).
    path = tmp_path / "tx.json"
    path.write_text(json.dumps({
        "walls": [{"id": "w0"}, None, {"id": "w2"}],
    }))
    n = _stamp_revit_ids(str(path), {"walls": [211000, 211001, 211002]})
    assert n == 2                                   # w0 and w2, None skipped
    out = json.loads(path.read_text())
    assert out["walls"][0]["revit_id"] == 211000
    assert out["walls"][1] is None                  # untouched
    assert out["walls"][2]["revit_id"] == 211002    # NOT lost to an early break


def test_stamp_extra_ids_dont_overrun_recipe(tmp_path):
    # More ids than elements (recipe truncated after build) → stamp what fits,
    # never IndexError.
    path = tmp_path / "tx.json"
    path.write_text(json.dumps({"columns": [{"id": "c0"}]}))
    n = _stamp_revit_ids(str(path), {"columns": [210001, 210002, 210003]})
    assert n == 1
    assert json.loads(path.read_text())["columns"][0]["revit_id"] == 210001
