"""Pure recipe-editing core for human-guided corrections.

`apply_correction(recipe, action)` mutates `recipe` in place and returns a
result dict (op, summary, snapshot, type, index) the caller logs + rebuilds
from. No file/DB/network I/O here — that lives in the /correct endpoint — so
this module is deterministic and unit-testable.

Actions (dicts):
    {"op": "delete",      "type": t, "index": i}
    {"op": "set_dims",    "type": t, "index": i, "changes": {width:..., ...}}
    {"op": "move",        "type": t, "index": i, "changes": {location:{x,y,z}} | {start_point,end_point}}
    {"op": "add",         "type": t, "element": {...}}
    {"op": "reclassify",  "type": t, "index": i, "new_type": t2}
"""
from __future__ import annotations

import os

# element "type" (singular) -> recipe array key (what the recipe/gltf use)
TYPE_TO_ARRAY = {
    "column": "columns",
    "wall": "walls",
    "core_wall": "core_walls",
    "structural_framing": "structural_framing",
    "slab": "slabs",
    "stairs": "stairs",
    "lift": "lifts",
}

# geometry "kind" — reclassify is only well-defined within one kind
_POINT_LIKE = {"column"}
_LINE_LIKE = {"wall", "structural_framing"}
_POLY_LIKE = {"slab", "core_wall"}

_DIM_FIELDS = {"width", "depth", "height", "thickness", "elevation", "diameter"}
_POS_FIELDS = {"location", "start_point", "end_point", "mid_point", "boundary_points", "outline"}


class CorrectionError(ValueError):
    """A correction that cannot be applied as asked (bad index/type, or an
    unsupported reclassify). Carries a human-readable message."""


def _kind(etype: str) -> str:
    if etype in _POINT_LIKE:
        return "point"
    if etype in _LINE_LIKE:
        return "line"
    if etype in _POLY_LIKE:
        return "poly"
    return "other"


def _array(recipe: dict, etype: str) -> list:
    if etype not in TYPE_TO_ARRAY:
        raise CorrectionError(f"unknown element type {etype!r} "
                              f"(expected one of {sorted(TYPE_TO_ARRAY)})")
    return recipe.setdefault(TYPE_TO_ARRAY[etype], [])


def _get(recipe: dict, etype: str, index: int) -> dict:
    arr = _array(recipe, etype)
    if not isinstance(index, int) or index < 0 or index >= len(arr):
        raise CorrectionError(f"{etype} index {index} out of range (have {len(arr)})")
    return arr[index]


def _default(name: str, fallback: float) -> float:
    try:
        return float(os.getenv(name, fallback))
    except (TypeError, ValueError):
        return float(fallback)


def _delete(recipe, action):
    etype, index = action["type"], action["index"]
    arr = _array(recipe, etype)
    elem = _get(recipe, etype, index)
    snapshot = dict(elem)
    arr.pop(index)
    return {"op": "delete", "type": etype, "index": index, "snapshot": snapshot,
            "summary": f"deleted {etype} #{index}"}


def _set_dims(recipe, action):
    etype, index = action["type"], action["index"]
    elem = _get(recipe, etype, index)
    snapshot = dict(elem)
    changes = action.get("changes") or {}
    applied = {}
    for k, v in changes.items():
        if k not in _DIM_FIELDS:
            continue
        elem[k] = v
        applied[k] = v
        # mirror the dims columns also carry under Properties (read by Revit)
        if etype == "column" and isinstance(elem.get("Properties"), dict):
            if k == "width":
                elem["Properties"]["Width"] = v
            elif k == "depth":
                elem["Properties"]["Depth"] = v
    if not applied:
        raise CorrectionError(
            f"no editable dimension in {list(changes)} "
            f"(editable: {sorted(_DIM_FIELDS)})")
    return {"op": "set_dims", "type": etype, "index": index, "snapshot": snapshot,
            "summary": f"set {etype} #{index} " +
                       ", ".join(f"{k}={v}" for k, v in applied.items())}


