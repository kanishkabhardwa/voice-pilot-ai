"""AI provider layer for Voice Pilot AI.

Default engine is Pollinations.AI, a genuinely free managed inference service
that needs no account and no API key. Two keyless transports are tried, then an
optional Groq override is used only when the operator sets GROQ_API_KEY.

No mock / canned answers are produced here: every reply comes from a live
provider. If all providers fail, AIError is raised so the API can report it.
"""
from __future__ import annotations

import logging
import os
import urllib.parse
from typing import Any

import httpx

log = logging.getLogger("voicepilot.ai")

POLLINATIONS_OPENAI = "https://text.pollinations.ai/openai"
POLLINATIONS_TEXT = "https://text.pollinations.ai/"
GROQ_CHAT = "https://api.groq.com/openai/v1/chat/completions"

DEFAULT_MODEL = os.getenv("AI_MODEL", "openai")
DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
TIMEOUT = float(os.getenv("AI_TIMEOUT", "60"))


class AIError(RuntimeError):
    """Raised when no AI provider could answer."""


def _pollinations_model() -> str:
    return os.getenv("AI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def groq_key() -> str:
    return (os.getenv("GROQ_API_KEY") or "").strip()


def provider_status() -> dict[str, Any]:
    """Describe the configured engine without touching the network."""
    key = groq_key()
    return {
        "keyless": True,
        "primary": {
            "id": "pollinations",
            "label": "Pollinations.AI",
            "model": _pollinations_model(),
            "free": True,
            "requires_api_key": False,
        },
        "fallbacks": ["pollinations-text"] + (["groq"] if key else []),
        "groq_configured": bool(key),
        "ready": True,
    }


def _flatten(messages: list[dict[str, str]]) -> tuple[str, str]:
    """Turn a chat transcript into (system_prompt, single user prompt)."""
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = [m for m in messages if m["role"] != "system"]
    if len(turns) <= 1:
        return system, (turns[0]["content"] if turns else "")
    lines = []
    for m in turns:
        who = "User" if m["role"] == "user" else "Assistant"
        lines.append(f"{who}: {m['content']}")
    lines.append("Assistant:")
    return system, "\n\n".join(lines)


async def _pollinations_openai(messages: list[dict[str, str]], temperature: float) -> dict[str, Any]:
    payload = {
        "model": _pollinations_model(),
        "messages": messages,
        "temperature": temperature,
        "referrer": "voice-pilot-ai",
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.post(POLLINATIONS_OPENAI, json=payload, headers={"Accept": "application/json"})
    if res.status_code != 200:
        raise AIError(f"pollinations-openai HTTP {res.status_code}: {res.text[:200]}")
    data = res.json()
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    content = content.strip()
    if not content:
        raise AIError("pollinations-openai returned an empty reply")
    return {"content": content, "provider": "pollinations", "model": data.get("model") or _pollinations_model()}


async def _pollinations_text(messages: list[dict[str, str]], temperature: float) -> dict[str, Any]:
    system, prompt = _flatten(messages)
    query = {"model": _pollinations_model(), "referrer": "voice-pilot-ai"}
    if system:
        query["system"] = system[:3000]
    url = POLLINATIONS_TEXT + urllib.parse.quote(prompt[:3500], safe="") + "?" + urllib.parse.urlencode(query)
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        res = await client.get(url, headers={"Accept": "text/plain"})
    if res.status_code != 200:
        raise AIError(f"pollinations-text HTTP {res.status_code}: {res.text[:200]}")
    content = (res.text or "").strip()
    if not content or content.startswith("<!DOCTYPE") or content.startswith("<html"):
        raise AIError("pollinations-text returned no usable text")
    return {"content": content, "provider": "pollinations-text", "model": _pollinations_model()}


async def _groq(messages: list[dict[str, str]], temperature: float) -> dict[str, Any]:
    key = groq_key()
    if not key:
        raise AIError("groq not configured")
    payload = {"model": os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL), "messages": messages, "temperature": temperature}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.post(GROQ_CHAT, json=payload, headers={"Authorization": f"Bearer {key}"})
    if res.status_code != 200:
        raise AIError(f"groq HTTP {res.status_code}: {res.text[:200]}")
    data = res.json()
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
    if not content:
        raise AIError("groq returned an empty reply")
    return {"content": content, "provider": "groq", "model": data.get("model") or payload["model"]}


async def complete(messages: list[dict[str, str]], temperature: float = 0.7) -> dict[str, Any]:
    """Ask the first provider that works. Returns {content, provider, model}."""
    chain = [_pollinations_openai, _pollinations_text]
    if groq_key():
        chain.append(_groq)

    errors: list[str] = []
    for attempt in chain:
        for retry in range(2):
            try:
                return await attempt(messages, temperature)
            except (httpx.HTTPError, AIError, ValueError, KeyError) as exc:
                msg = str(exc) or exc.__class__.__name__
                errors.append(f"{attempt.__name__}: {msg}")
                log.warning("AI attempt failed (%s, try %s): %s", attempt.__name__, retry + 1, msg)
                if retry == 0 and "HTTP 5" not in msg:
                    break
    log.error("All AI providers failed: %s", " | ".join(errors[-6:]))
    raise AIError("The free AI service is temporarily unavailable. Please try again in a moment.")
