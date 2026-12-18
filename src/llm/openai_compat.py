"""OpenAI-compatible LLM client (bare base_url; works with any compatible endpoint).

Switch provider by changing config (base_url + model) only; no code change.
Adds retry (exponential backoff + jitter) and timeout for transient failures.
"""
from __future__ import annotations

import json
import logging
import random
import time
from typing import Any, Callable, TypeVar

from openai import OpenAI
from pydantic import BaseModel

from src.config.settings import LLMSettings
from src.llm.base import LLMClient
from src.llm.runtime import get_default_runtime

T = TypeVar("T", bound=BaseModel)
logger = logging.getLogger("tms.llm.openai_compat")


class OpenAICompatClient(LLMClient):
    """LLMClient over the OpenAI SDK pointed at any OpenAI-compatible base_url."""

    def __init__(self, settings: LLMSettings, timeout: float = 30.0, max_retries: int = 3,
                 runtime=None):
        self._pinned_model = settings.model
        self._runtime = runtime
        self.max_retries = max_retries
        self._client = OpenAI(
            base_url=settings.base_url,
            api_key=settings.api_key,
            timeout=timeout,
            max_retries=0,   # disable the SDK's own retries; we do explicit backoff below
        )

    @property
    def model(self) -> str:
        """当前生效模型：有运行时状态时动态解析（热切换/多进程刷新），否则用 `.env` 固定值。"""
        rt = self._runtime or get_default_runtime()
        if rt is not None:
            try:
                return rt.active_chat_model(pinned=self._pinned_model)
            except Exception:
                logger.warning("runtime model lookup failed; fallback to pinned model", exc_info=True)
        return self._pinned_model

    def chat(self, messages: list[dict], **kwargs: Any) -> str:
        """Chat completion -> assistant text (retries transient errors)."""
        resp = self._with_retry(
            lambda: self._client.chat.completions.create(
                model=self.model, messages=messages, **kwargs
            )
        )
        return resp.choices[0].message.content or ""

    def structured(self, messages: list[dict], schema: type[T], **kwargs: Any) -> T:
        """Structured extraction -> a validated `schema` (pydantic) instance.

        Injects a JSON-schema system hint, requests JSON mode, then validates with pydantic.
        Works with any OpenAI-compatible endpoint supporting response_format=json_object.
        The API call AND the pydantic validation are BOTH inside the retry loop: some
        providers occasionally echo the schema instead of an instance, or emit malformed
        JSON — retrying draws a fresh sample instead of failing the whole node.
        """
        hint = {
            "role": "system",
            "content": (
                "Return ONLY a JSON object that is a valid INSTANCE of the schema below "
                "(fill in the actual field values). Do NOT return or echo the schema "
                "definition itself.\nSchema:\n"
                + json.dumps(schema.model_json_schema(), ensure_ascii=False)
            ),
        }

        def _call_and_validate() -> T:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=[hint, *messages],
                response_format={"type": "json_object"},
                **kwargs,
            )
            raw = resp.choices[0].message.content or "{}"
            return schema.model_validate_json(raw)   # ValidationError -> triggers a retry

        return self._with_retry(_call_and_validate)

    def _with_retry(self, fn: Callable[[], Any]) -> Any:
        """Run fn, retrying transient errors with exponential backoff + jitter."""
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                return fn()
            except Exception as exc:   # retry on any transient / provider error
                last_exc = exc
                if attempt < self.max_retries - 1:
                    # exponential backoff + jitter: ~0.5s, ~1s, ~2s, ...
                    time.sleep((2 ** attempt) * 0.5 + random.uniform(0, 0.3))
        assert last_exc is not None
        raise last_exc
