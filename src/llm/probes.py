"""LLM / embedding 能力探针 + `/models` 发现（2026-12-17 动态模型基础层）。

- 聊天候选必须过两项最小探针：**小图视觉（image_url）+ JSON mode（response_format=json_object）**；
- embedding 候选必须过：`embeddings.create(model, input, dimensions=dims)` 且返回向量长度 == dims；
- `/models` 发现：聊天用主端点，embedding 用独立端点（`embedding_base_url/key`，空则回退主端点）。

失败分类 `error_kind`：
  ok / model_unavailable（404 / model_not_found）/ auth / transient（超时/限流/5xx）
  / capability（模型不支持该能力）/ config / failed。

探针只验证「能力是否可用」，不负责选模型（见 model_select.py）；离线测试通过传入 fake client
注入，不访问网络。
"""
from __future__ import annotations

import base64
import json
import os
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any

from src.config.settings import LLMSettings

__all__ = [
    "ProbeResult",
    "classify_error",
    "chat_endpoint",
    "embedding_endpoint",
    "list_models",
    "make_tiny_png",
    "probe_chat_json",
    "probe_chat_model",
    "probe_chat_vision",
    "probe_embedding_model",
]


@dataclass
class ProbeResult:
    """探针结果（可序列化进 runtime state / API 响应）。"""

    ok: bool
    model: str
    kind: str                               # chat | embedding
    error_kind: str = "ok"                  # ok|model_unavailable|auth|transient|capability|config|failed
    reason: str = ""
    checks: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "model": self.model, "kind": self.kind,
                "error_kind": self.error_kind, "reason": self.reason,
                "checks": dict(self.checks)}


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v > 0 else default
    except ValueError:
        return default


def chat_endpoint(llm: LLMSettings) -> tuple[str, str]:
    """聊天端点 (base_url, api_key)。"""
    return (str(getattr(llm, "base_url", "") or "").strip(),
            str(getattr(llm, "api_key", "") or "").strip())


def embedding_endpoint(llm: LLMSettings) -> tuple[str, str]:
    """embedding 端点（独立配置优先，空回退主聊天端点）。"""
    base = str(getattr(llm, "embedding_base_url", "") or "").strip()
    key = str(getattr(llm, "embedding_api_key", "") or "").strip()
    if not base or not key:
        b2, k2 = chat_endpoint(llm)
        base = base or b2
        key = key or k2
    return base, key


def _build_client(base_url: str, api_key: str, timeout: float | None = None):
    from openai import OpenAI

    if not base_url or not api_key:
        raise ValueError("endpoint base_url/api_key 未配置")
    t = timeout if timeout is not None else _env_float("LLM_PROBE_TIMEOUT_S", 10.0)
    return OpenAI(base_url=base_url, api_key=api_key, timeout=t, max_retries=0)


def make_tiny_png(width: int = 16, height: int = 16) -> bytes:
    """纯 stdlib 生成一张合法的小 PNG（红绿块），供视觉探针用；无需 PIL。"""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    raw = bytearray()
    for y in range(height):
        raw.append(0)                                   # filter type 0
        for x in range(width):
            raw.extend((255 if x < width // 2 else 0,
                        255 if y < height // 2 else 0,
                        128))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw))) + _chunk(b"IEND", b""))


def classify_error(exc: BaseException, stage: str = "") -> tuple[str, str]:
    """把 provider 异常归类为 (error_kind, message)。区分「模型不存在」和 transient 是关键。"""
    msg = str(exc) or type(exc).__name__
    low = msg.lower()
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None

    # 模型不可用（下线/未部署/名字不存在）——调用方据此触发 rescue；transient 不能走这里
    if status == 404 or any(k in low for k in (
            "model_not_found", "model not found", "model_not_exist",
            "does not exist", "invalid model", "unsupported model", "unknown model")):
        return "model_unavailable", msg

    if status in (401, 403) or any(k in low for k in (
            "invalid api key", "incorrect api key", "unauthorized", "authentication")):
        return "auth", msg

    if status in (408, 409, 425, 429) or (status is not None and 500 <= status < 600):
        return "transient", msg
    name = type(exc).__name__.lower()
    if any(k in name for k in (
            "timeout", "connection", "ratelimit", "internalserver", "apiconnection",
            "apitimeout", "serviceunavailable")):
        return "transient", msg

    if status in (400, 422) or any(k in low for k in (
            "image", "vision", "multimodal", "content", "response_format", "json_object",
            "dimension", "input type")):
        if stage in ("vision", "json", "embedding"):
            return "capability", msg
    return "failed", msg


