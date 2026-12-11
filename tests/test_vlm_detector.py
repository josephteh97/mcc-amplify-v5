"""Unit tests for the VLM detection backend pure helpers (no API, no torch)."""
import json

from backend.services.vlm.detector import (
    nms_merge, bucket_by_type, _tile_items_to_global,
    load_interactive_detections, _norm_type,
)
from backend.services.vlm.gemini import extract_json_array


def test_norm_type_aliases():
    assert _norm_type("Columns") == "column"
    assert _norm_type("beam") == "structural_framing"
    assert _norm_type("core walls") == "core_wall"


def test_nms_merge_dedups_overlaps_per_type():
    dets = [
        {"type": "column", "bbox": [0, 0, 10, 10], "confidence": 0.9},
        {"type": "column", "bbox": [1, 1, 11, 11], "confidence": 0.8},  # overlaps -> dropped
        {"type": "wall", "bbox": [0, 0, 10, 10], "confidence": 1.0},    # diff type -> kept
    ]
    out = nms_merge(dets)
    assert len(out) == 2
    # the higher-confidence column survives
    col = [d for d in out if d["type"] == "column"][0]
    assert col["confidence"] == 0.9


def test_bucket_by_type_order():
    dets = [{"type": "wall", "bbox": [0, 0, 1, 1]},
            {"type": "column", "bbox": [0, 0, 1, 1]},
            {"type": "slab", "bbox": [0, 0, 1, 1]}]
    col, wall, core, sf, stair, lift, slab = bucket_by_type(dets)
    assert len(col) == 1 and len(wall) == 1 and len(slab) == 1
    assert len(core) == len(sf) == len(stair) == len(lift) == 0


def test_extract_json_array_plain_fenced_and_dict():
    assert extract_json_array('[{"a":1}]') == [{"a": 1}]
    assert extract_json_array('```json\n[{"a":1}]\n```') == [{"a": 1}]
    assert extract_json_array('{"detections": [{"a":1}]}', ["detections"]) == [{"a": 1}]
    assert extract_json_array('{"actions": [{"op":"delete"}]}', ["actions"]) == [{"op": "delete"}]
    assert extract_json_array("not json at all") == []
    assert extract_json_array("") == []


def test_tile_items_to_global_maps_normalized_boxes():
    items = [{"label": "column", "box_2d": [100, 200, 300, 400]}]  # ymin,xmin,ymax,xmax 0-1000
    out = _tile_items_to_global(items, x0=500, y0=50, vw=1000, vh=1000)
    assert len(out) == 1
    d = out[0]
    assert d["type"] == "column"
    # xmin=200 -> 200/1000*1000+500 = 700 ; ymin=100 -> 150 ; xmax=400->900 ; ymax=300->350
    assert d["bbox"] == [700.0, 150.0, 900.0, 350.0]
    assert d["center"] == [800.0, 250.0]


def test_tile_items_wall_gets_endpoints_and_thickness():
    items = [{"label": "wall", "box_2d": [500, 0, 520, 1000]}]  # long horizontal strip
    out = _tile_items_to_global(items, 0, 0, 1000, 1000)
    assert out[0]["type"] == "wall"
    assert "endpoints" in out[0] and "thickness" in out[0]


def test_tile_items_skips_malformed():
    items = [{"label": "column"}, {"box_2d": [1, 2, 3, 4]}, {"label": "x", "box_2d": [1, 2]}]
    assert _tile_items_to_global(items, 0, 0, 100, 100) == []


def test_load_interactive_detections_scales_to_target(tmp_path, monkeypatch):
    f = tmp_path / "vlm_detections.json"
    f.write_text(json.dumps({
        "image_size": [1000, 1000],
        "detections": [{"type": "column", "bbox": [100, 100, 200, 200]}],
    }))
    monkeypatch.setenv("VLM_DETECTIONS_FILE", str(f))
    # target render is 2x the authored size -> boxes should double
    out = load_interactive_detections("job123", (2000, 2000))
    assert len(out) == 1
    assert out[0]["bbox"] == [200.0, 200.0, 400.0, 400.0]
    assert out[0]["type"] == "column"


def test_load_interactive_detections_missing_file_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("VLM_DETECTIONS_FILE", str(tmp_path / "nope.json"))
    assert load_interactive_detections("job", (100, 100)) == []
