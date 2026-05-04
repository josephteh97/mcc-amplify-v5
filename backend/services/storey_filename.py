"""
Parses and validates the v5 5-PDF upload set per storey.

A v5 upload is a *batch* of five PDFs whose filenames follow:
    <stem>-00.pdf   # overall plan       (v4's existing input)
    <stem>-01.pdf   # enlarged: upper-left  quadrant
    <stem>-02.pdf   # enlarged: upper-right quadrant
    <stem>-03.pdf   # enlarged: lower-left  quadrant
    <stem>-04.pdf   # enlarged: lower-right quadrant

`<stem>` is the storey identifier — anything except a literal `-NN`. For
the day-one fixture: `TGCH-TD-S-200-L3` (storey "L3") with five files
`TGCH-TD-S-200-L3-{00,01,02,03,04}.pdf`.

If any of the five is missing, or filenames disagree on the storey stem,
or any file isn't a `.pdf`, the validator raises ValueError with a
human-readable explanation — strict mode per the spec, never partial.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

REQUIRED_SUFFIXES: tuple[int, ...] = (0, 1, 2, 3, 4)
PAGE_REGION_MAP: dict[int, str] = {
    0: "overall",
    1: "upper-left",
    2: "upper-right",
    3: "lower-left",
    4: "lower-right",
}

_FILENAME_RE = re.compile(r"^(?P<stem>.+)-(?P<suffix>\d{2})\.pdf$", re.IGNORECASE)


@dataclass
class ParsedFilename:
    original:  str
    stem:      str        # e.g. "TGCH-TD-S-200-L3"
    suffix:    int        # 0..4
    region:    str        # human-readable region name


def parse_filename(name: str) -> ParsedFilename | None:
    """Return ParsedFilename or None when the name doesn't fit the v5 pattern."""
    m = _FILENAME_RE.match(name)
    if not m:
        return None
    suffix = int(m.group("suffix"))
    if suffix not in REQUIRED_SUFFIXES:
        return None
    stem = m.group("stem")
    return ParsedFilename(
        original=name,
        stem=stem,
        suffix=suffix,
        region=PAGE_REGION_MAP[suffix],
    )


def validate_batch(filenames: list[str]) -> tuple[str, dict[int, str]]:
    """Validate that the five names form a complete same-storey set.

    Returns (storey_stem, {suffix: filename}) on success, raises
    ValueError with a specific message on failure.
    """
    if not filenames:
        raise ValueError("No PDFs were uploaded.")
    if len(filenames) != len(REQUIRED_SUFFIXES):
        raise ValueError(
            f"Expected exactly {len(REQUIRED_SUFFIXES)} PDFs (one each for "
            f"{', '.join('-%02d' % s for s in REQUIRED_SUFFIXES)}); "
            f"got {len(filenames)}: {filenames}"
        )

    parsed: list[ParsedFilename] = []
    for n in filenames:
        p = parse_filename(n)
        if p is None:
            raise ValueError(
                f"{n!r} doesn't match the v5 naming pattern "
                f"`<stem>-NN.pdf` with NN in 00..04."
            )
        parsed.append(p)

    stems = {p.stem for p in parsed}
    if len(stems) > 1:
        raise ValueError(
            f"All 5 files must share the same storey stem; "
            f"got {sorted(stems)} — refusing to mix storeys in one job."
        )
    stem = stems.pop()

    suffix_map: dict[int, str] = {}
    for p in parsed:
        if p.suffix in suffix_map:
            raise ValueError(
                f"Duplicate suffix -{p.suffix:02d} between "
                f"{suffix_map[p.suffix]!r} and {p.original!r}."
            )
        suffix_map[p.suffix] = p.original

    missing = [s for s in REQUIRED_SUFFIXES if s not in suffix_map]
    if missing:
        raise ValueError(
            f"Missing required quadrant(s) for storey {stem!r}: "
            + ", ".join(f"-{s:02d} ({PAGE_REGION_MAP[s]})" for s in missing)
        )

    return stem, suffix_map
