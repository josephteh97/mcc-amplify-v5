"""Column Revit type-name builder — must match the C# add-in's
GetOrDuplicateSizedType or families silently proliferate.

`importorskip` because columns.geometry imports geometry_generator (numpy etc.)
at module load; skip rather than redden the suite if a heavy dep is absent.
"""
import pytest

geometry = pytest.importorskip("backend.services.columns.geometry")


def test_rectangular_symbol_keeps_annotation_order_and_prefix():
    assert geometry.format_column_symbol("rectangular", 565, 800, "C2") == "C2 565x800mm"


def test_rectangular_symbol_without_type_mark():
    assert geometry.format_column_symbol("rectangular", 800, 565) == "800x565mm"


def test_circular_symbol():
    assert geometry.format_column_symbol("circular", 600, 600, "C9") == "C9 Φ600"


def test_rect_type_name_prefers_annotation_dims():
    # physical width-along-X is 800, but the consultant annotation 390x800 wins
    assert geometry.rect_type_name(800, 565, "C1", annot_x=390, annot_y=800) == "C1 390x800mm"


def test_rect_type_name_falls_back_to_physical():
    assert geometry.rect_type_name(800, 565, "C1") == "C1 800x565mm"
