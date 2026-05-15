"""
Parses and validates a v5 storey-batch upload.

A v5 upload is a same-stem batch of PDFs whose filenames follow:
    <stem>-00.pdf   # overall plan       (REQUIRED — v4's existing input)
    <stem>-NN.pdf   # enlarged page (OPTIONAL, NN >= 01)
                    # any number of enlarged pages, each used as a
                    # dimension fallback for elements the overall plan
                    # didn't fully resolve.

Suffixes 01..04 carry canonical quadrant region names (upper-left etc.);
higher suffixes are accepted as generic "enlarged" pages.

The overall plan is the only mandatory input. If it's missing, filenames
disagree on the storey stem, two files share a suffix, or any name fails
the `<stem>-NN.pdf` pattern, the validator raises ValueError.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

OVERALL_SUFFIX: int = 0
QUADRANT_REGION_MAP: dict[int, str] = {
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
    suffix:    int        # 0 = overall; 1..N = enlarged pages
    region:    str        # human-readable region name


def parse_filename(name: str) -> ParsedFilename | None:
    """Return ParsedFilename or None when the name doesn't fit `<stem>-NN.pdf`."""
    m = _FILENAME_RE.match(name)
    if not m:
        return None
    suffix = int(m.group("suffix"))
    stem = m.group("stem")
    return ParsedFilename(
        original=name,
        stem=stem,
        suffix=suffix,
        region=QUADRANT_REGION_MAP.get(suffix, f"enlarged-{suffix:02d}"),
    )


def validate_batch(filenames: list[str]) -> tuple[str, dict[int, str]]:
    """Validate a same-storey batch: -00 required, -NN (N >= 1) optional.

    Returns (storey_stem, {suffix: filename}) on success, raises
    ValueError with a specific message on failure.
    """
    if not filenames:
        raise ValueError("No PDFs were uploaded.")

    parsed: list[ParsedFilename] = []
    for n in filenames:
        p = parse_filename(n)
        if p is None:
            raise ValueError(
                f"{n!r} doesn't match the v5 naming pattern `<stem>-NN.pdf`."
            )
        parsed.append(p)

    stems = {p.stem for p in parsed}
    if len(stems) > 1:
        raise ValueError(
            f"All files must share the same storey stem; "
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

    if OVERALL_SUFFIX not in suffix_map:
        raise ValueError(
            f"Missing the overall plan `-{OVERALL_SUFFIX:02d}.pdf` for storey {stem!r}; "
            "the overall page is the only required input."
        )

    return stem, suffix_map
