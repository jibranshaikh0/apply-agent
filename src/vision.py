"""Grid-challenge solving with a vision model (optional rung of the ladder).

reCAPTCHA's "select all crosswalks" and hCaptcha's image grids are the one step
that genuinely needs eyes. This sends the challenge screenshot to a vision model
and clicks the cells it names.

Default provider is a **local OpenAI-compatible server** (`VISION_BASE_URL`,
Ollama): free, no key, no quota, offline. Set `VISION_MODEL` for anything other
than `qwen2.5vl:7b`. Hosted keys (`GEMINI_API_KEY`/`OPENAI_API_KEY`) are used only
when no local server is configured. Plain REST, no SDK, so the repo stays
stdlib-only.

One grid costs a fraction of a cent. `MAX_ROUNDS` bounds a retry loop, so a
junk answer can never burn the budget or hang a run.
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.request

MAX_ROUNDS = 3
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{model}:generateContent?key={key}")
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_GEMINI = "gemini-2.5-flash"
DEFAULT_OPENAI = "gpt-5-nano"
# Ollama's small vision model: ~5GB, runs on CPU, free forever.
DEFAULT_LOCAL = "qwen2.5vl:7b"

# Normalised centre points instead of tile numbers: the caller then clicks
# x = left + fx * width, y = top + fy * height, so the same reply works whether
# the tiles are real DOM nodes (reCAPTCHA) or live in a closed shadow root
# (hCaptcha), and no grid-geometry guessing is needed.
PROMPT = """You are solving a CAPTCHA image grid. The screenshot is exactly the
grid. The instruction on the challenge is: {instruction}
Reply with JSON only: {{"cells": [[0.17, 0.17], [0.5, 0.83]]}} - for every tile
that matches, the centre point of that tile as a fraction of the image width and
height (0 to 1, x then y). No labels, no explanation. Empty list if none match."""


def provider() -> tuple[str, str] | None:
    """(kind, key) for the configured provider, or None.

    First choice is a local OpenAI-compatible server (Ollama by default): no
    account, no key, no quota, works offline - the free path. Hosted providers
    only if their key happens to exist.
    """
    local = os.environ.get("VISION_BASE_URL")
    if local:
        return "local", os.environ.get("VISION_API_KEY", "")
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return "gemini", (os.environ.get("GEMINI_API_KEY") or os.environ["GOOGLE_API_KEY"])
    if os.environ.get("OPENAI_API_KEY"):
        return "openai", os.environ["OPENAI_API_KEY"]
    return None


def available() -> bool:
    return provider() is not None


def _post(url: str, body: dict, key: str) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:  # local servers usually need none
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.load(resp)


def ask(image_png: bytes, instruction: str) -> list[tuple[float, float]]:
    """Normalised centre points the model picks. Raises on transport/parse failure."""
    prompt = PROMPT.format(instruction=instruction)
    conf = provider()
    if conf is None:
        raise RuntimeError("no vision provider configured")
    kind, key = conf
    b64 = base64.b64encode(image_png).decode()
    if kind == "gemini":
        model = os.environ.get("VISION_MODEL", DEFAULT_GEMINI)
        data = _post(GEMINI_URL.format(model=model, key=key), {
            "contents": [{"parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/png", "data": b64}}]}],
            "generationConfig": {"response_mime_type": "application/json"},
        }, key)
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    else:
        base = os.environ.get("VISION_BASE_URL", OPENAI_URL.rstrip("/chat/completions")).rstrip("/")
        url = base + "/chat/completions" if kind == "local" else OPENAI_URL
        data = _post(url, {
            "model": os.environ.get("VISION_MODEL", DEFAULT_LOCAL if kind == "local" else DEFAULT_OPENAI),
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}],
            "response_format": {"type": "json_object"},
            # CPU boxes are slow; a capped greedy answer is all the parser needs
            "max_tokens": 200, "temperature": 0,
        }, key)
        text = data["choices"][0]["message"]["content"]
    return parse_points(text)


def parse_points(text: str) -> list[tuple[float, float]]:
    """Pull normalised [x, y] points out of a model reply, dropping junk."""
    match = re.search(r"\{.*\}|\[.*\]", text, re.S)
    data = None
    if match:
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            data = None
    points = data.get("cells") if isinstance(data, dict) else data  # some models reply with a bare list
    seen = []
    for p in points or []:
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
            seen.append((x, y))
    return seen
