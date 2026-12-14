"""Interpret a natural-language instruction (+ optional pen-annotated plan
image) into structured correction actions for apply_corrections.

Automated engine = Gemini (free-tier key). The primary "Claude Code (me)"
path does not use this — there the operator posts explicit `actions` to the
/correct endpoint. This engine powers the optional 24/7 app path: a user draws
on the plan and types a note, Gemini reads the marked-up image plus the current
element list and returns the edits.

v1 ops: delete / set_dims / reclassify / move — all reference an EXISTING
element by its (array, index), so no plan→world coordinate inversion is needed.
`add` (which needs a new world-mm position) is deliberately out of v1 scope.
"""
from __future__ import annotations

import base64
import json
import logging

from .apply import TYPE_TO_ARRAY
from backend.services.vlm.gemini import extract_json_array, gemini_json, get_gemini_client

log = logging.getLogger(__name__)

ARRAY_TO_TYPE = {v: k for k, v in TYPE_TO_ARRAY.items()}

_PROMPT = (
    "You are correcting a structural model that was auto-detected from a floor "
    "plan. The image is the plan; if the user drew pen marks on it (circles, "
    "crosses, arrows, text), use them to decide what to fix.\n\n"
    "CURRENT ELEMENTS (reference them by \"index\" within their \"type\"):\n{elements}\n\n"
    "USER INSTRUCTION: {instruction}\n\n"
    "Return ONLY a JSON array of actions. Each action is one of:\n"
    '  {{"op":"delete","type":T,"index":I}}\n'
    '  {{"op":"reclassify","type":T,"index":I,"new_type":T2}}   // wall<->structural_framing only\n'
    '  {{"op":"set_dims","type":T,"index":I,"changes":{{"width":W,"depth":D}}}}  // or thickness/height\n'
    '  {{"op":"add","type":"column","at":[u,v]}}   // place a NEW column where the user '
    "marked an empty spot. u,v are fractions 0..1 of the image at the CENTRE of the pen "
    'mark (u=left->right, v=top->bottom). Add "size_mm":S for an SxS column (else a default is used).\n'
    "T is one of: column, wall, structural_framing, slab, core_wall. "
    "Only reference existing indices for delete/reclassify/set_dims. "
    '"add" is for columns only. Return [] if nothing should change.'
)


def _element_summary(recipe: dict, elements_plan: list | None) -> str:
    """Compact, index-referenced list of the current elements. If the frontend
    supplied plan-pixel positions (elements_plan), fold them in so Gemini can
    match a pen mark to the right element."""
    plan_pos = {}
    for e in (elements_plan or []):
        plan_pos[(e.get("type"), e.get("index"))] = e.get("bbox_norm")
    lines = []
    for array, etype in ARRAY_TO_TYPE.items():
        for i, el in enumerate(recipe.get(array, []) or []):
            dims = {k: el[k] for k in ("width", "depth", "thickness", "height") if k in el}
            entry = {"type": etype, "index": i, "id": el.get("id"), "dims": dims}
            pos = plan_pos.get((etype, i))
            if pos:
                entry["plan_bbox"] = [round(v, 3) for v in pos]
            lines.append(json.dumps(entry, separators=(",", ":")))
    return "\n".join(lines) if lines else "(none)"


async def interpret(recipe: dict, instruction: str = "", annotation_b64: str | None = None,
                    elements_plan: list | None = None) -> list[dict]:
    """Return a list of correction actions. Raises RuntimeError if the Gemini
    engine is unavailable (no key / SDK)."""
    client = get_gemini_client()  # raises a clear RuntimeError if no SDK / no key
    from google.genai import types as gtypes

    prompt = _PROMPT.format(elements=_element_summary(recipe, elements_plan),
                            instruction=instruction or "(see pen marks on the image)")

    def _parts():
        parts = [gtypes.Part.from_text(text=prompt)]
        if annotation_b64:
            raw = base64.b64decode(annotation_b64.split(",", 1)[-1])
            parts.insert(0, gtypes.Part.from_bytes(data=raw, mime_type="image/png"))
        return parts

    text = await gemini_json(_parts, client=client)
    actions = [a for a in extract_json_array(text, ["actions"])
               if isinstance(a, dict) and "op" in a]
    actions = _resolve_adds(recipe, actions)
    log.info("[correct/engine] instruction=%r -> %d actions", instruction, len(actions))
    return actions


def _resolve_adds(recipe: dict, actions: list[dict]) -> list[dict]:
    """Turn Gemini `add` actions (which carry a normalized `at:[u,v]` pen-mark
    position) into apply-ready ones with a world-mm `element`. Non-add actions
    pass through untouched. An add that can't be placed (no floor_plan, missing
    position, non-column type) is dropped with a warning rather than failing the
    whole batch."""
    from .placement import DEFAULT_COLUMN_SIZE_MM, new_column_element, uv_to_world

    floor_plan = recipe.get("floor_plan")
    resolved: list[dict] = []
    for a in actions:
        if a.get("op") != "add" or "element" in a:
            resolved.append(a)
            continue
        if a.get("type", "column") != "column":
            log.warning("[correct/engine] add only supports column (got %r) — skipped",
                        a.get("type"))
            continue
        at = a.get("at") or a.get("location") or a.get("center")
        if not (isinstance(at, (list, tuple)) and len(at) >= 2):
            log.warning("[correct/engine] add has no position — skipped: %r", a)
            continue
        world = uv_to_world(floor_plan, at[0], at[1])
        if world is None:
            log.warning("[correct/engine] cannot place added column (no floor_plan "
                        "mapping) — skipped")
            continue
        size = a.get("size_mm") or a.get("size")
        width = float(size) if size else DEFAULT_COLUMN_SIZE_MM
        element = new_column_element(recipe, world[0], world[1], width=width)
        resolved.append({"op": "add", "type": "column", "element": element})
    return resolved
