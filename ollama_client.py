"""Minimal client for the Ollama server Ollama_Assistant already uses.

Same conventions as Ollama_Assistant's ollama_client.py: native /api/chat,
OLLAMA_HOST pointing at the desktop over LAN/Tailscale, and no ambient proxy
(the model is on your network, not the internet).
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List

import requests

_NO_PROXY = {"http": None, "https": None}
_SESSION = requests.Session()


class OllamaError(RuntimeError):
    pass


class OllamaClient:
    def __init__(self, base_url: str, model: str, timeout: tuple = (5, 300)):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def reachable(self) -> bool:
        try:
            r = _SESSION.get(self.base_url + "/api/version", timeout=(3, 5), proxies=_NO_PROXY)
            return r.ok
        except requests.RequestException:
            return False

    def list_models(self) -> List[str]:
        """Names of the models installed on the Ollama server; [] if it can't be reached."""
        try:
            r = _SESSION.get(self.base_url + "/api/tags", timeout=(3, 5), proxies=_NO_PROXY)
            r.raise_for_status()
            return sorted(m["name"] for m in r.json().get("models", []) if m.get("name"))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return []

    def with_model(self, model: str) -> "OllamaClient":
        return OllamaClient(self.base_url, model, self.timeout)

    def chat(self, messages: List[Dict[str, str]], json_mode: bool = False,
             temperature: float = 0.2, stats: Dict[str, Any] | None = None) -> str:
        """Reply text. Pass a dict as `stats` to get Ollama's token counts and timings."""
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"temperature": temperature},
        }
        if json_mode:
            payload["format"] = "json"
        try:
            r = _SESSION.post(self.base_url + "/api/chat", json=payload,
                              timeout=self.timeout, proxies=_NO_PROXY)
        except requests.RequestException as exc:
            raise OllamaError(f"Could not reach Ollama at {self.base_url}: {exc}") from exc
        if r.status_code == 400 and "think" in r.text:
            # Older Ollama or a model without a thinking switch: retry without it.
            payload.pop("think", None)
            r = _SESSION.post(self.base_url + "/api/chat", json=payload,
                              timeout=self.timeout, proxies=_NO_PROXY)
        if not r.ok:
            raise OllamaError(f"Ollama returned {r.status_code}: {r.text[:300]}")
        data = r.json()
        if stats is not None:
            stats["model"] = data.get("model") or self.model
            stats["tokens_out"] = data.get("eval_count")
            stats["tokens_in"] = data.get("prompt_eval_count")
            ns = data.get("eval_duration") or 0
            stats["tok_per_s"] = round(data["eval_count"] / (ns / 1e9), 1) if ns and data.get("eval_count") else None
        content = (data.get("message") or {}).get("content", "")
        # Some models still wrap output in <think> tags; drop them.
        return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()

    def chat_json(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        text = self.chat(messages, json_mode=True)
        return parse_json_reply(text)


def parse_json_reply(text: str) -> Dict[str, Any]:
    """Pull a JSON object out of a model reply, tolerating code fences/prose."""
    text = text.strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            value = json.loads(m.group(0))
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    raise OllamaError("Model did not return valid JSON")
