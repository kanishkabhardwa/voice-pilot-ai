"""AI provider layer for Voice Pilot AI.

Every provider here is a live managed service. The default chain needs **no API
key and no account**:

1. ``pollinations-text``  - text.pollinations.ai plain-text GET transport: the
                            fastest keyless lane and the default first choice.
2. ``llm7``               - llm7.io, OpenAI-compatible, keyless free tier.
                            Model ids are discovered from ``/v1/models`` and
                            cached, so the app keeps working when the service
                            renames models.
3. ``pollinations``       - text.pollinations.ai OpenAI-compatible endpoint
                            (keyless; its free tier allows 1 reply / 45 s per
                            IP, so it is a fallback lane).
4. ``groq``               - optional; only when the operator sets GROQ_API_KEY.

Rate-limited providers get a cooldown window that honours the retry hint the
service returns, so a throttled lane never blocks a reply and the request waits
for the free slot when that is short. Nothing is mocked or canned: if every
provider fails, AIError is raised and the API reports the outage instead of
inventing an answer.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.parse
from typing import Any

import asyncio
import httpx

log = logging.getLogger("voicepilot.ai")

LLM7_CHAT = "https://api.llm7.io/v1/chat/completions"
LLM7_MODELS = "https://api.llm7.io/v1/models"
POLLINATIONS_OPENAI = "https://text.pollinations.ai/openai"
POLLINATIONS_TEXT = "https://text.pollinations.ai/"
GROQ_CHAT = "https://api.groq.com/openai/v1/chat/completions"

TIMEOUT = float(os.getenv("AI_TIMEOUT", "60"))
MAX_WAIT = float(os.getenv("AI_MAX_WAIT", "55"))
DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")

# Ordered model preference for the keyless llm7 lane. First id that the live
# catalogue actually offers wins; anything image/audio-ish is skipped.
LLM7_PREFERENCE = [
    "gpt-oss:120b",
    "gpt-oss:20b",
    "gpt-5.6-luna",
    "gpt-6-luna",
    "gemini-3.6-flash",
    "gemini-3-flash",
    "deepseek-v4-flash:0731",
    "deepseek-v4-flash-0731-fast",
    "llama-4-maverick",
    "mistral-Nemo-Instruct-2407",
]
_SKIP_MODEL_TOKENS = ("image", "banana", "vision-encoder", "whisper", "tts", "embed", "moderation", "codex/")

_model_cache: dict[str, Any] = {"at": 0.0, "ids": []}
_bad_models: dict[str, float] = {}
_cooldowns: dict[str, float] = {}
_reply_cache: dict[str, tuple[float, dict[str, Any]]] = {}
# 0 (the default) means every message is generated again by a live model, so a
# reply is never a stored or recycled answer. Raise it only to spare a free quota.
CACHE_TTL = float(os.getenv("AI_CACHE_TTL", "0"))


class AIError(RuntimeError):
    """Raised when no AI provider could answer."""


class RateLimited(AIError):
    """Every free lane is throttled; ``retry_after`` tells the caller how long."""

    def __init__(self, message: str, retry_after: float = 30.0):
        super().__init__(message)
        self.retry_after = max(float(retry_after), 1.0)


# --------------------------------------------------------------------------- #
# cooldown helpers
# --------------------------------------------------------------------------- #
def _cool(provider: str, seconds: float) -> None:
    _cooldowns[provider] = time.monotonic() + max(seconds, 1.0)


def _hot(provider: str) -> bool:
    return _cooldowns.get(provider, 0.0) > time.monotonic()


def _retry_after(text: str, default: float) -> float:
    """Honour the wait the provider asks for: JSON ``retry_after`` or prose."""
    for pattern in (
        r'"retry_after"\s*:\s*(\d+(?:\.\d+)?)',
        r"(?:retry after|try again in)\D{0,12}(\d+(?:\.\d+)?)\s*s",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            return float(match.group(1))
    return default


def groq_key() -> str:
    return (os.getenv("GROQ_API_KEY") or "").strip()


# --------------------------------------------------------------------------- #
# status (no network access - safe for /api/health)
# --------------------------------------------------------------------------- #
def provider_status() -> dict[str, Any]:
    configured = (os.getenv("AI_MODEL") or "").strip()
    model = configured or "openai"
    order = [(n, LANE_LABELS[n]) for n, _ in LANES if n != "groq" or groq_key()]
    first_id, first_label = order[0]
    return {
        "keyless": True,
        "primary": {
            "id": first_id,
            "label": first_label,
            "model": model,
            "free": True,
            "requires_api_key": False,
        },
        "fallbacks": [n for n, _ in order[1:]],
        "lanes": [
            {
                "id": n,
                "label": label,
                "cooling_for": round(max(0.0, _cooldowns.get(n, 0.0) - time.monotonic()), 1),
                "last_latency": _lane_stats.get(n, {}).get("latency"),
            }
            for n, label in order
        ],
        "cooldowns": {k: round(max(0.0, v - time.monotonic()), 1) for k, v in _cooldowns.items()},
        "groq_configured": bool(groq_key()),
        "ready": True,
    }


# --------------------------------------------------------------------------- #
# llm7 lane
# --------------------------------------------------------------------------- #
async def _llm7_candidates(client: httpx.AsyncClient) -> list[str]:
    """Live model catalogue (cached 10 min) with the preference order applied."""
    configured = (os.getenv("AI_MODEL") or "").strip()
    if configured and configured.lower() not in {"openai", "auto", "default"}:
        return [configured]

    if time.time() - _model_cache["at"] > 600:
        try:
            res = await client.get(LLM7_MODELS, headers={"Accept": "application/json"})
            if res.status_code == 200:
                ids = [m.get("id") for m in res.json().get("data", []) if isinstance(m, dict)]
                ids = [i for i in ids if i and not any(t in i.lower() for t in _SKIP_MODEL_TOKENS)]
                _model_cache.update(at=time.time(), ids=ids)
                log.info("llm7 catalogue refreshed: %s models", len(ids))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("llm7 catalogue unavailable: %s", exc)

    live = _model_cache["ids"]
    ordered = [m for m in LLM7_PREFERENCE if m in live]
    ordered += [m for m in live if m not in ordered]
    if not ordered:
        ordered = list(LLM7_PREFERENCE)
    now = time.monotonic()
    return [m for m in ordered if _bad_models.get(m, 0.0) < now][:6]


async def _llm7(messages: list[dict[str, str]], temperature: float) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = (os.getenv("LLM7_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        candidates = await _llm7_candidates(client)
        last = "no candidate model"
        for model in candidates:
            payload = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "stream": False,
            }
            try:
                res = await client.post(LLM7_CHAT, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last = f"{model}: {exc}"
                continue

            if res.status_code == 200:
                data = res.json()
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                content = (message.get("content") or message.get("reasoning_content") or "").strip()
                if content:
                    _model_cache["ids"] = [model] + [m for m in _model_cache["ids"] if m != model]
                    return {"content": content, "provider": "llm7", "model": data.get("model") or model}
                last = f"{model}: empty reply"
                _bad_models[model] = time.monotonic() + 300
                continue

            body = res.text[:300]
            if res.status_code in (400, 404):
                last = f"{model}: HTTP {res.status_code} {body}"
                _bad_models[model] = time.monotonic() + 900
                continue
            if res.status_code in (401, 403):
                raise AIError(f"llm7 HTTP {res.status_code}: {body}")
            if res.status_code == 429:
                _cool("llm7", _retry_after(body, 20))
                raise AIError(f"llm7 rate limited: {body}")
            if res.status_code == 503:
                # overloaded / quota exhausted: honour the provider's retry hint
                _cool("llm7", _retry_after(body, 30))
                raise AIError(f"llm7 unavailable: {body}")
            last = f"{model}: HTTP {res.status_code} {body}"

    raise AIError(f"llm7 failed ({last})")


# --------------------------------------------------------------------------- #
# pollinations lanes
# --------------------------------------------------------------------------- #
def _pollinations_model() -> str:
    model = (os.getenv("AI_MODEL") or "").strip()
    return model if model and model.lower() not in {"auto", "default"} else "openai"


def _flatten(messages: list[dict[str, str]]) -> tuple[str, str]:
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = [m for m in messages if m["role"] != "system"]
    if len(turns) <= 1:
        return system, (turns[0]["content"] if turns else "")
    lines = [f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}" for m in turns]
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
    if res.status_code == 200:
        data = res.json()
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
        if content:
            return {"content": content, "provider": "pollinations", "model": data.get("model") or _pollinations_model()}
        raise AIError("pollinations returned an empty reply")
    body = res.text[:300]
    if res.status_code in (402, 429, 503):
        _cool("pollinations", _retry_after(body, 45))
        raise AIError(f"pollinations rate limited: {body}")
    raise AIError(f"pollinations HTTP {res.status_code}: {body}")


async def _pollinations_text(messages: list[dict[str, str]], temperature: float) -> dict[str, Any]:
    system, prompt = _flatten(messages)
    query = {"model": _pollinations_model(), "referrer": "voice-pilot-ai"}
    if system:
        query["system"] = system[:3000]
    url = POLLINATIONS_TEXT + urllib.parse.quote(prompt[:3500], safe="") + "?" + urllib.parse.urlencode(query)
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        res = await client.get(url, headers={"Accept": "text/plain"})
    if res.status_code == 200:
        content = (res.text or "").strip()
        if content and not content.startswith(("<!DOCTYPE", "<html")):
            return {"content": content, "provider": "pollinations-text", "model": _pollinations_model()}
        raise AIError("pollinations-text returned no usable text")
    body = res.text[:300]
    if res.status_code in (402, 429, 503):
        _cool("pollinations-text", _retry_after(body, 45))
        raise AIError(f"pollinations-text rate limited: {body}")
    raise AIError(f"pollinations-text HTTP {res.status_code}: {body}")


# --------------------------------------------------------------------------- #
# optional groq lane
# --------------------------------------------------------------------------- #
async def _groq(messages: list[dict[str, str]], temperature: float) -> dict[str, Any]:
    key = groq_key()
    if not key:
        raise AIError("groq not configured")
    payload = {"model": DEFAULT_GROQ_MODEL, "messages": messages, "temperature": temperature}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.post(GROQ_CHAT, json=payload, headers={"Authorization": f"Bearer {key}"})
    if res.status_code == 200:
        data = res.json()
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
        if content:
            return {"content": content, "provider": "groq", "model": data.get("model") or DEFAULT_GROQ_MODEL}
        raise AIError("groq returned an empty reply")
    body = res.text[:200]
    if res.status_code == 429:
        _cool("groq", _retry_after(body, 30))
    raise AIError(f"groq HTTP {res.status_code}: {body}")


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #
LANE_LABELS = {
    "pollinations-text": "Pollinations.AI text lane (free, keyless)",
    "llm7": "llm7.io (free, keyless)",
    "pollinations": "Pollinations.AI OpenAI lane (free, keyless)",
    "groq": "Groq (operator key)",
}

LANES = (
    ("pollinations-text", _pollinations_text),
    ("llm7", _llm7),
    ("pollinations", _pollinations_openai),
    ("groq", _groq),
)

# Rolling health per lane: the service that answered fastest most recently is
# tried first, so one slow provider cannot delay every reply.
_lane_stats: dict[str, dict[str, float]] = {}


def _record(name: str, ok: bool, latency: float) -> None:
    stats = _lane_stats.setdefault(name, {})
    if ok:
        stats["ok_at"] = time.monotonic()
        stats["latency"] = round(latency, 2)
    else:
        stats["failed_at"] = time.monotonic()


def _usable_lanes() -> list[tuple[str, Any]]:
    usable = [(n, f) for n, f in LANES if (n != "groq" or groq_key()) and not _hot(n)]

    def rank(item: tuple[str, Any]) -> tuple[int, float]:
        stats = _lane_stats.get(item[0]) or {}
        fresh = stats.get("ok_at", 0.0) > time.monotonic() - 600
        return (0 if fresh else 1, stats.get("latency", 30.0))

    return sorted(usable, key=rank)


async def _race(messages: list[dict[str, str]], temperature: float, allow_wait: bool) -> tuple[dict[str, Any] | None, list[str]]:
    """Ask the healthiest lane first, hedged by the next one when it is slow.

    Free tiers are uneven: one service can stall for 20 s while another answers
    in 2 s. Starting the next lane after AI_HEDGE_DELAY seconds keeps replies
    quick, and only a real provider reply is ever returned - nothing is invented.
    """
    errors: list[str] = []
    queue = _usable_lanes()
    if not queue:
        return None, errors

    hedge = float(os.getenv("AI_HEDGE_DELAY", "6"))
    deadline = time.monotonic() + (MAX_WAIT if allow_wait else TIMEOUT)
    running: dict[asyncio.Task, tuple[str, float]] = {}

    def launch() -> None:
        name, lane = queue.pop(0)
        running[asyncio.create_task(lane(messages, temperature))] = (name, time.monotonic())
        log.info("AI lane start: %s", name)

    launch()
    while running:
        remaining = max(deadline - time.monotonic(), 0.0)
        budget = min(hedge, remaining) if queue else remaining
        done, _ = await asyncio.wait(
            set(running), timeout=max(budget, 0.5), return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            name, started = running.pop(task)
            try:
                result = task.result()
            except AIError as exc:
                errors.append(f"{name}: {exc}")
                _record(name, False, time.monotonic() - started)
                log.warning("AI lane failed (%s): %s", name, exc)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                errors.append(f"{name}: {exc!r}")
                _record(name, False, time.monotonic() - started)
                log.warning("AI lane error (%s): %r", name, exc)
            except asyncio.CancelledError:
                pass
            else:
                _record(name, True, time.monotonic() - started)
                for pending in running:
                    pending.cancel()
                return result, errors
        if not done:
            if queue:
                launch()
            elif time.monotonic() >= deadline:
                break
    for pending in running:
        pending.cancel()
    return None, errors


async def complete(messages: list[dict[str, str]], temperature: float = 0.7, allow_wait: bool = True) -> dict[str, Any]:
    """Ask the first healthy provider that answers. Returns {content, provider, model}.

    Every reply comes from a live model call - no canned text and, by default,
    no cache. Free tiers throttle, so a short cooldown is waited out instead of
    failing the user's message. If every lane fails, AIError is raised so the
    API reports the outage rather than inventing an answer.
    """
    cache_key = hashlib.sha256(
        json.dumps({"m": messages, "t": temperature}, sort_keys=True).encode()
    ).hexdigest()
    if CACHE_TTL > 0:
        cached = _reply_cache.get(cache_key)
        if cached and cached[0] > time.time():
            return {**cached[1], "cached": True}

    result, errors = await _race(messages, temperature, allow_wait)

    rounds = int(os.getenv("AI_WAIT_ROUNDS", "3")) if allow_wait else 0
    for _ in range(rounds):
        if result is not None:
            break
        # every usable lane is cooling down: wait for the soonest free slot
        waits = [v - time.monotonic() for v in list(_cooldowns.values()) if v > time.monotonic()]
        if not waits:
            break
        soonest = min(waits)
        if soonest > MAX_WAIT:
            break
        log.info("Waiting %.1fs for the free AI lane", soonest)
        await asyncio.sleep(soonest + 0.5)
        result, errors = await _race(messages, temperature, allow_wait)

    if result is not None:
        if CACHE_TTL > 0:
            if len(_reply_cache) > 300:
                for key in [k for k, v in _reply_cache.items() if v[0] <= time.time()]:
                    _reply_cache.pop(key, None)
            _reply_cache[cache_key] = (time.time() + CACHE_TTL, result)
        return result

    cooling = [n for n, _ in LANES if _hot(n)]
    log.error("All AI providers failed. errors=%s cooling=%s", errors, cooling)
    if cooling:
        wait = min(_cooldowns[n] - time.monotonic() for n in cooling)
        raise RateLimited(
            f"The free AI service is rate limited. Please try again in about {max(int(wait), 1)}s.",
            retry_after=max(wait, 1.0),
        )
    raise AIError("The free AI service is temporarily unavailable. Please try again in a moment.")
