"""模型客户端：OpenAI 兼容（LiteLLM 代理），支持 function calling、并发限流、失败轮换。"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import httpx

from .config import CFG
from .log import get_logger

log = get_logger("llm")


class LLMError(Exception):
    pass


class _Semaphore:
    """跨线程的并发闸门（httpx 同步客户端 + 多线程调度）。"""

    def __init__(self, n: int):
        self._s = threading.Semaphore(max(1, n))

    def __enter__(self):
        self._s.acquire()
        return self

    def __exit__(self, *exc):
        self._s.release()
        return False


class LLMClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None):
        self.base_url = (base_url or CFG.llm_base_url).rstrip("/")
        self.api_key = api_key or CFG.llm_api_key
        self.models = [model or CFG.llm_model] + list(CFG.llm_fallback_models)
        self.models = [m for m in self.models if m]
        self._model_idx = 0
        self._gate = _Semaphore(CFG.llm_concurrency)
        self._client = httpx.Client(
            timeout=httpx.Timeout(CFG.llm_timeout, connect=15.0),
            verify=CFG.verify_tls,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        self.usage = {"prompt": 0, "completion": 0, "calls": 0, "errors": 0}

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    @property
    def current_model(self) -> str:
        return self.models[self._model_idx % len(self.models)]

    def _rotate(self) -> None:
        if len(self.models) > 1:
            self._model_idx = (self._model_idx + 1) % len(self.models)
            log.warning("切换模型 -> %s", self.current_model)

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float = 0.2, retries: int = 3) -> dict:
        """返回 assistant message dict（含 tool_calls 或 content）。"""
        payload: dict[str, Any] = {
            "model": self.current_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": CFG.llm_max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        last_err: str = ""
        for attempt in range(retries):
            with self._gate:
                try:
                    r = self._client.post(f"{self.base_url}/chat/completions", json=payload)
                except httpx.HTTPError as e:
                    last_err = f"{type(e).__name__}: {e}"
                    log.warning("模型请求异常 (%d/%d): %s", attempt + 1, retries, last_err)
                    time.sleep(2 + 3 * attempt)
                    continue

            if r.status_code == 200:
                try:
                    body = r.json()
                    msg = body["choices"][0]["message"]
                except (ValueError, KeyError, IndexError) as e:
                    last_err = f"响应解析失败: {e} body={r.text[:200]}"
                    log.warning(last_err)
                    time.sleep(2)
                    continue
                usage = body.get("usage") or {}
                self.usage["prompt"] += int(usage.get("prompt_tokens") or 0)
                self.usage["completion"] += int(usage.get("completion_tokens") or 0)
                self.usage["calls"] += 1
                return msg

            last_err = f"HTTP {r.status_code}: {r.text[:300]}"
            if r.status_code in (401, 403):
                raise LLMError(f"模型鉴权失败: {last_err}")
            if r.status_code == 404:
                raise LLMError(f"模型接口路径或模型名不存在: {last_err}")
            if r.status_code == 429:
                wait = 5 + 10 * attempt
                log.warning("模型限流 (429)，等待 %ds", wait)
                time.sleep(wait)
                continue
            log.warning("模型返回错误 (%d/%d): %s", attempt + 1, retries, last_err)
            self._rotate()
            payload["model"] = self.current_model
            time.sleep(2 + 2 * attempt)

        self.usage["errors"] += 1
        raise LLMError(f"模型调用连续失败: {last_err}")


def probe_models(base_url: str, api_key: str) -> tuple[bool, str]:
    """探测模型端点。LiteLLM 常见挂载路径都试一遍，避免猜错 base_url。"""
    raw = base_url.rstrip("/")
    candidates = [raw]
    if not raw.endswith("/v1"):
        candidates.append(raw + "/v1")
    headers = {"Authorization": f"Bearer {api_key}"}
    errors = []
    for url in candidates:
        try:
            r = httpx.get(f"{url}/models", headers=headers, timeout=20.0, verify=CFG.verify_tls)
        except Exception as e:
            errors.append(f"{url} -> {type(e).__name__}: {e}")
            continue
        if r.status_code != 200:
            errors.append(f"{url}/models -> HTTP {r.status_code}: {r.text[:150]}")
            continue
        try:
            ids = [m.get("id") for m in r.json().get("data", [])]
        except ValueError:
            errors.append(f"{url}/models -> 非 JSON: {r.text[:150]}")
            continue
        if not ids:
            errors.append(f"{url}/models -> 模型列表为空")
            continue
        return True, f"[{url}] 可用模型: " + ", ".join(str(i) for i in ids[:30])
    return False, " | ".join(errors)


def ping_chat(base_url: str, api_key: str, model: str) -> tuple[bool, str]:
    """发一次最小 chat 请求，确认模型名可用、function calling 是否支持。"""
    url = base_url.rstrip("/")
    if not url.endswith("/v1"):
        url += "/v1"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 16,
        "tools": [{
            "type": "function",
            "function": {"name": "noop", "description": "no-op",
                         "parameters": {"type": "object", "properties": {}}},
        }],
    }
    try:
        r = httpx.post(f"{url}/chat/completions", json=payload, timeout=60.0, verify=CFG.verify_tls,
                       headers={"Authorization": f"Bearer {api_key}"})
    except Exception as e:
        return False, f"连接失败: {type(e).__name__}: {e}"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}: {r.text[:250]}"
    try:
        msg = r.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError):
        return False, f"响应异常: {r.text[:200]}"
    return True, f"模型 {model} 可用；function calling {'支持' if 'tool_calls' in msg or msg.get('content') is not None else '未知'}"
