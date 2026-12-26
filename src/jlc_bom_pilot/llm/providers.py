"""Zero-dependency multi-vendor LLM client supporting 10+ global model vendors.

Supported protocol families:
- OpenAI Chat Completions compatible (OpenAI, DeepSeek, Qwen, GLM, Kimi, MiniMax, Doubao, xAI, OpenRouter)
- Anthropic Messages API (Claude)
- Google Gemini REST API (Gemini)
- Deterministic local baseline (`deterministic`) for reproducible offline testing & baseline A/B
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ProviderSpec:
    vendor: str
    protocol: str  # "openai" | "anthropic" | "google" | "deterministic"
    env_key: str
    env_base_url: str
    env_model: str
    default_base_url: str
    default_model: str


PROVIDER_REGISTRY: dict[str, ProviderSpec] = {
    "deterministic": ProviderSpec(
        vendor="Deterministic Baseline",
        protocol="deterministic",
        env_key="",
        env_base_url="",
        env_model="",
        default_base_url="",
        default_model="rule-engine-v1",
    ),
    "openai": ProviderSpec(
        vendor="OpenAI",
        protocol="openai",
        env_key="OPENAI_API_KEY",
        env_base_url="OPENAI_BASE_URL",
        env_model="OPENAI_MODEL",
        default_base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
    ),
    "anthropic": ProviderSpec(
        vendor="Anthropic",
        protocol="anthropic",
        env_key="ANTHROPIC_API_KEY",
        env_base_url="ANTHROPIC_BASE_URL",
        env_model="ANTHROPIC_MODEL",
        default_base_url="https://api.anthropic.com",
        default_model="claude-3-5-sonnet-20241022",
    ),
    "google": ProviderSpec(
        vendor="Google",
        protocol="google",
        env_key="GEMINI_API_KEY",
        env_base_url="GEMINI_BASE_URL",
        env_model="GEMINI_MODEL",
        default_base_url="https://generativelanguage.googleapis.com/v1beta",
        default_model="gemini-2.5-flash",
    ),
    "deepseek": ProviderSpec(
        vendor="DeepSeek",
        protocol="openai",
        env_key="DEEPSEEK_API_KEY",
        env_base_url="DEEPSEEK_BASE_URL",
        env_model="DEEPSEEK_MODEL",
        default_base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
    ),
    "qwen": ProviderSpec(
        vendor="Alibaba Qwen",
        protocol="openai",
        env_key="QWEN_API_KEY",
        env_base_url="QWEN_BASE_URL",
        env_model="QWEN_MODEL",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen-plus",
    ),
    "glm": ProviderSpec(
        vendor="Zhipu GLM",
        protocol="openai",
        env_key="GLM_API_KEY",
        env_base_url="GLM_BASE_URL",
        env_model="GLM_MODEL",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        default_model="glm-4-plus",
    ),
    "kimi": ProviderSpec(
        vendor="Moonshot Kimi",
        protocol="openai",
        env_key="KIMI_API_KEY",
        env_base_url="KIMI_BASE_URL",
        env_model="KIMI_MODEL",
        default_base_url="https://api.moonshot.cn/v1",
        default_model="moonshot-v1-32k",
    ),
    "minimax": ProviderSpec(
        vendor="MiniMax",
        protocol="openai",
        env_key="MINIMAX_API_KEY",
        env_base_url="MINIMAX_BASE_URL",
        env_model="MINIMAX_MODEL",
        default_base_url="https://api.minimax.chat/v1",
        default_model="MiniMax-Text-01",
    ),
    "doubao": ProviderSpec(
        vendor="ByteDance Doubao",
        protocol="openai",
        env_key="DOUBAO_API_KEY",
        env_base_url="DOUBAO_BASE_URL",
        env_model="DOUBAO_MODEL",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_model="doubao-1-5-pro-32k-250115",
    ),
    "xai": ProviderSpec(
        vendor="xAI",
        protocol="openai",
        env_key="XAI_API_KEY",
        env_base_url="XAI_BASE_URL",
        env_model="XAI_MODEL",
        default_base_url="https://api.x.ai/v1",
        default_model="grok-3-mini",
    ),
    "openrouter": ProviderSpec(
        vendor="OpenRouter",
        protocol="openai",
        env_key="OPENROUTER_API_KEY",
        env_base_url="OPENROUTER_BASE_URL",
        env_model="OPENROUTER_MODEL",
        default_base_url="https://openrouter.ai/api/v1",
        default_model="openai/gpt-4o-mini",
    ),
}


def load_dotenv(env_path: str | Path = ".env") -> None:
    """Minimal zero-dependency .env loader (does not overwrite existing env vars)."""
    p = Path(env_path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


def extract_json_object(text: str) -> dict[str, Any]:
    """Robustly extract the final JSON object from LLM output.

    Safely strips `<think>...</think>` reasoning blocks (DeepSeek-R1 / QwQ / Claude thinking),
    scans fenced JSON blocks from last to first, and falls back to balanced JSON decoding.
    """
    raw = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # If reasoning output was truncated inside an unclosed <think> block, discard it so
    # half-finished internal thoughts are never misread as final JSON decisions.
    raw = re.sub(r"<think>.*$", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()

    # Prefer the LAST fenced JSON block (final answer after reasoning)
    fences = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
    for block in reversed(fences):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # Balanced JSON scan from raw text
    decoder = json.JSONDecoder()
    idx = 0
    last_dict: dict[str, Any] | None = None
    while idx < len(raw):
        brace = raw.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end_idx = decoder.raw_decode(raw, brace)
            if isinstance(obj, dict):
                last_dict = obj
            idx = max(end_idx, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1

    if last_dict is not None:
        return last_dict
    raise ValueError("No valid top-level JSON object found in LLM response")


@dataclass
class LlmResponse:
    provider: str
    vendor: str
    model: str
    parsed: dict[str, Any]
    raw_text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0


class MultiProviderLlmClient:
    """Unified JSON-mode LLM caller across 10+ global model providers."""

    def __init__(
        self,
        provider: str = "deterministic",
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_sec: int = 90,
    ) -> None:
        load_dotenv()
        key = provider.strip().lower()
        if key not in PROVIDER_REGISTRY:
            raise ValueError(f"Unsupported provider '{provider}'. Supported: {', '.join(PROVIDER_REGISTRY)}")
        self.provider = key
        self.spec = PROVIDER_REGISTRY[key]
        self.model = model or os.environ.get(self.spec.env_model) or self.spec.default_model
        self.api_key = api_key or (os.environ.get(self.spec.env_key, "") if self.spec.env_key else "")
        self.base_url = (
            base_url
            or (os.environ.get(self.spec.env_base_url) if self.spec.env_base_url else "")
            or self.spec.default_base_url
        ).rstrip("/")
        self.timeout_sec = timeout_sec

    def is_configured(self) -> bool:
        return self.spec.protocol == "deterministic" or bool(self.api_key)

    def complete_json(self, system_prompt: str, user_prompt: str) -> LlmResponse:
        if self.spec.protocol == "deterministic":
            raise RuntimeError("deterministic provider should be handled by local rule planner")
        if not self.api_key:
            raise RuntimeError(
                f"API key missing for provider '{self.provider}'. Set environment variable {self.spec.env_key}."
            )

        t0 = time.perf_counter()
        if self.spec.protocol == "openai":
            raw_text, p_tok, c_tok = self._call_openai(system_prompt, user_prompt)
        elif self.spec.protocol == "anthropic":
            raw_text, p_tok, c_tok = self._call_anthropic(system_prompt, user_prompt)
        elif self.spec.protocol == "google":
            raw_text, p_tok, c_tok = self._call_google(system_prompt, user_prompt)
        else:
            raise ValueError(f"Unknown protocol: {self.spec.protocol}")

        latency = int((time.perf_counter() - t0) * 1000)
        parsed = extract_json_object(raw_text)
        return LlmResponse(
            provider=self.provider,
            vendor=self.spec.vendor,
            model=self.model,
            parsed=parsed,
            raw_text=raw_text,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            latency_ms=latency,
        )

    def _post_json(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        max_retries: int = 2,
    ) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                if exc.code in {429, 500, 502, 503, 504} and attempt < max_retries:
                    time.sleep(1.5 * (2**attempt))
                    last_exc = exc
                    continue
                raise RuntimeError(f"HTTP {exc.code} from {url}: {err_body[:400]}") from exc
            except urllib.error.URLError as exc:
                if attempt < max_retries:
                    time.sleep(1.5 * (2**attempt))
                    last_exc = exc
                    continue
                raise RuntimeError(f"Network error calling {url}: {exc}") from exc
        raise RuntimeError(f"Failed calling {url} after retries: {last_exc}")

    def _call_openai(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        data = self._post_json(url, headers, body)
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise RuntimeError(f"Empty choices returned by provider '{self.provider}' ({self.model})")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        if not content:
            raise RuntimeError(f"Empty content returned by provider '{self.provider}' ({self.model})")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return str(content), int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)

    def _call_anthropic(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        url = f"{self.base_url}/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": self.model,
            "max_tokens": 4096,
            "temperature": 0.1,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        data = self._post_json(url, headers, body)
        blocks = data.get("content") if isinstance(data.get("content"), list) else []
        text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip():
            raise RuntimeError(f"Empty content returned by Anthropic ({self.model})")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return text, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)

    def _call_google(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        # Pass API key via x-goog-api-key header instead of URL query string so keys never leak in error logs
        url = f"{self.base_url}/models/{self.model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        body = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        data = self._post_json(url, headers, body)
        cands = data.get("candidates") if isinstance(data.get("candidates"), list) else []
        first_content = cands[0].get("content") if cands and isinstance(cands[0], dict) else None
        parts = first_content.get("parts") if isinstance(first_content, dict) and isinstance(first_content.get("parts"), list) else []
        text = "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and "text" in p)
        if not text.strip():
            raise RuntimeError(f"Empty candidates returned by Google Gemini ({self.model})")
        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        return (
            text,
            int(usage.get("promptTokenCount") or 0),
            int(usage.get("candidatesTokenCount") or 0),
        )


def list_configured_providers() -> list[dict[str, Any]]:
    """Return status of all 10+ supported global model vendors."""
    load_dotenv()
    rows: list[dict[str, Any]] = []
    for key, spec in PROVIDER_REGISTRY.items():
        if key == "deterministic":
            continue
        has_key = bool(os.environ.get(spec.env_key, "").strip())
        rows.append(
            {
                "provider": key,
                "vendor": spec.vendor,
                "protocol": spec.protocol,
                "env_key": spec.env_key,
                "model": os.environ.get(spec.env_model) or spec.default_model,
                "configured": has_key,
            }
        )
    return rows
