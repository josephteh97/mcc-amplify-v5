"""A position is read off the printed bays; only a SIZE may come from a ratio.

The ruling, and the reason for it: a px/mm ratio is a measurement and is subject
to error, where a bay is a figure printed on the drawing in black and white. So
`start_point`, `end_point` and `center` go through `pixel_to_world`, and
`pixels_per_mm` is confined to wall thickness and opening width/height — which
is temporary, and the only place a ratio survives at all.

A source-reading test rather than a behavioural one, because the failure it
guards is a coordinate that looks perfectly reasonable: on job d1bf265f the
grid-derived Y positions were wrong by up to 8x and every number downstream
still had the right units and the right sign.
"""
import re
from pathlib import Path

GEOM = Path(__file__).resolve().parent.parent / "backend" / "services" / "geometry_generator.py"
# A guard produces no value, so it is not a use. Everything else naming the
# ratio must be producing a size.
ALLOWED = ("thickness", "width", "height", "px_per_mm = ", "px_per_mm_x",
           "px_per_mm_y", "px_per_mm > 0", "px_per_mm > 0.0")


def _code_lines(path: Path):
    """Source with comments and docstrings stripped, so prose about the rule
    cannot satisfy the rule."""
    # Blank the docstrings rather than delete them, so reported line numbers
    # still point at the real file. (This test's first draft deleted them and
    # named line 296 for a line that lives at 355.)
    text = re.sub(r'""".*?"""', lambda m: "\n" * m.group(0).count("\n"),
                  path.read_text(), flags=re.S)
    for i, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0]
        if code.strip():
            yield i, code


def test_every_ratio_use_in_geometry_generator_is_a_size():
    offenders = [
        (i, line.strip())
        for i, line in _code_lines(GEOM)
        if "px_per_mm" in line and not any(w in line for w in ALLOWED)
    ]
    assert not offenders, (
        "a ratio may only produce a size; these lines use px_per_mm for "
        f"something else: {offenders}"
    )


def test_the_rule_has_something_to_check():
    """A count assertion, so the test cannot pass by matching nothing — which is
    how it would silently stop guarding if the file were renamed or restructured."""
    uses = [i for i, line in _code_lines(GEOM) if "px_per_mm" in line]
    assert len(uses) >= 4, f"expected the known ratio uses, found {len(uses)}"


def test_positions_are_built_from_the_grid_not_a_ratio():
    code = "\n".join(line for _, line in _code_lines(GEOM))
    for field in ('"start_point"', '"end_point"'):
        assert field in code
    # every wall endpoint is assigned from _px_to_world's output
    assert re.search(r"sx_mm,\s*sy_mm\s*=\s*self\._px_to_world", code)
    assert re.search(r"ex_mm,\s*ey_mm\s*=\s*self\._px_to_world", code)