def _content_of(resp: Any) -> str:
    """兼容 SDK 对象 / dict / content list 的文本提取。"""
    try:
        choices = getattr(resp, "choices", None)
        if choices is None and isinstance(resp, dict):
            choices = resp.get("choices")
        if not choices:
            return ""
        first = choices[0]
        msg = getattr(first, "message", None)
        if msg is None and isinstance(first, dict):
            msg = first.get("message")
        if msg is None:
            return ""
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        if isinstance(content, list):
            return "".join(
                str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in content)
        return str(content or "")
    except Exception:
        return ""


def _parse_json_object(text: str) -> dict | None:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("```")]
        raw = "\n".join(lines).strip()
    try:
        val = json.loads(raw)
    except Exception:
        return None
    return val if isinstance(val, dict) else None


def _vision_messages() -> list[dict]:
    png = base64.b64encode(make_tiny_png()).decode("ascii")
    return [{"role": "user", "content": [
        {"type": "text", "text": "这是一张红绿纯色测试图片。请只回复：OK"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
    ]}]


def probe_chat_vision(llm: LLMSettings, model: str, *, timeout: float | None = None,
                      client: Any = None) -> ProbeResult:
    """单测视觉能力：发一张内置极小 PNG，要求模型返回非空文本。"""
    model = str(model or "").strip()
    if not model:
        return ProbeResult(False, "", "chat", "config", "model is empty", {})
    if client is None:
        base, key = chat_endpoint(llm)
        if not base or not key:
            return ProbeResult(False, model, "chat", "config",
                               "chat endpoint not configured (base_url/api_key)", {})
        try:
            client = _build_client(base, key, timeout)
        except Exception as exc:
            return ProbeResult(False, model, "chat", "failed", str(exc)[:300], {})
    try:
        resp = client.chat.completions.create(
            model=model, messages=_vision_messages(), max_tokens=32, temperature=0)
        text = _content_of(resp).strip()
        if not text:
            return ProbeResult(False, model, "chat", "capability",
                               "vision probe returned empty content", {"vision": False})
        return ProbeResult(True, model, "chat", "ok", "", {"vision": True})
    except Exception as exc:
        kind, msg = classify_error(exc, "vision")
        return ProbeResult(False, model, "chat", kind,
                           f"vision probe failed: {msg[:280]}", {"vision": False})


def probe_chat_json(llm: LLMSettings, model: str, *, timeout: float | None = None,
                    client: Any = None) -> ProbeResult:
    """单测 JSON mode：response_format=json_object 且返回合法 JSON 对象。"""
    model = str(model or "").strip()
    if not model:
        return ProbeResult(False, "", "chat", "config", "model is empty", {})
    if client is None:
        base, key = chat_endpoint(llm)
        if not base or not key:
            return ProbeResult(False, model, "chat", "config",
                               "chat endpoint not configured (base_url/api_key)", {})
        try:
            client = _build_client(base, key, timeout)
        except Exception as exc:
            return ProbeResult(False, model, "chat", "failed", str(exc)[:300], {})
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": "Return ONLY a valid JSON object."},
                      {"role": "user", "content": 'Return {"ok": true}'}],
            response_format={"type": "json_object"},
            max_tokens=64, temperature=0)
        raw = _content_of(resp).strip()
        if _parse_json_object(raw) is None:
            return ProbeResult(False, model, "chat", "capability",
                               f"json probe invalid response: {raw[:120]!r}", {"json": False})
        return ProbeResult(True, model, "chat", "ok", "", {"json": True})
    except Exception as exc:
        kind, msg = classify_error(exc, "json")
        return ProbeResult(False, model, "chat", kind,
                           f"json probe failed: {msg[:280]}", {"json": False})


