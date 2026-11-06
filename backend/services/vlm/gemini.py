"""Shared Gemini (free-tier) JSON-call + response-parsing helpers.

Keeps the one-shot "send parts, get a JSON reply" boilerplate — client build,
JSON-mode config, the executor hop — in one place for the VLM detection
(detector.py) and correction (corrections/engine.py) paths.
"""
from __future__ import annotations

import asyncio
import json
import os
import re


def extract_json_array(text: str, dict_keys: list[str] | None = None) -> list:
    """Pull a JSON array out of a model reply: strip a ```json fence, try
    json.loads, fall back to the first [...] block, and unwrap a dict under any
    of ``dict_keys``. Returns [] on failure."""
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
        for k in (dict_keys or []):
            if isinstance(data.get(k), list):
                return data[k]
        return []
    return data if isinstance(data, list) else []


def get_gemini_client():
    """Build a google-genai client from the free-tier key, or raise a clear
    RuntimeError. Lazy-imports the SDK so modules that never call Gemini don't
    pay for the import."""
    try:
        from google import genai
    except Exception as e:  # pragma: no cover - import guard
        raise RuntimeError("google-genai is not installed "
                           "(`pip install google-genai`)") from e
    try:
        from backend.utils.api_keys import get_google_api_key
    except Exception:  # running with CWD=backend
        from utils.api_keys import get_google_api_key
    key = get_google_api_key()
    if not key:
        raise RuntimeError(
            "No GOOGLE_API_KEY. Add a FREE key (no billing enabled, so it cannot "
            "be charged) to backend/.env or backend/google_key.txt.")
    return genai.Client(api_key=key)


async def gemini_json(build_parts, model: str | None = None, client=None) -> str:
    """Run one JSON-mode Gemini call and return the raw reply text.

    ``build_parts`` is a zero-arg callable returning the ``parts`` list; it is
    invoked INSIDE the executor, so any image encoding stays off the event loop
    (and is skipped entirely if the caller never awaits this on a stopped run).
    """
    from google.genai import types as gtypes
    client = client or get_gemini_client()
    model = model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        thinking_config=gtypes.ThinkingConfig(thinking_budget=0))

    def _call():
        parts = build_parts()
        return client.models.generate_content(
            model=model, contents=[gtypes.Content(role="user", parts=parts)], config=cfg)

    resp = await asyncio.get_running_loop().run_in_executor(None, _call)
    return getattr(resp, "text", "") or ""
