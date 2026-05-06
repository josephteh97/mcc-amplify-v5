"""
Detect Revit family types whose stored b/h parameters lie about the
actual extrusion. The C# add-in's GetOrDuplicateSizedType reuse path
trusts a name match and returns the type without re-asserting b/h —
so a "390x800mm" pre-baked type whose parameters say b=800/h=600 but
whose body extrudes at 390×800 will silently produce wrong geometry.

This validator parses the cached family manifest (data/revit_families.json)
and flags types where the dimensions encoded in the type name disagree
with the stored parameter values. A mismatch is a strong signal the
parameters are decorative — set, but not bound to the reference planes
that constrain the body.

Run at pipeline startup (or on manifest refresh) and surface any flagged
types in the review queue. The AUTO_TYPE_VERSION suffix on every
auto-generated name (see geometry_generator.format_column_symbol) means
recipe columns will *not* match these decorative types — the C# add-in
falls through to Duplicate, which does set b/h. The validator exists to
catch the trap if anything bypasses the suffix.
"""
import json
import re
from pathlib import Path
from loguru import logger


_NAME_DIMS_RE = re.compile(r"(\d{3,4})\s*[xX]\s*(\d{3,4})")


def detect_decorative_param_types(
    inventory: dict | None = None,
    inventory_path: Path | str | None = None,
    tol_mm: float = 5.0,
) -> list[dict]:
    """Return a list of {family, type_name, name_dims, param_dims, reason}
    for column types whose name implies dimensions that disagree with
    their parameter values beyond `tol_mm`.

    Pass `inventory` directly, or let the function load it from
    `inventory_path` (defaults to data/revit_families.json under the
    repo root).
    """
    if inventory is None:
        if inventory_path is None:
            inventory_path = Path(__file__).resolve().parents[3] / "data" / "revit_families.json"
        inventory_path = Path(inventory_path)
        if not inventory_path.exists():
            return []
        try:
            inventory = json.loads(inventory_path.read_text())
        except Exception as ex:
            logger.warning(f"family inventory read failed ({inventory_path}): {ex}")
            return []

    bad: list[dict] = []
    families = inventory.get("structural_columns") or []
    for f in families:
        fam_name = f.get("family_name") or "<unknown>"
        for t in f.get("types") or []:
            type_name = t.get("type_name") or ""
            m = _NAME_DIMS_RE.search(type_name)
            if not m:
                continue
            name_a, name_b = int(m.group(1)), int(m.group(2))
            # Prefer b/h (Revit structural section convention); fall back
            # to width/depth when the family uses generic-column params.
            param_a = next((v for v in (t.get("b_mm"), t.get("width_mm")) if v is not None), None)
            param_b = next((v for v in (t.get("h_mm"), t.get("depth_mm")) if v is not None), None)
            if param_a is None or param_b is None:
                continue
            param_a, param_b = float(param_a), float(param_b)
            agree_xy   = abs(name_a - param_a) <= tol_mm and abs(name_b - param_b) <= tol_mm
            agree_swap = abs(name_a - param_b) <= tol_mm and abs(name_b - param_a) <= tol_mm
            if not (agree_xy or agree_swap):
                bad.append({
                    "family":     fam_name,
                    "type_name":  type_name,
                    "name_dims":  [name_a, name_b],
                    "param_dims": [round(param_a, 1), round(param_b, 1)],
                    "reason":     "type-name dims disagree with stored b/h — "
                                  "parameters likely decorative",
                })
    return bad


def verify_placed_geometry(
    placed_inventory: dict,
    recipe:           dict,
    tol_mm:           float = 5.0,
) -> list[dict]:
    """Cross-check that every column the recipe placed has the geometry
    the recipe asked for. Any mismatch ≥ tol_mm is a hard error and must
    surface in the review queue — silent substitution at the family layer
    has no other detection path.

    `placed_inventory` is the response from a (currently planned) C#
    endpoint that returns actual placed-instance bounding boxes:

        {"columns": [
            {"id": "...", "type_name": "...",
             "actual_width_mm": 800.0, "actual_depth_mm": 600.0},
            ...
        ]}

    Returns a list of mismatches; empty when all placed columns match
    the recipe within tolerance. The caller writes the list into
    `<job_id>_emit_report.json` and refuses to mark the storey
    successful when non-empty.
    """
    placed = placed_inventory.get("columns") or []
    by_id = {c.get("id"): c for c in (recipe.get("columns") or []) if c.get("id")}
    errors: list[dict] = []
    for p in placed:
        cid = p.get("id")
        col = by_id.get(cid)
        if col is None:
            continue
        want_w = float(col.get("width") or 0.0)
        want_d = float(col.get("depth") or 0.0)
        got_w  = float(p.get("actual_width_mm") or 0.0)
        got_d  = float(p.get("actual_depth_mm") or 0.0)
        if abs(want_w - got_w) > tol_mm or abs(want_d - got_d) > tol_mm:
            errors.append({
                "column_id": cid,
                "type_name": p.get("type_name") or col.get("type_name"),
                "wanted":    [want_w, want_d],
                "got":       [got_w, got_d],
                "reason":    "placed geometry diverges from recipe — "
                             "broken family type (parameters not driving body)",
            })
    return errors
