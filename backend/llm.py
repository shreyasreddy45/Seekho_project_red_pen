"""Thin wrapper around the Google Gemini API (REST, via httpx).

Every call asks for JSON only and is parsed defensively, because model output
is the least reliable part of the system. The key comes from the environment
(GEMINI_API_KEY) and is never written to disk or logged.

Public interface (unchanged, so extract.py / tutor.py / main.py need no edits):
    image_block(data, media_type)  -> block dict
    ask_json(system, content, max_tokens, retries) -> dict
    LLMUnavailable, LLMFormatError
"""
import base64
import json
import os
import re
import time

import httpx

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
FALLBACK_MODEL = "gemini-3.5-flash-lite"
API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"


class LLMUnavailable(RuntimeError):
    """No API key configured, or the API call failed."""


class LLMFormatError(RuntimeError):
    """The model answered, but not with usable JSON."""


_client = None


def _get_client() -> httpx.Client:
    global _client
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        _client = None
        raise LLMUnavailable("GEMINI_API_KEY is not set. Copy .env.example to .env "
                             "and add your key, then restart the server.")
    if _client is None:
        _client = httpx.Client(timeout=90, headers={"x-goog-api-key": key})
    return _client


def image_block(data: bytes, media_type: str = "image/jpeg") -> dict:
    return {"type": "image", "media_type": media_type,
            "data": base64.b64encode(data).decode()}


def _to_parts(content) -> list[dict]:
    """Turn a str or a list of text/image blocks into Gemini 'parts'."""
    if isinstance(content, str):
        return [{"text": content}]
    parts = []
    for b in content:
        if b.get("type") == "image":
            parts.append({"inlineData": {"mimeType": b["media_type"], "data": b["data"]}})
        else:
            parts.append({"text": b["text"]})
    return parts


def parse_json(text: str) -> dict:
    """Extract the first JSON object from a model reply (tolerates ``` fences)."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise LLMFormatError("model reply contained no JSON object")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        raise LLMFormatError(f"model reply was not valid JSON: {e}") from e


def _post(client: httpx.Client, body: dict) -> dict:
    models = [MODEL] if MODEL == FALLBACK_MODEL else [MODEL, FALLBACK_MODEL]
    attempted_models = []
    timeout_error = None
    for model in models:
        attempted_models.append(model)
        url = f"{API_ROOT}/{model}:generateContent"
        r = None
        for attempt in range(3):
            r = None
            try:
                r = client.post(url, json=body)
            except httpx.TimeoutException as e:
                timeout_error = e
                if attempt == 0:
                    time.sleep(1)
                    continue
                break
            except httpx.HTTPError as e:
                raise LLMUnavailable(f"The AI service could not be reached ({type(e).__name__}).") from e
            if r.status_code in (500, 503) and attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            if r.status_code == 429 and attempt == 0:
                time.sleep(4)
                continue
            break
        if r is None:
            continue
        if r.status_code not in (500, 503):
            break
    if r is None:
        models_tried = ", ".join(attempted_models)
        raise LLMUnavailable(f"Gemini timed out after trying {models_tried}. "
                             "The service may be overloaded; please try again shortly.") from timeout_error
    if r.status_code == 429:
        raise LLMUnavailable("Gemini free-tier rate limit reached. Wait a minute and try again.")
    if r.status_code in (400, 401, 403):
        try:
            detail = r.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            detail = r.text[:200]
        raise LLMUnavailable(f"Gemini rejected the request ({r.status_code}): {detail}")
    if r.status_code == 404:
        raise LLMUnavailable(f"Model '{model}' not found. Set GEMINI_MODEL in .env to a model "
                             "shown in Google AI Studio.")
    if r.status_code in (500, 503):
        try:
            error = r.json().get("error", {})
        except (ValueError, AttributeError):
            error = {}
        detail = error.get("message") if isinstance(error, dict) else None
        if not isinstance(detail, str) or not detail.strip():
            detail = "Please wait a moment and try again."
        models_tried = ", ".join(attempted_models)
        raise LLMUnavailable(f"Gemini models are temporarily unavailable ({r.status_code}) "
                             f"after trying {models_tried}: {detail}")
    if r.status_code >= 400:
        raise LLMUnavailable(f"The AI service returned an error ({r.status_code}).")
    return r.json()


def ask_json(system: str, content, max_tokens: int = 1500, retries: int = 1) -> dict:
    """Send one user turn, return parsed JSON. `content` is a str or a list of blocks."""
    client = _get_client()
    gen_cfg = {"responseMimeType": "application/json"}
    if "2.5-flash" in MODEL:
        # Switch off hidden "thinking" so it cannot eat the output budget (faster, too).
        gen_cfg["maxOutputTokens"] = max_tokens
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    else:
        # Other models may think by default; leave headroom so the JSON is not cut off.
        gen_cfg["maxOutputTokens"] = max_tokens + 4000
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": _to_parts(content)}],
            "generationConfig": gen_cfg}
    last = None
    for _ in range(retries + 1):
        data = _post(client, body)
        try:
            cand = (data.get("candidates") or [None])[0]
            if not cand:
                raise LLMFormatError("model returned no answer (possibly blocked by a safety filter)")
            text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
            return parse_json(text)
        except LLMFormatError as e:
            last = e
    raise last