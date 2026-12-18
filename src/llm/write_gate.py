"""Embedding 迁移跨进程写闸门（2026-12-17）。

目的：cutover 的「最后增量追平 + 原子切换 runtime」窗口必须挡住所有 mem0 写入，
否则旧模型写入会落到旧 collection，新 collection 漏数据。

- **Postgres 模式**：session 级 advisory lock（**shared/exclusive**）：
  - mem0 写（add / delete / update 等）持 **shared** 锁（可并发）；
  - cutover 持 **exclusive** 锁（等已有写结束，并阻塞新写毫秒~秒级）；
  - 命名空间用两参数 `(namespace, key)`，与 jobs partition 锁（`hashtext(...)` 单 bigint）隔离。
- **SQLite/本地模式**：文件锁（Windows `msvcrt` / Unix `fcntl`）串行化写与 cutover；
  迁移的 Qdrant 在线蓝绿本身只支持 server 模式，文件锁仅保证本地/测试的写闸门语义。

写闸门只包 mem0 写入口（`Mem0Memory.add` 等），读/search 不需要闸门。
"""
from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger("tms.llm.write_gate")

__all__ = [
    "PG_GATE_NAMESPACE",
    "PG_GATE_KEY",
    "WriteGateTimeout",
    "PostgresWriteGate",
    "LocalFileWriteGate",
    "write_gate_for_runtime",
]

# 两参数 advisory 锁命名空间（与 jobs partition 的单参数 hashtext 锁隔离）
PG_GATE_NAMESPACE = 20261217
PG_GATE_KEY = 1
LOCK_FILE_NAME = "llm_embedding_write_gate.lock"


class WriteGateTimeout(RuntimeError):
    """获取写闸门超时。"""


class PostgresWriteGate:
    """PG session advisory lock：shared = mem0 写，exclusive = cutover。"""

    def __init__(self, dsn: str, *, namespace: int = PG_GATE_NAMESPACE,
                 gate_key: int = PG_GATE_KEY,
                 poll_s: float = 0.05):
        self.dsn = str(dsn or "")
        self.namespace = int(namespace)
        self.gate_key = int(gate_key)
        self.poll_s = float(poll_s)

    def _connect(self):
        import psycopg

        return psycopg.connect(self.dsn, autocommit=True)

    @contextlib.contextmanager
    def shared(self) -> Iterator[None]:
        conn = self._connect()
        try:
            conn.execute("SELECT pg_advisory_lock_shared(%s, %s)",
                         (self.namespace, self.gate_key))
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    conn.execute("SELECT pg_advisory_unlock_shared(%s, %s)",
                                 (self.namespace, self.gate_key))
        finally:
            conn.close()

    @contextlib.contextmanager
    def exclusive(self, timeout: float | None = None) -> Iterator[None]:
        conn = self._connect()
        acquired = False
        try:
            deadline = (time.monotonic() + float(timeout)) if timeout else None
            while True:
                row = conn.execute("SELECT pg_try_advisory_lock(%s, %s)",
                                   (self.namespace, self.gate_key)).fetchone()
                if row and row[0]:
                    acquired = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    raise WriteGateTimeout(
                        f"等待 embedding 写闸门超时（{timeout}s）：仍有 mem0 写入未结束")
                time.sleep(self.poll_s)
            yield
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    conn.execute("SELECT pg_advisory_unlock(%s, %s)",
                                 (self.namespace, self.gate_key))
            conn.close()


class LocalFileWriteGate:
    """本地/测试用文件锁（shared 与 exclusive 共用一把独占文件锁，写会短暂串行）。"""

    def __init__(self, path: str | Path, *, poll_s: float = 0.05):
        self.path = Path(path)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.poll_s = float(poll_s)

    @contextlib.contextmanager
    def _locked(self, timeout: float | None = None) -> Iterator[None]:
        f = open(self.path, "a+b")
        try:
            self._acquire(f, timeout)
            try:
                yield
            finally:
                self._release(f)
        finally:
            f.close()

    def _acquire(self, f, timeout: float | None) -> None:
        deadline = (time.monotonic() + float(timeout)) if timeout else None
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    return
                except OSError:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise WriteGateTimeout("等待 embedding 写闸门超时")
                    time.sleep(self.poll_s)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except OSError:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise WriteGateTimeout("等待 embedding 写闸门超时")
                    time.sleep(self.poll_s)

    def _release(self, f) -> None:
        with contextlib.suppress(Exception):
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def shared(self):
        return self._locked()

    def exclusive(self, timeout: float | None = None):
        return self._locked(timeout=timeout)


def write_gate_for_runtime(runtime: Any, settings: Any = None):
    """按 runtime state 存储后端构造对应写闸门（PG advisory / 本地文件锁）。"""
    store = getattr(runtime, "store", None)
    provider = str(getattr(store, "provider", "") or "").lower()
    if provider == "postgres":
        dsn = (str(getattr(store, "dsn", "") or "")
               or str(getattr(getattr(settings, "postgres", None), "dsn", "") or "")
               or os.getenv("POSTGRES_DSN", "") or "").strip()
        if not dsn:
            raise RuntimeError("Postgres write gate requires POSTGRES_DSN")
        return PostgresWriteGate(dsn)
    raw_path = str(getattr(store, "sqlite_path", "") or "").strip()
    if raw_path:
        base_dir = Path(raw_path).expanduser().parent
    else:
        base_dir = Path(__file__).resolve().parents[2] / "data"
    return LocalFileWriteGate(base_dir / LOCK_FILE_NAME)
