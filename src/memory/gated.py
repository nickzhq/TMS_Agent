"""GatedMemory：给 mem0 写入口加跨进程写闸门（2026-12-17）。

- add / delete / update / reset 等写操作在 `gate.shared()` 内执行（cutover 的 exclusive 会等待/阻塞它们）；
- search 与其它只读属性直接透传，不加锁；
- 覆盖 ws `_spawn_learn` 后台线程里的 `get_memory().add(...)`（经 deps.get_memory 返回本包装）。
"""
from __future__ import annotations

from typing import Any

from src.memory.base import Memory

_WRITE_METHODS = ("add", "delete", "update", "reset", "delete_all")


class GatedMemory(Memory):
    """Memory wrapper that serializes writes through a cross-process write gate."""

    def __init__(self, inner: Memory, gate: Any):
        self._inner = inner
        self._gate = gate

    @property
    def inner(self) -> Memory:
        return self._inner

    def add(self, user_id: str, content: str, metadata: dict | None = None) -> None:
        with self._gate.shared():
            self._inner.add(user_id, content, metadata)

    def search(self, user_id: str, query: str, top_k: int = 5) -> list[dict]:
        return self._inner.search(user_id, query, top_k)

    def __getattr__(self, name: str):
        attr = getattr(self._inner, name)
        if name in _WRITE_METHODS and callable(attr):
            def _wrapped(*args, **kwargs):
                with self._gate.shared():
                    return attr(*args, **kwargs)

            return _wrapped
        return attr
