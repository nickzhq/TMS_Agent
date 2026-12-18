"""模型候选选择策略（纯函数，无网络 / 无副作用；2026-12-17 动态模型基础层）。

聊天模型优先级（拒绝百炼 `auto`：不支持图像识别，不能做本项目主模型）：
1. **Qwen 系列**：`^qwen(\\d+(?:\\.\\d+)?)-max$`，按版本数字元组降序取最新
   （`3.10 > 3.8`，`4 > 3.8`）；自然排除 `qwen-image-*` / `qwen-audio-*` / `*-flash` / `*-preview`。
2. **DeepSeek 兜底**：`^deepseek-v(\\d+(?:\\.\\d+)?)-flash(?:-(\\d{4}))?$`
   - **只收 flash，排除 pro**（用户确认：flash 支持视觉，pro 不支持）；
   - 排序：先比版本（`4.1 > 4`），同版本内「带日期最新 > 无日期 > 旧日期」
     （例：`deepseek-v4.1-flash-1214 > deepseek-v4.1-flash-1017 > deepseek-v4.1-flash > deepseek-v4-flash-0731`）。
3. 无匹配返回 None（由调用方回退 `.env` 的固定模型）。

Embedding 候选：`^qwen(\\d+(?:\\.\\d+)?)-text-embedding(?:-flash)?$`
   - 版本降序；同版本标准版 > flash 版。

所有名称匹配前 strip + lower；`deny` 列表按小写精确排除（应急黑名单 `LLM_MODEL_DENY`）。
"""
from __future__ import annotations

import re
from typing import Iterable

__all__ = [
    "version_tuple",
    "rank_qwen_max",
    "rank_deepseek_flash",
    "rank_chat_models",
    "pick_chat_model",
    "rank_embedding_models",
    "pick_embedding_model",
]

_RE_QWEN_MAX = re.compile(r"^qwen(\d+(?:\.\d+)?)-max$")
_RE_DEEPSEEK_FLASH = re.compile(r"^deepseek-v(\d+(?:\.\d+)?)-flash(?:-(\d{4}))?$")
_RE_QWEN_EMBED = re.compile(r"^qwen(\d+(?:\.\d+)?)-text-embedding(?:(-flash))?$")


def version_tuple(raw: str) -> tuple[int, ...]:
    """把 `3.8` / `4` / `4.1` 解析成可比较的数字元组；去掉尾部的 0（`4.0 == 4`）。

    注意：不能直接字符串排序（`"3.8" > "3.10"` 是错的）。
    """
    parts = [int(p) for p in str(raw or "").split(".") if p != ""]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _clean_ids(ids: Iterable[str] | None, deny: Iterable[str] | None = None) -> list[str]:
    denied = {str(d).strip().lower() for d in (deny or ()) if str(d).strip()}
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids or []:
        mid = str(raw or "").strip()
        if not mid:
            continue
        low = mid.lower()
        if low == "auto" or low in denied or low in seen:
            continue
        seen.add(low)
        out.append(mid)
    return out


def rank_qwen_max(ids: Iterable[str] | None, deny: Iterable[str] | None = None) -> list[str]:
    """匹配 `qwen{数字}-max` 的候选，按版本降序。"""
    hits: list[tuple[tuple[int, ...], str]] = []
    for mid in _clean_ids(ids, deny):
        m = _RE_QWEN_MAX.match(mid.lower())
        if m:
            hits.append((version_tuple(m.group(1)), mid))
    hits.sort(key=lambda x: (x[0], x[1].lower()), reverse=True)
    return [mid for _, mid in hits]


def rank_deepseek_flash(ids: Iterable[str] | None,
                        deny: Iterable[str] | None = None) -> list[str]:
    """匹配 `deepseek-v{数字}-flash[-{MMDD}]`（排除 pro），版本优先、同版本日期最新优先。"""
    hits: list[tuple[tuple[int, ...], int, int, str]] = []
    for mid in _clean_ids(ids, deny):
        m = _RE_DEEPSEEK_FLASH.match(mid.lower())
        if not m:
            continue
        ver = version_tuple(m.group(1))
        date_s = m.group(2) or ""
        has_date = 1 if date_s else 0
        date_v = int(date_s) if date_s else 0
        hits.append((ver, has_date, date_v, mid))
    hits.sort(key=lambda x: (x[0], x[1], x[2], x[3].lower()), reverse=True)
    return [mid for *_, mid in hits]


def rank_chat_models(ids: Iterable[str] | None,
                     deny: Iterable[str] | None = None) -> list[str]:
    """聊天模型候选总排序：Qwen max 全部在前，DeepSeek flash 兜底在后（均按策略排序）。"""
    return rank_qwen_max(ids, deny) + rank_deepseek_flash(ids, deny)


def pick_chat_model(ids: Iterable[str] | None,
                    deny: Iterable[str] | None = None) -> str | None:
    """按策略选一个聊天模型；无匹配返回 None（调用方回退固定 `.env` 模型）。"""
    ranked = rank_chat_models(ids, deny)
    return ranked[0] if ranked else None


def rank_embedding_models(ids: Iterable[str] | None,
                          deny: Iterable[str] | None = None) -> list[str]:
    """匹配 `qwen{数字}-text-embedding[-flash]`：版本降序，同版本标准版优先于 flash。"""
    hits: list[tuple[tuple[int, ...], int, str]] = []
    for mid in _clean_ids(ids, deny):
        m = _RE_QWEN_EMBED.match(mid.lower())
        if not m:
            continue
        ver = version_tuple(m.group(1))
        is_flash = 1 if m.group(2) else 0
        hits.append((ver, 1 - is_flash, mid))
    hits.sort(key=lambda x: (x[0], x[1], x[2].lower()), reverse=True)
    return [mid for _, _, mid in hits]


def pick_embedding_model(ids: Iterable[str] | None,
                         deny: Iterable[str] | None = None) -> str | None:
    """按策略选一个 embedding 模型；无匹配返回 None。"""
    ranked = rank_embedding_models(ids, deny)
    return ranked[0] if ranked else None
