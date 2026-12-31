"""PLDHE LLM client — local-first, free-API fallback.

Why this design
---------------
The Saraiki agent needs a model that is good at (a) Urdu/Saraiki/Roman-Urdu
understanding, (b) strict JSON extraction for automation, and (c) running
for free. The best fit is a local open model served by Ollama, with a free
cloud API as fallback when the local machine is off or too slow:

Primary (local, free forever, no API key):
    Ollama + Qwen3 8B  ->  ollama pull qwen3:8b
    - Strong multilingual (Urdu script included), strong JSON/tool output
      for its size, runs on a normal laptop CPU/GPU.
    - Bigger machine? qwen3:14b is better. Very small machine? qwen3:4b.
    - Ollama exposes an OpenAI-compatible API at http://127.0.0.1:11434/v1

Fallbacks (free tiers, API key required, set only one):
    Groq      — very fast, free tier. Model: llama-3.3-70b-versatile
                or qwen/qwen3-32b. Key: https://console.groq.com/keys
    Gemini    — free tier. Model: gemini-2.5-flash
                Key: https://aistudio.google.com/apikey
    OpenRouter— free models (ids ending in :free).
                Key: https://openrouter.ai/keys

Configuration (environment variables only, never hard-code keys):
    PLDHE_LLM_PROVIDER   ollama | groq | gemini | openrouter  (default ollama)
    PLDHE_LLM_MODEL      override the model id
    PLDHE_LLM_API_KEY    required for groq/gemini/openrouter
    PLDHE_LLM_BASE_URL   override the API base URL
    PLDHE_LLM_TIMEOUT    seconds, default 60
    PLDHE_LLM_FALLBACK   optional second provider, e.g. "groq"
    PLDHE_LLM_FALLBACK_API_KEY / PLDHE_LLM_FALLBACK_MODEL

Only the Python standard library is used, so no extra dependency is needed.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

PROVIDERS = {
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen3:8b",
        "needs_key": False,
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "model": "llama-3.3-70b-versatile",
        "needs_key": True,
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "needs_key": True,
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "qwen/qwen3-235b-a22b:free",
        "needs_key": True,
    },
}


class LLMError(RuntimeError):
    """Raised when no configured provider could answer."""


def _config(prefix: str = "PLDHE_LLM") -> dict:
    provider = os.getenv(f"{prefix}_PROVIDER", "ollama").strip().lower()
    if provider not in PROVIDERS:
        raise LLMError(f"Unknown {prefix}_PROVIDER: {provider}")
    defaults = PROVIDERS[provider]
    return {
        "provider": provider,
        "base_url": os.getenv(f"{prefix}_BASE_URL", defaults["base_url"]).rstrip("/"),
        "model": os.getenv(f"{prefix}_MODEL", defaults["model"]),
        "api_key": os.getenv(f"{prefix}_API_KEY", ""),
        "needs_key": defaults["needs_key"],
        "timeout": float(os.getenv("PLDHE_LLM_TIMEOUT", "60")),
    }


def _chat_once(cfg: dict, messages: list[dict], temperature: float,
               json_mode: bool) -> str:
    if cfg["needs_key"] and not cfg["api_key"]:
        raise LLMError(f"{cfg['provider']} needs PLDHE_LLM_API_KEY")
    payload: dict = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    request = urllib.request.Request(
        cfg["base_url"] + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {cfg['api_key']}"} if cfg["api_key"] else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=cfg["timeout"]) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise LLMError(f"{cfg['provider']} HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMError(f"{cfg['provider']} unreachable: {exc}") from exc
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"{cfg['provider']} returned an unexpected response") from exc


def chat(messages: list[dict], temperature: float = 0.2,
         json_mode: bool = False) -> tuple[str, str, str]:
    """Return (text, provider, model). Tries fallback provider on failure."""
    primary = _config()
    try:
        return _chat_once(primary, messages, temperature, json_mode), \
            primary["provider"], primary["model"]
    except LLMError as primary_error:
        fallback_name = os.getenv("PLDHE_LLM_FALLBACK", "").strip().lower()
        if not fallback_name:
            raise
        logger.warning("Primary LLM failed (%s); trying fallback %s",
                       primary_error, fallback_name)
        os.environ.setdefault("PLDHE_LLM_FALLBACK_PROVIDER", fallback_name)
        fallback = _config("PLDHE_LLM_FALLBACK")
        return _chat_once(fallback, messages, temperature, json_mode), \
            fallback["provider"], fallback["model"]


def chat_json(messages: list[dict], temperature: float = 0.0) -> tuple[dict, str, str]:
    """Chat and parse a JSON object, tolerating code fences / extra text."""
    text, provider, model = chat(messages, temperature=temperature, json_mode=True)
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end == -1:
        raise LLMError(f"{provider} did not return JSON")
    try:
        return json.loads(cleaned[start:end + 1]), provider, model
    except json.JSONDecodeError as exc:
        raise LLMError(f"{provider} returned invalid JSON") from exc


def health() -> dict:
    """Report configured provider/model and whether it answers /models."""
    cfg = _config()
    result = {"provider": cfg["provider"], "model": cfg["model"],
              "base_url": cfg["base_url"], "reachable": False}
    request = urllib.request.Request(
        cfg["base_url"] + "/models",
        headers=({"Authorization": f"Bearer {cfg['api_key']}"} if cfg["api_key"] else {}),
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            result["reachable"] = response.status == 200
    except Exception:  # noqa: BLE001 - health check must never raise
        result["reachable"] = False
    return result
