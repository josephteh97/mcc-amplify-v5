"""Mesh-name contract: every selectable element prefix the glTF exporter emits
must be parseable by the frontend ELEMENT_NAME_RE, or click-to-highlight no-ops.

This guards the cross-language drift that left beams (beam_ vs structural_framing_)
and openings (door_/window_ vs opening_) silently unselectable in the viewer.
grid_/joint_ are decorative overlays and intentionally NOT selectable.
"""
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_EXPORTER = _REPO / "backend/services/exporters/gltf_exporter.py"
_COLUMN_MESH = _REPO / "backend/services/columns/mesh.py"
_MESHNAMES_JS = _REPO / "frontend/src/constants/meshNames.js"

# Element mesh prefixes that must be click-selectable in the 3D viewer.
SELECTABLE_PREFIXES = ["column", "wall", "core_wall", "slab", "structural_framing", "door", "window"]


def _frontend_regex():
    src = _MESHNAMES_JS.read_text()
    m = re.search(r"ELEMENT_NAME_RE\s*=\s*/(.+?)/", src)
    assert m, "ELEMENT_NAME_RE not found in meshNames.js"
    return re.compile(m.group(1))


def _exporter_emitted_prefixes():
    src = _EXPORTER.read_text() + _COLUMN_MESH.read_text()
    return set(re.findall(r'geom_name=f"([a-z_]+?)_\{', src))


def test_frontend_regex_accepts_every_selectable_prefix():
    rx = _frontend_regex()
    for prefix in SELECTABLE_PREFIXES:
        assert rx.match(f"{prefix}_0"), f"ELEMENT_NAME_RE rejects {prefix}_0"


def test_exporter_emits_every_selectable_prefix():
    emitted = _exporter_emitted_prefixes()
    for prefix in SELECTABLE_PREFIXES:
        assert prefix in emitted, f"exporter emits no {prefix}_<idx> mesh (renamed?)"
