"""LLM provider factories for the router (10.7). HTTP is injected; nothing here makes a call by itself.

Ollama = local (allowed for sensitive strategy/trade data). Gemini = remote, non-sensitive tasks ONLY (V14): the router
refuses to send sensitive tasks to a non-local provider regardless of configuration. Keys go in headers, never URLs/logs.
"""
from __future__ import annotations

from typing import Callable

from .llm import Provider

Post = Callable[[str, dict, dict], dict]       # (url, headers, json_body) -> parsed JSON


def httpx_json_post(url: str, headers: dict, body: dict) -> dict:
    """Real transport for the providers. Local Ollama is slow on CPU, hence the long timeout."""
    import httpx
    r = httpx.post(url, headers=headers, json=body, timeout=180.0)
    r.raise_for_status()
    return r.json()


def ollama_provider(base_url: str, model: str, post: Post) -> Provider:
    url = base_url.rstrip("/") + "/api/generate"

    def call(prompt: str) -> str:
        return post(url, {}, {"model": model, "prompt": prompt, "stream": False})["response"]
    return Provider("ollama", call, local=True)


def gemini_provider(api_key: str, model: str, post: Post, cost_per_call: float = 0.0) -> Provider:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def call(prompt: str) -> str:
        r = post(url, {"x-goog-api-key": api_key}, {"contents": [{"parts": [{"text": prompt}]}]})
        return r["candidates"][0]["content"]["parts"][0]["text"]
    return Provider("gemini", call, local=False, cost_per_call=cost_per_call)