def _move(recipe, action):
    etype, index = action["type"], action["index"]
    elem = _get(recipe, etype, index)
    snapshot = dict(elem)
    changes = action.get("changes") or {}
    applied = [k for k in changes if k in _POS_FIELDS]
    if not applied:
        raise CorrectionError(
            f"no editable position in {list(changes)} (editable: {sorted(_POS_FIELDS)})")
    for k in applied:
        elem[k] = changes[k]
        if etype == "column" and k == "location" and isinstance(elem.get("Parameters"), dict):
            elem["Parameters"]["Location"] = changes[k]
    return {"op": "move", "type": etype, "index": index, "snapshot": snapshot,
            "summary": f"moved {etype} #{index} ({', '.join(applied)})"}


def _add(recipe, action):
    etype = action["type"]
    arr = _array(recipe, etype)
    elem = dict(action.get("element") or {})
    elem.setdefault("id", f"{etype}_{len(arr)}")
    arr.append(elem)
    return {"op": "add", "type": etype, "index": len(arr) - 1, "snapshot": None,
            "summary": f"added {etype} #{len(arr) - 1}"}


def _reclassify(recipe, action):
    etype, index = action["type"], action["index"]
    new_type = action["new_type"]
    if new_type not in TYPE_TO_ARRAY:
        raise CorrectionError(f"unknown target type {new_type!r}")
    if _kind(etype) != _kind(new_type):
        raise CorrectionError(
            f"cannot reclassify {etype} ({_kind(etype)}-like) to {new_type} "
            f"({_kind(new_type)}-like) — their geometry differs; delete it and "
            f"add a {new_type} instead")
    src = _get(recipe, etype, index)
    snapshot = dict(src)
    elem = dict(src)
    # remap the dimension fields that differ between line-like types
    if {etype, new_type} == {"wall", "structural_framing"}:
        if new_type == "structural_framing":
            elem["width"] = elem.get("thickness", elem.get("width", 300))
            elem["depth"] = elem.get("height", _default("DEFAULT_BEAM_DEPTH_MM", 800))
        else:  # -> wall
            elem["thickness"] = elem.get("width", elem.get("thickness", 200))
            elem["height"] = elem.get("depth", _default("DEFAULT_WALL_HEIGHT", 2800))
    dst = _array(recipe, new_type)
    elem["type"] = new_type
    elem["reclassified_from"] = etype
    elem["id"] = f"{new_type}_{len(dst)}"
    _array(recipe, etype).pop(index)
    dst.append(elem)
    return {"op": "reclassify", "type": new_type, "index": len(dst) - 1,
            "snapshot": snapshot,
            "summary": f"reclassified {etype} #{index} -> {new_type} #{len(dst) - 1}"}


_OPS = {
    "delete": _delete,
    "set_dims": _set_dims,
    "move": _move,
    "add": _add,
    "reclassify": _reclassify,
}


def apply_correction(recipe: dict, action: dict) -> dict:
    """Apply one correction action to `recipe` (mutated in place). Returns a
    result dict {op, type, index, snapshot, summary}. Raises CorrectionError
    on a bad action."""
    op = action.get("op")
    if op not in _OPS:
        raise CorrectionError(f"unknown op {op!r} (expected one of {sorted(_OPS)})")
    return _OPS[op](recipe, action)


def apply_corrections(recipe: dict, actions: list[dict]) -> list[dict]:
    """Apply actions in order. All-or-nothing: if any action fails, the recipe
    is left as it was before the batch and CorrectionError is raised."""
    import copy
    # Each op validates before it writes, so a single action that fails leaves
    # the recipe untouched — the rollback snapshot is only needed once a batch
    # has more than one action.
    backup = copy.deepcopy(recipe) if len(actions) > 1 else None
    results = []
    try:
        for action in actions:
            results.append(apply_correction(recipe, action))
    except CorrectionError:
        if backup is not None:
            recipe.clear()
            recipe.update(backup)
        raise
    return results
