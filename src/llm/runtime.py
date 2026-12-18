"""LLM 运行时状态（单一事实源；2026-12-17 动态模型基础层）。

保存「当前生效」的聊天 / embedding 模型、迁移快照与升级审计历史：
- 存储复用 `DualStore`（Postgres 主 / SQLite 本地与测试）：
  - Postgres：`{LLM_RUNTIME_SCHEMA}.llm_runtime`（schema 默认 `public`）
  - SQLite：`LLM_RUNTIME_SQLITE_PATH`（默认 `data/llm_runtime.db`）
- 写入用**乐观锁 CAS**（`UPDATE ... WHERE state_key=? AND version=? RETURNING version`）防并发覆盖；
- 读取带短 TTL 缓存（`LLM_RUNTIME_REFRESH_S`，默认 1.0s）：其他进程（Web/worker/CLI）更新后
  最多 1 秒内可见（多进程刷新）；Postgres 写入后额外 `pg_notify('llm_runtime_changed', version)`；
- **空运行时状态 = 回退 `.env` 固定值**（`LLMSettings`）：在管理面写入状态前行为零变化；
- 客户端取模型统一走 `resolve_chat_model / resolve_vision_model / resolve_embedding_model`：
  只有进程配置了默认 runtime（`configure_runtime` / `set_default_runtime`）才动态解析，
  未配置（离线单测/纯函数调用）直接使用传入的 `.env`/显式 settings，互不影响。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from src.bill.dual_store import DualStore
from src.config.settings import LLMSettings

logger = logging.getLogger("tms.llm.runtime")

__all__ = [
    "DEFAULT_HISTORY_LIMIT",
    "RuntimeManager",
    "RuntimeStore",
    "build_runtime_store",
    "clear_default_runtime",
    "configure_runtime",
    "configure_runtime_safe",
    "default_state",
    "ensure_default_runtime",
    "get_default_runtime",
    "normalize_state",
    "resolve_chat_model",
    "resolve_embedding_model",
    "resolve_vision_model",
    "set_default_runtime",
]

DEFAULT_HISTORY_LIMIT = 20
STATE_KEY = "state"
_SAFE_SCHEMA = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_DDL = [
    """CREATE TABLE IF NOT EXISTS {s}llm_runtime (
        state_key   TEXT PRIMARY KEY,
        version     BIGINT NOT NULL,
        state_json  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )""",
]


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v >= 0 else default
    except ValueError:
        return default


def default_state() -> dict[str, Any]:
    """空运行时状态（模型字段留空 => 客户端回退 `.env` 固定值）。"""
    return {
        "version": 0,
        "chat": {
            "model": "", "vision_model": "", "source": "", "updated_at": "",
            "updated_by": "", "probe": {}, "probe_checked_at": "",
        },
        "embedding": {
            "model": "", "dims": 0, "collection": "", "status": "active",
            "updated_at": "", "updated_by": "", "probe": {}, "probe_checked_at": "",
        },
        "migration": {
            "job_id": "", "status": "idle", "from_model": "", "to_model": "",
            "old_collection": "", "new_collection": "", "phase": "",
            "processed": 0, "total": 0, "percent": 0.0,
            "upserted": 0, "deleted": 0, "rate": 0.0, "eta_s": None,
            "checkpoint": {}, "cancel_requested": False, "error": "",
            "started_at": "", "updated_at": "", "finished_at": "",
            "dims": 0, "backups": [],
        },
        "history": [],
    }


def _merge_defaults(default: Any, cur: Any) -> Any:
    """把缺的键补成默认值（前向兼容：未来新增字段不破坏老状态）；保留 cur 的额外键。"""
    if isinstance(default, dict):
        if not isinstance(cur, dict):
            return copy.deepcopy(default)
        out: dict[str, Any] = {}
        for k, v in default.items():
            out[k] = _merge_defaults(v, cur.get(k))
        for k, v in cur.items():
            if k not in out:
                out[k] = v
        return out
    if isinstance(default, list):
        return list(cur) if isinstance(cur, list) else copy.deepcopy(default)
    if cur is None:
        return copy.deepcopy(default)
    return cur


def normalize_state(raw: Any) -> dict[str, Any]:
    """归一化状态：补齐新增字段、version 强制 int。"""
    source = raw if isinstance(raw, dict) else {}
    st = _merge_defaults(default_state(), source)
    try:
        st["version"] = int(st.get("version") or 0)
    except (TypeError, ValueError):
        st["version"] = 0
    return st


def _safe_schema(raw: str | None) -> str:
    s = str(raw or "").strip() or "public"
    if not _SAFE_SCHEMA.match(s):
        raise ValueError(f"非法 schema 名：{raw!r}")
    return s


@dataclass
class RuntimeStore(DualStore):
    """运行时状态持久化（单行 key='state'，version 列做 CAS）。"""

    sqlite_path: str = ""
    schema: str = "public"
    DDL = _DDL

    def __post_init__(self) -> None:
        if self.provider == "postgres":
            self.schema = _safe_schema(self.schema)
        elif self.sqlite_path:
            try:
                Path(self.sqlite_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    def _ensure_once(self) -> None:
        if not getattr(self, "_runtime_ensured", False):
            self.ensure_schema()
            self._runtime_ensured = True

    def load_state(self) -> dict[str, Any]:
        """读取状态（不存在则初始化空状态并返回）。"""
        self._ensure_once()
        rows = self._exec(
            f"SELECT version, state_json FROM {self._s}llm_runtime WHERE state_key=?",
            (STATE_KEY,))
        if not rows:
            init = default_state()
            try:
                self._exec(
                    f"INSERT INTO {self._s}llm_runtime "
                    "(state_key, version, state_json, updated_at) VALUES (?,?,?,?)",
                    (STATE_KEY, 0, json.dumps(init, ensure_ascii=False), _now_iso()))
                return init
            except Exception:
                # 并发首次初始化：另一方已插入 -> 重新读
                rows = self._exec(
                    f"SELECT version, state_json FROM {self._s}llm_runtime WHERE state_key=?",
                    (STATE_KEY,))
                if not rows:
                    raise
        raw = rows[0].get("state_json") or "{}"
        try:
            st = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (TypeError, ValueError):
            st = default_state()
        st = normalize_state(st)
        try:
            st["version"] = int(rows[0].get("version") or 0)
        except (TypeError, ValueError):
            pass
        return st

    def cas_update(self, expected_version: int, new_state: dict[str, Any]) -> bool:
        """CAS 写入：只有 version 仍等于 expected_version 才更新；返回是否成功。"""
        self._ensure_once()
        payload = normalize_state(new_state)
        new_version = int(expected_version) + 1
        payload["version"] = new_version
        rows = self._exec(
            f"UPDATE {self._s}llm_runtime SET version=?, state_json=?, updated_at=? "
            "WHERE state_key=? AND version=? RETURNING version",
            (new_version, json.dumps(payload, ensure_ascii=False), _now_iso(),
             STATE_KEY, int(expected_version)))
        return bool(rows)


class RuntimeManager:
    """运行时状态管理器：带 TTL 缓存的读 + CAS 重试的写 + 模型解析辅助。"""

    def __init__(self, store: RuntimeStore, llm: LLMSettings, *,
                 embedding_dims: int = 0, default_collection: str = "",
                 refresh_s: float | None = None):
        self.store = store
        self.llm = llm
        self.embedding_dims = int(embedding_dims or 0)
        self.default_collection = str(default_collection or "")
        self.refresh_s = float(refresh_s if refresh_s is not None
                               else _env_float("LLM_RUNTIME_REFRESH_S", 1.0))
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None
        self._cache_at = 0.0

    # ---------- 读 ----------

    def state(self, *, force: bool = False) -> dict[str, Any]:
        """当前状态（副本）。读库失败时 fail-soft：有缓存用缓存，否则空状态。"""
        with self._lock:
            now = time.monotonic()
            if force or self._cache is None or (now - self._cache_at) >= self.refresh_s:
                try:
                    st = self.store.load_state()
                    self._cache = st
                    self._cache_at = now
                except Exception:
                    logger.warning("llm runtime state read failed; using cached/default state",
                                   exc_info=True)
                    if self._cache is None:
                        return default_state()
            return copy.deepcopy(self._cache)

    def _notify(self, version: int) -> None:
        """Postgres 模式下广播变更（best-effort；其他进程也可靠 TTL 刷新兜底）。"""
        if getattr(self.store, "provider", "") != "postgres":
            return
        try:
            self.store._exec("SELECT pg_notify('llm_runtime_changed', ?)", (str(version),))
        except Exception:
            logger.debug("pg_notify llm_runtime_changed failed", exc_info=True)

    # ---------- 写（CAS + 重试） ----------

    def update(self, mutator: Callable[[dict[str, Any]], dict[str, Any] | None], *,
               max_retries: int = 8) -> dict[str, Any]:
        """乐观锁更新：mutator 收到当前状态副本，返回新状态（返回 None = 不改）。

        CAS 冲突/短时锁冲突自动重试；mutator 自身抛异常直接向上抛（不重试）。
        """
        last_exc: Exception | None = None
        for attempt in range(max(1, int(max_retries))):
            cur = self.store.load_state()
            new = mutator(copy.deepcopy(cur))
            if new is None:
                return cur
            new = normalize_state(new)
            expected = int(cur.get("version") or 0)
            new["version"] = expected + 1
            try:
                ok = self.store.cas_update(expected, new)
            except Exception as exc:
                last_exc = exc
                low = str(exc).lower()
                if not isinstance(exc, sqlite3.OperationalError) and "locked" not in low:
                    raise
                time.sleep(min(0.03 * (attempt + 1), 0.2))
                continue
            if ok:
                with self._lock:
                    self._cache = copy.deepcopy(new)
                    self._cache_at = time.monotonic()
                self._notify(int(new["version"]))
                return copy.deepcopy(new)
            time.sleep(min(0.02 * (attempt + 1), 0.15))
        raise RuntimeError("llm runtime state CAS update failed after retries") from last_exc

    def set_chat_model(self, model: str, *, vision_model: str | None = None,
                       source: str = "admin", updated_by: str = "",
                       probe: dict[str, Any] | None = None,
                       previous: str | None = None) -> dict[str, Any]:
        """更新聊天模型（写 state + 审计历史）。previous 可指定审计里的 from（如生效 pinned 值）。"""
        target = str(model or "").strip()
        if not target:
            raise ValueError("model is empty")

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            chat = st.setdefault("chat", {})
            old = str(chat.get("model") or "") if previous is None else str(previous or "")
            now = _now_iso()
            chat["model"] = target
            if vision_model is not None:
                chat["vision_model"] = str(vision_model or "").strip()
            chat["source"] = str(source or "admin")
            chat["updated_at"] = now
            chat["updated_by"] = str(updated_by or "")
            if probe is not None:
                chat["probe"] = dict(probe)
                chat["probe_checked_at"] = now
            hist = list(st.get("history") or [])
            hist.append({
                "kind": "chat", "at": now, "from": old, "to": target,
                "source": chat["source"], "updated_by": chat["updated_by"],
                "probe_ok": (bool(probe.get("ok")) if isinstance(probe, dict) and "ok" in probe else None),
                "result": "ok",
            })
            st["history"] = hist[-DEFAULT_HISTORY_LIMIT:]
            return st

        return self.update(_mut)

    def set_embedding_model(self, model: str, collection: str | None = None, *,
                            dims: int | None = None, status: str = "active",
                            source: str = "admin", updated_by: str = "",
                            probe: dict[str, Any] | None = None) -> dict[str, Any]:
        """更新生效 embedding 模型 / collection（供管理面与未来迁移 cutover 用）。"""
        target = str(model or "").strip()
        if not target:
            raise ValueError("model is empty")

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            emb = st.setdefault("embedding", {})
            old = str(emb.get("model") or "")
            now = _now_iso()
            emb["model"] = target
            if collection is not None:
                emb["collection"] = str(collection or "").strip()
            if dims is not None:
                emb["dims"] = int(dims or 0)
            elif not int(emb.get("dims") or 0) and self.embedding_dims:
                emb["dims"] = self.embedding_dims
            emb["status"] = str(status or "active")
            emb["updated_at"] = now
            emb["updated_by"] = str(updated_by or "")
            if probe is not None:
                emb["probe"] = dict(probe)
                emb["probe_checked_at"] = now
            hist = list(st.get("history") or [])
            hist.append({
                "kind": "embedding", "at": now, "from": old, "to": target,
                "collection": str(emb.get("collection") or ""),
                "source": str(source or "admin"), "updated_by": str(updated_by or ""),
                "probe_ok": (bool(probe.get("ok")) if isinstance(probe, dict) and "ok" in probe else None),
                "result": "ok",
            })
            st["history"] = hist[-DEFAULT_HISTORY_LIMIT:]
            return st

        return self.update(_mut)

    # ---------- 生效值解析（客户端统一收口） ----------

    def active_chat_model(self, pinned: str | None = None) -> str:
        st = self.state()
        m = str((st.get("chat") or {}).get("model") or "").strip()
        if m:
            return m
        fallback = self.llm.model if pinned is None else pinned
        return str(fallback or "").strip()

    def active_embedding_model(self, pinned: str | None = None) -> str:
        st = self.state()
        m = str((st.get("embedding") or {}).get("model") or "").strip()
        if m:
            return m
        fallback = self.llm.embedding_model if pinned is None else pinned
        return str(fallback or "").strip()

    def active_vision_model(self, llm: LLMSettings | None = None) -> str:
        """视觉生效模型：显式 `vision_model` 覆盖优先，其次 runtime，最后主模型。"""
        base = llm or self.llm
        explicit = str(getattr(base, "vision_model", "") or "").strip()
        if explicit:
            return explicit
        st = self.state()
        v = str((st.get("chat") or {}).get("vision_model") or "").strip()
        if v:
            return v
        return self.active_chat_model(pinned=str(getattr(base, "model", "") or ""))

    def active_collection(self, default: str = "") -> str:
        st = self.state()
        c = str((st.get("embedding") or {}).get("collection") or "").strip()
        return c or str(default or "").strip() or self.default_collection

    def effective_llm(self, llm: LLMSettings | None = None) -> LLMSettings:
        """返回带 runtime 生效模型/视觉模型副本的 LLMSettings（用于 mem0 等整体配置构造）。"""
        base = llm or self.llm
        st = self.state()
        updates: dict[str, str] = {}
        chat_model = str((st.get("chat") or {}).get("model") or "").strip()
        if chat_model and chat_model != str(getattr(base, "model", "") or ""):
            updates["model"] = chat_model
        emb_model = str((st.get("embedding") or {}).get("model") or "").strip()
        if emb_model and emb_model != str(getattr(base, "embedding_model", "") or ""):
            updates["embedding_model"] = emb_model
        vis = str((st.get("chat") or {}).get("vision_model") or "").strip()
        if vis and not str(getattr(base, "vision_model", "") or "").strip():
            updates["vision_model"] = vis
        if not updates:
            return base
        if hasattr(base, "model_copy"):
            return base.model_copy(update=updates)
        out = copy.copy(base)
        for k, v in updates.items():
            setattr(out, k, v)
        return out


# ---------------------------------------------------------------------------
# 进程级默认 runtime（客户端收口）
# ---------------------------------------------------------------------------

_DEFAULT_RUNTIME: RuntimeManager | None = None
_DEFAULT_LOCK = threading.RLock()


def set_default_runtime(manager: RuntimeManager | None) -> None:
    global _DEFAULT_RUNTIME
    with _DEFAULT_LOCK:
        _DEFAULT_RUNTIME = manager


def get_default_runtime() -> RuntimeManager | None:
    with _DEFAULT_LOCK:
        return _DEFAULT_RUNTIME


def clear_default_runtime() -> None:
    set_default_runtime(None)


def build_runtime_store(settings=None) -> RuntimeStore:
    """按 settings.persistence.provider 构造运行时状态存储（PG 主 / SQLite 兜底）。"""
    if settings is None:
        from src.config.settings import load_settings

        settings = load_settings()
    persistence = getattr(settings, "persistence", None)
    provider = str(getattr(persistence, "provider", "sqlite") or "sqlite").lower()
    if provider == "postgres":
        dsn = str(getattr(getattr(settings, "postgres", None), "dsn", "") or ""
                  or os.getenv("POSTGRES_DSN", "") or "").strip()
        if not dsn:
            raise ValueError("persistence.provider=postgres requires POSTGRES_DSN")
        schema = _safe_schema(os.getenv("LLM_RUNTIME_SCHEMA", "public"))
        return RuntimeStore(provider="postgres", dsn=dsn, schema=schema)
    root = Path(__file__).resolve().parents[2]
    raw_path = (os.getenv("LLM_RUNTIME_SQLITE_PATH") or "").strip()
    path = Path(raw_path).expanduser() if raw_path else (root / "data" / "llm_runtime.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    return RuntimeStore(provider="sqlite", sqlite_path=str(path), schema="public")


def configure_runtime(settings=None) -> RuntimeManager:
    """构建并安装本进程默认 runtime（校验 DB 可达 + 初始化表）；失败抛异常。"""
    if settings is None:
        from src.config.settings import load_settings

        settings = load_settings()
    store = build_runtime_store(settings)
    memory = getattr(settings, "memory", None)
    vs = getattr(memory, "vector_store", None)
    manager = RuntimeManager(
        store, settings.llm,
        embedding_dims=int(getattr(vs, "embedding_model_dims", 0) or 0),
        default_collection=str(getattr(vs, "collection_name", "") or ""),
    )
    store.ensure_schema()
    store.load_state()                     # 触发初始行写入 & 连通性校验（失败抛出，不使用 fail-soft state()）
    manager.state(force=True)              # 填充缓存
    set_default_runtime(manager)
    return manager


def configure_runtime_safe(settings=None) -> RuntimeManager | None:
    """进程入口用的 fail-soft 版本：runtime 不可用时告警并继续使用 `.env` 固定模型。"""
    try:
        return configure_runtime(settings)
    except Exception as exc:
        logger.warning("llm runtime configure failed (%s); using pinned model from .env",
                       type(exc).__name__)
        return None


def ensure_default_runtime(settings=None) -> RuntimeManager | None:
    """已有默认 runtime 直接返回；否则尝试 fail-soft 配置（直连 CLI 等入口用）。"""
    rt = get_default_runtime()
    if rt is not None:
        return rt
    return configure_runtime_safe(settings)


def resolve_chat_model(llm: LLMSettings | None = None) -> str:
    """当前生效聊天模型（配置了 runtime 时动态解析；否则/异常时回退传入的固定模型）。"""
    pinned = str(getattr(llm, "model", "") or "") if llm is not None else ""
    rt = get_default_runtime()
    if rt is None:
        return pinned
    try:
        return rt.active_chat_model(pinned=pinned)
    except Exception:
        logger.warning("runtime chat model lookup failed; fallback to pinned model", exc_info=True)
        return pinned


def resolve_vision_model(llm: LLMSettings | None = None) -> str:
    """当前生效视觉模型（显式 vision_model 覆盖 > runtime > 主模型）。"""
    if llm is not None:
        explicit = str(getattr(llm, "vision_model", "") or "").strip()
        if explicit:
            return explicit
    pinned_main = str(getattr(llm, "model", "") or "") if llm is not None else ""
    rt = get_default_runtime()
    if rt is None:
        return pinned_main
    try:
        return rt.active_vision_model(llm)
    except Exception:
        logger.warning("runtime vision model lookup failed; fallback to pinned model", exc_info=True)
        return pinned_main


def resolve_embedding_model(llm: LLMSettings | None = None) -> str:
    """当前生效 embedding 模型（配置了 runtime 时动态解析；否则回退固定模型）。"""
    pinned = str(getattr(llm, "embedding_model", "") or "") if llm is not None else ""
    rt = get_default_runtime()
    if rt is None:
        return pinned
    try:
        return rt.active_embedding_model(pinned=pinned)
    except Exception:
        logger.warning("runtime embedding model lookup failed; fallback to pinned model",
                       exc_info=True)
        return pinned
