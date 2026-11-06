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
import os
import re

from .apply import TYPE_TO_ARRAY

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
    "T is one of: column, wall, structural_framing, slab, core_wall. "
    "Only reference indices that exist above. Return [] if nothing should change."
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


def _parse_actions(text: str) -> list[dict]:
    if not text:
        return []
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t[:4].lower() == "json":
            t = t[4:]
    try:
        data = json.loads(t)
    except Exception:
        m = re.search(r"\[.*\]", t, re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except Exception:
            return []
    if isinstance(data, dict):
        data = data.get("actions", [])
    return [a for a in data if isinstance(a, dict) and "op" in a] if isinstance(data, list) else []


async def interpret(recipe: dict, instruction: str = "", annotation_b64: str | None = None,
                    elements_plan: list | None = None) -> list[dict]:
    """Return a list of correction actions. Raises RuntimeError if the Gemini
    engine is unavailable (no key / SDK)."""
    import asyncio

    try:
        from google import genai
        from google.genai import types as gtypes
    except Exception as e:  # pragma: no cover
        raise RuntimeError("google-genai not installed") from e
    try:
        from backend.utils.api_keys import get_google_api_key
    except Exception:
        from utils.api_keys import get_google_api_key

    key = get_google_api_key()
    if not key:
        raise RuntimeError(
            "No GOOGLE_API_KEY for the correction engine. Add a FREE key (no "
            "billing) to backend/.env, or post explicit `actions` instead.")

    prompt = _PROMPT.format(elements=_element_summary(recipe, elements_plan),
                            instruction=instruction or "(see pen marks on the image)")
    parts = [gtypes.Part.from_text(prompt)]
    if annotation_b64:
        raw = base64.b64decode(annotation_b64.split(",", 1)[-1])
        parts.insert(0, gtypes.Part.from_bytes(data=raw, mime_type="image/png"))

    client = genai.Client(api_key=key)
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        thinking_config=gtypes.ThinkingConfig(thinking_budget=0))
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    resp = await asyncio.get_event_loop().run_in_executor(
        None, lambda: client.models.generate_content(
            model=model, contents=[gtypes.Content(role="user", parts=parts)], config=cfg))
    actions = _parse_actions(getattr(resp, "text", "") or "")
    log.info("[correct/engine] instruction=%r -> %d actions", instruction, len(actions))
    return actions