def probe_chat_model(llm: LLMSettings, model: str, *, timeout: float | None = None,
                     client: Any = None) -> ProbeResult:
    """聊天模型完整探针：先视觉、后 JSON mode；任一失败即不可用。"""
    model = str(model or "").strip()
    if not model:
        return ProbeResult(False, "", "chat", "config", "model is empty", {})
    if client is None:
        base, key = chat_endpoint(llm)
        if not base or not key:
            return ProbeResult(False, model, "chat", "config",
                               "chat endpoint not configured (base_url/api_key)", {})
        try:
            client = _build_client(base, key, timeout)
        except Exception as exc:
            return ProbeResult(False, model, "chat", "failed", str(exc)[:300], {})
    v = probe_chat_vision(llm, model, timeout=timeout, client=client)
    if not v.ok:
        return v
    j = probe_chat_json(llm, model, timeout=timeout, client=client)
    checks = {**v.checks, **j.checks}
    if not j.ok:
        return ProbeResult(False, model, "chat", j.error_kind, j.reason, checks)
    return ProbeResult(True, model, "chat", "ok", "", checks)


def _embedding_vectors(resp: Any) -> list[list[float]]:
    data = getattr(resp, "data", None)
    if data is None and isinstance(resp, dict):
        data = resp.get("data")
    out: list[list[float]] = []
    for item in data or []:
        vec = getattr(item, "embedding", None)
        if vec is None and isinstance(item, dict):
            vec = item.get("embedding")
        if vec is None:
            continue
        if isinstance(vec, (list, tuple)):
            out.append(list(vec))
    return out


def probe_embedding_model(llm: LLMSettings, model: str, *, dims: int = 0,
                          timeout: float | None = None, client: Any = None) -> ProbeResult:
    """embedding 探针：可调用 + 返回向量长度 == dims（dims=0 时不校验长度）。"""
    model = str(model or "").strip()
    if not model:
        return ProbeResult(False, "", "embedding", "config", "model is empty", {})
    checks: dict[str, Any] = {}
    if dims:
        checks["expected_dims"] = int(dims)
    if client is None:
        base, key = embedding_endpoint(llm)
        if not base or not key:
            return ProbeResult(False, model, "embedding", "config",
                               "embedding endpoint not configured (base_url/api_key)", checks)
        try:
            client = _build_client(base, key, timeout)
        except Exception as exc:
            return ProbeResult(False, model, "embedding", "failed", str(exc)[:300], checks)
    kwargs: dict[str, Any] = {"model": model, "input": ["ping"]}
    if dims:
        kwargs["dimensions"] = int(dims)
    try:
        resp = client.embeddings.create(**kwargs)
        vecs = _embedding_vectors(resp)
        if not vecs or not vecs[0]:
            return ProbeResult(False, model, "embedding", "capability",
                               "embedding probe returned empty vector", checks)
        got = len(vecs[0])
        checks["dims"] = got
        if dims and got != int(dims):
            return ProbeResult(False, model, "embedding", "capability",
                               f"dimension mismatch: got {got}, expected {dims}", checks)
        return ProbeResult(True, model, "embedding", "ok", "", checks)
    except Exception as exc:
        kind, msg = classify_error(exc, "embedding")
        return ProbeResult(False, model, "embedding", kind,
                           f"embedding probe failed: {msg[:280]}", checks)


def list_models(llm: LLMSettings, *, embedding: bool = False,
                timeout: float | None = None, client: Any = None) -> list[str]:
    """查询端点 `/models`（embedding=True 用独立 endpoint；空回退主端点）；返回模型 id 列表。"""
    if client is None:
        base, key = embedding_endpoint(llm) if embedding else chat_endpoint(llm)
        if not base or not key:
            raise ValueError("endpoint base_url/api_key 未配置")
        client = _build_client(base, key, timeout)
    resp = client.models.list()
    items = getattr(resp, "data", None)
    if items is None and isinstance(resp, dict):
        items = resp.get("data")
    out: list[str] = []
    for it in items or []:
        mid = getattr(it, "id", None)
        if mid is None and isinstance(it, dict):
            mid = it.get("id")
        if mid:
            out.append(str(mid))
    return out
