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
    "CRITICAL — the model is built up over several turns. The CURRENT ELEMENTS "
    "already exist and MUST be kept. Return actions ONLY for THIS instruction. "
    "Do NOT delete, move, resize, reclassify or re-add anything that already "
    "exists unless the user EXPLICITLY asks to change or remove that specific "
    "element. If the user asks to 'add' or 'build' something, return only the "
    "add action(s) for the new element(s); everything already in the model stays "
    "untouched. Never re-create an element that is already listed above.\n\n"
    "Positions use image fractions: u,v in 0..1 (u=left->right, v=top->bottom) at "
    "the CENTRE of the relevant pen mark. Lengths are millimetres.\n\n"
    "Return ONLY a JSON array of actions. Use as many as the fix needs. Each is one of:\n"
    "EDIT AN EXISTING element (reference it by its \"type\" + \"index\" above):\n"
    '  {{"op":"delete","type":T,"index":I}}\n'
    '  {{"op":"set_dims","type":T,"index":I,"changes":{{...}}}}   // any of width, depth, height, thickness, elevation, diameter\n'
    '  {{"op":"reclassify","type":T,"index":I,"new_type":T2}}     // wall<->structural_framing only\n'
    '  {{"op":"move","type":"column","index":I,"to":[u,v]}}       // move a column to the marked spot\n'
    '  {{"op":"move","type":T,"index":I,"from":[u,v],"to":[u,v]}} // move a wall/beam: new end points\n'
    "ADD A NEW element where the user marked an empty spot:\n"
    '  {{"op":"add","type":"column","at":[u,v],"size_mm":S}}            // S optional\n'
    '  {{"op":"add","type":"wall","from":[u,v],"to":[u,v],"thickness_mm":Tk,"height_mm":H}}  // Tk,H optional\n'
    '  {{"op":"add","type":"structural_framing","from":[u,v],"to":[u,v],"width_mm":W,"depth_mm":D}}  // beam; W,D optional\n'
    '  {{"op":"add","type":"slab","boundary":[[u,v],[u,v],[u,v],...],"thickness_mm":Tk}}  // >=3 corners; Tk optional\n'
    "T is one of: column, wall, structural_framing, slab. Only reference indices that "
    "exist above. Omit optional mm fields to use sensible defaults. Return [] if nothing "
    "should change."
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
    actions = _resolve_geometry(recipe, actions)
    log.info("[correct/engine] instruction=%r -> %d actions", instruction, len(actions))
    return actions


def _resolve_geometry(recipe: dict, actions: list[dict]) -> list[dict]:
    """Turn Gemini `add`/`move` actions carrying normalized pen-mark positions
    (`at`/`from`/`to`/`boundary` in 0..1 image coords) into apply-ready actions
    with world-mm geometry. `delete`/`set_dims`/`reclassify`, and actions that are
    already resolved (`element`/`changes` present), pass through untouched. An
    action that can't be placed (no floor_plan, missing/too-few positions, or an
    unsupported type) is dropped with a warning rather than failing the batch."""
    from . import placement as P

    fp = recipe.get("floor_plan")

    def world(uv):
        if not (isinstance(uv, (list, tuple)) and len(uv) >= 2):
            return None
        return P.uv_to_world(fp, uv[0], uv[1])

    def num(v, default):
        try:
            return float(v) if v is not None else float(default)
        except (TypeError, ValueError):
            return float(default)

    resolved: list[dict] = []
    for a in actions:
        op, typ = a.get("op"), a.get("type")

        # ---- ADD a new element from pen marks ----
        if op == "add" and "element" not in a:
            if typ == "column":
                pos = world(a.get("at") or a.get("location") or a.get("center"))
                if pos is None:
                    log.warning("[correct/engine] add column: no placeable position — skipped")
                    continue
                el = P.new_column_element(recipe, pos[0], pos[1],
                                         width=num(a.get("size_mm") or a.get("size"),
                                                   P.DEFAULT_COLUMN_SIZE_MM))
            elif typ in ("wall", "structural_framing"):
                s, e = world(a.get("from") or a.get("start")), world(a.get("to") or a.get("end"))
                if s is None or e is None:
                    log.warning("[correct/engine] add %s: need from+to marks — skipped", typ)
                    continue
                if typ == "wall":
                    el = P.new_wall_element(recipe, s, e,
                                            thickness=num(a.get("thickness_mm"), P.DEFAULT_WALL_THICKNESS_MM),
                                            height=num(a.get("height_mm"), P.DEFAULT_WALL_HEIGHT_MM))
                else:
                    el = P.new_beam_element(recipe, s, e,
                                            width=num(a.get("width_mm"), P.DEFAULT_BEAM_WIDTH_MM),
                                            depth=num(a.get("depth_mm"), P.DEFAULT_BEAM_DEPTH_MM))
            elif typ == "slab":
                pts = [p for p in (world(uv) for uv in (a.get("boundary") or [])) if p is not None]
                if len(pts) < 3:
                    log.warning("[correct/engine] add slab: need >=3 boundary marks — skipped")
                    continue
                el = P.new_slab_element(recipe, pts,
                                        thickness=num(a.get("thickness_mm"), P.DEFAULT_SLAB_THICKNESS_MM))
            else:
                log.warning("[correct/engine] add: unsupported type %r — skipped", typ)
                continue
            resolved.append({"op": "add", "type": el["type"], "element": el})
            continue

        # ---- MOVE an existing element to pen marks ----
        if op == "move" and "changes" not in a:
            if typ == "column":
                pos = world(a.get("to") or a.get("at"))
                if pos is None:
                    log.warning("[correct/engine] move column: no target mark — skipped")
                    continue
                resolved.append({"op": "move", "type": "column", "index": a.get("index"),
                                 "changes": {"location": P.world_point(pos[0], pos[1])}})
            elif typ in ("wall", "structural_framing"):
                s, e = world(a.get("from") or a.get("start")), world(a.get("to") or a.get("end"))
                if s is None or e is None:
                    log.warning("[correct/engine] move %s: need from+to marks — skipped", typ)
                    continue
                resolved.append({"op": "move", "type": typ, "index": a.get("index"),
                                 "changes": {"start_point": P.world_point(s[0], s[1]),
                                             "end_point": P.world_point(e[0], e[1])}})
            else:
                log.warning("[correct/engine] move: unsupported type %r — skipped", typ)
            continue

        resolved.append(a)
    return resolved
