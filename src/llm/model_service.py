"""模型管理统一 service（CLI 与 REST admin 共用；2026-12-17 管理面）。

职责：
- status：当前生效聊天/embedding 模型、pinned `.env` 值、视觉模型、migration 快照、审计历史；
- candidates：查 `/models`（聊天/embedding 各自端点）→ 策略排序 → 顶部候选做能力探针（缓存 TTL）
  → 给出推荐与是否比当前更新；
- upgrade_chat：默认取策略推荐最新（按排名逐个探针直到通过）；`--to` 可指定 `/models` 中任意
  模型（禁止 `auto` / 黑名单）；**探针必须通过**（主模型测视觉+JSON；若显式配置了 `VISION_MODEL`
  则主模型只测 JSON，视觉交给独立视觉模型）；成功后写 runtime（CAS）+ 审计；
- rollback_chat：按 runtime 审计历史找上一个生效模型，重新探针后切回；
- embedding 升级：后台蓝绿迁移（`upgrade_embedding` 入队 `llm.embedding_migrate` worker 任务；
  仅支持 QDRANT_MODE=server）；支持协作式取消与启动旧模型下线自动 rescue。

时间戳/失败审计：失败操作也会追加一条 `result="failed"` 的审计记录（不影响当前生效模型）。
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any, Callable

from src.config.settings import LLMSettings
from src.llm import model_select as MS
from src.llm import probes as PR
from src.llm.embedding_migrate import (
    ACTIVE_STATUSES,
    EMBEDDING_MIGRATE_KIND,
    EMBEDDING_PARTITION_KEY,
    EmbeddingMigrationError,
    ensure_qdrant_server_mode,
    env_migration_timeout_s,
    migration_prepare_payload,
    target_collection_name,
)
from src.llm.runtime import RuntimeManager, get_default_runtime

logger = logging.getLogger("tms.llm.model_service")

__all__ = [
    "ModelService",
    "ModelServiceError",
    "build_service",
    "clear_probe_cache",
    "parse_deny",
]

HISTORY_LIMIT = 20

# 进程内探针缓存：key = (kind, model, endpoint, dims) -> (monotonic_ts, ProbeResult)
_PROBE_CACHE: dict[tuple, tuple[float, PR.ProbeResult]] = {}
_PROBE_CACHE_LOCK = threading.RLock()


class ModelServiceError(Exception):
    """管理操作的可控错误（CLI 打印 message / REST 按 http_status 返回）。"""

    def __init__(self, code: str, message: str, http_status: int = 400,
                 details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = int(http_status)
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message,
                "http_status": self.http_status, "details": self.details}


def parse_deny(raw: str | None = None) -> list[str]:
    """解析黑名单：参数优先，否则读 LLM_MODEL_DENY（逗号分隔）。"""
    text = raw if raw is not None else (os.getenv("LLM_MODEL_DENY") or "")
    out: list[str] = []
    for part in str(text or "").split(","):
        m = part.strip()
        if m and m.lower() not in {x.lower() for x in out}:
            out.append(m)
    return out


def clear_probe_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def _probe_cache_ttl() -> float:
    try:
        v = float(os.getenv("LLM_PROBE_CACHE_TTL_S", "") or 3600)
        return max(0.0, v)
    except ValueError:
        return 3600.0


def _probe_cached(key: tuple, fn: Callable[[], PR.ProbeResult], *, refresh: bool = False
                  ) -> PR.ProbeResult:
    ttl = _probe_cache_ttl()
    now = time.monotonic()
    if not refresh and ttl > 0:
        with _PROBE_CACHE_LOCK:
            hit = _PROBE_CACHE.get(key)
            if hit is not None and (now - hit[0]) <= ttl:
                return hit[1]
    res = fn()
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[key] = (time.monotonic(), res)
    return res


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _env_bool(name: str, default: bool) -> bool:
    raw = str(os.getenv(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _startup_max_candidates() -> int:
    try:
        return max(1, int(os.getenv("LLM_STARTUP_MAX_CANDIDATES", "") or 3))
    except ValueError:
        return 3


class ModelService:
    """模型管理（依赖注入 runtime manager 与可替换的发现/探针函数，便于离线测试）。"""

    def __init__(self, runtime: RuntimeManager, llm: LLMSettings | None = None, *,
                 settings: Any = None,
                 deny: list[str] | str | None = None,
                 list_models_fn: Callable[[str], list[str]] | None = None,
                 probe_chat_fn: Callable[[LLMSettings, str], PR.ProbeResult] | None = None,
                 probe_embedding_fn: Callable[[LLMSettings, str, int], PR.ProbeResult] | None = None,
                 job_submitter: Callable[[Any], dict] | None = None,
                 sleep_fn: Callable[[float], None] = time.sleep):
        self.runtime = runtime
        self.llm = llm or runtime.llm
        self.settings = settings
        self.job_submitter = job_submitter
        self._sleep = sleep_fn
        if isinstance(deny, str):
            self.deny = parse_deny(deny)
        elif deny is not None:
            self.deny = [str(x).strip() for x in deny if str(x).strip()]
        else:
            self.deny = parse_deny()
        self._deny_lower = {d.lower() for d in self.deny}
        self._list_models_fn = list_models_fn or self._default_list_models
        self._probe_chat_fn = probe_chat_fn or self._default_probe_chat
        self._probe_embedding_fn = probe_embedding_fn or self._default_probe_embedding

    # ---------- 默认网络适配（可被注入替换） ----------

    def _default_list_models(self, kind: str) -> list[str]:
        return PR.list_models(self.llm, embedding=(kind == "embedding"))

    def _default_probe_chat(self, llm: LLMSettings, model: str) -> PR.ProbeResult:
        # 显式配置了独立视觉模型时：主模型不要求视觉，只测 JSON mode
        if str(getattr(llm, "vision_model", "") or "").strip():
            return PR.probe_chat_json(llm, model)
        return PR.probe_chat_model(llm, model)

    def _default_probe_embedding(self, llm: LLMSettings, model: str, dims: int) -> PR.ProbeResult:
        return PR.probe_embedding_model(llm, model, dims=int(dims or 0))

    def _redact(self, text: str) -> str:
        """脱敏：任何消息里若出现已配置的密钥，替换为 ***（防异常信息/探针原因泄密）。"""
        out = str(text or "")
        for secret in (getattr(self.llm, "api_key", ""),
                       getattr(self.llm, "embedding_api_key", ""),
                       getattr(self.llm, "vision_api_key", "")):
            s = str(secret or "")
            if len(s) >= 4:
                out = out.replace(s, "***")
        return out

    # ---------- 探针（带缓存） ----------

    def _endpoint_key(self, kind: str) -> str:
        if kind == "embedding":
            return str(self.llm.embedding_base_url or self.llm.base_url or "")
        return str(self.llm.base_url or "")

    def _probe_chat(self, model: str, *, refresh: bool = False) -> PR.ProbeResult:
        key = ("chat", model, self._endpoint_key("chat"))
        res = _probe_cached(key, lambda: self._probe_chat_fn(self.llm, model), refresh=refresh)
        reason = self._redact(res.reason)
        if reason != res.reason:
            return PR.ProbeResult(res.ok, res.model, res.kind, res.error_kind, reason,
                                  dict(res.checks))
        return res

    def _probe_embedding(self, model: str, *, dims: int, refresh: bool = False) -> PR.ProbeResult:
        key = ("embedding", model, self._endpoint_key("embedding"), int(dims or 0))
        res = _probe_cached(
            key, lambda: self._probe_embedding_fn(self.llm, model, int(dims or 0)),
            refresh=refresh)
        reason = self._redact(res.reason)
        if reason != res.reason:
            return PR.ProbeResult(res.ok, res.model, res.kind, res.error_kind, reason,
                                  dict(res.checks))
        return res

    # ---------- 审计 ----------

    def _append_history(self, entry: dict[str, Any]) -> None:
        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            hist = list(st.get("history") or [])
            hist.append(entry)
            st["history"] = hist[-HISTORY_LIMIT:]
            return st

        try:
            self.runtime.update(_mut)
        except Exception:
            logger.warning("append model audit history failed", exc_info=True)

    def _audit_failure(self, kind: str, old: str, target: str, *, source: str, actor: str,
                       error: str, probe: PR.ProbeResult | None = None,
                       extra: dict[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {
            "kind": kind, "at": _now_iso(), "from": old, "to": target,
            "source": source, "updated_by": actor,
            "result": "failed", "error": str(error or "")[:200],
        }
        if probe is not None:
            entry["probe_ok"] = bool(probe.ok)
            entry["probe"] = probe.as_dict()
        if extra:
            entry.update(extra)
        self._append_history(entry)

    # ---------- 查询 ----------

    def status(self) -> dict[str, Any]:
        """当前模型状态、候选状态（不发起 /models）、迁移快照、审计历史与黑名单。"""
        st = self.runtime.state()
        chat = st.get("chat") or {}
        emb = st.get("embedding") or {}
        active_chat = self.runtime.active_chat_model()
        active_emb = self.runtime.active_embedding_model()
        collection = self.runtime.active_collection(self.runtime.default_collection)
        dims = int(emb.get("dims") or self.runtime.embedding_dims or 0)
        return {
            "version": int(st.get("version") or 0),
            "chat": {
                "active_model": active_chat,
                "pinned_model": str(self.llm.model or ""),
                "vision_model": self.runtime.active_vision_model(self.llm),
                "explicit_vision_model": str(self.llm.vision_model or ""),
                "runtime_vision_model": str(chat.get("vision_model") or ""),
                "source": str(chat.get("source") or ""),
                "updated_at": str(chat.get("updated_at") or ""),
                "updated_by": str(chat.get("updated_by") or ""),
                "probe": dict(chat.get("probe") or {}),
                "probe_checked_at": str(chat.get("probe_checked_at") or ""),
            },
            "embedding": {
                "active_model": active_emb,
                "pinned_model": str(self.llm.embedding_model or ""),
                "dims": dims,
                "collection": collection,
                "default_collection": self.runtime.default_collection,
                "status": str(emb.get("status") or "active"),
                "source": str(emb.get("source") or ""),
                "updated_at": str(emb.get("updated_at") or ""),
                "updated_by": str(emb.get("updated_by") or ""),
                "probe": dict(emb.get("probe") or {}),
                "probe_checked_at": str(emb.get("probe_checked_at") or ""),
            },
            "migration": dict(st.get("migration") or {}),
            "history": list(st.get("history") or []),
            "deny": list(self.deny),
        }

    def _discover(self, kind: str) -> list[str]:
        try:
            raw = self._list_models_fn(kind)
        except Exception as exc:
            msg = self._redact(str(exc).replace("\n", " ")[:200])
            code = PR.classify_error(exc, "list_models")[0]
            raise ModelServiceError(
                "discovery_failed",
                f"查询平台模型列表失败（{type(exc).__name__}{(' / ' + code) if code != 'failed' else ''}）：{msg}",
                502) from exc
        return [str(x).strip() for x in (raw or []) if str(x or "").strip()]

    def candidates(self, kind: str = "chat", *, refresh: bool = False) -> dict[str, Any]:
        """策略候选 + 顶部可用候选探针（TTL 缓存；refresh=True 强制重探）。"""
        k = str(kind or "chat").strip().lower()
        if k not in ("chat", "embedding"):
            raise ModelServiceError("invalid_kind", "kind 只能是 chat 或 embedding", 400)
        ids = self._discover(k)
        if k == "chat":
            ranked = MS.rank_chat_models(ids, deny=self.deny)
            active = self.runtime.active_chat_model()
            pinned = str(self.llm.model or "")
            dims = 0
        else:
            ranked = MS.rank_embedding_models(ids, deny=self.deny)
            active = self.runtime.active_embedding_model()
            pinned = str(self.llm.embedding_model or "")
            dims = int(self.runtime.embedding_dims or 0)
        items: list[dict[str, Any]] = []
        recommended: str | None = None
        for idx, mid in enumerate(ranked):
            entry: dict[str, Any] = {
                "rank": idx + 1, "model": mid,
                "active": bool(active and mid.lower() == active.lower()),
                "probe": None, "selectable": None,
            }
            if recommended is None:
                probe = self._probe_embedding(mid, dims=dims, refresh=refresh) if k == "embedding" \
                    else self._probe_chat(mid, refresh=refresh)
                entry["probe"] = probe.as_dict()
                entry["selectable"] = bool(probe.ok)
                if probe.ok:
                    recommended = mid
            items.append(entry)
        return {
            "kind": k,
            "active": active,
            "pinned": pinned,
            "recommended": recommended,
            "newer_available": bool(recommended and recommended.lower() != active.lower()),
            "items": items,
            "discovered_count": len(ids),
            "deny": list(self.deny),
            "probed_at": _now_iso(),
        }

    # ---------- 聊天模型升级 / 回滚 ----------

    def _resolve_explicit(self, target: str, ids: list[str]) -> str:
        t = str(target or "").strip()
        if not t:
            raise ModelServiceError("invalid_target", "目标模型不能为空", 400)
        low = t.lower()
        if low == "auto":
            raise ModelServiceError(
                "invalid_target", "不能选择平台 auto 模型（不支持图像识别，不适配本项目）", 400)
        if low in self._deny_lower:
            raise ModelServiceError("invalid_target", f"模型 {t} 在禁用名单（LLM_MODEL_DENY）里", 400)
        for mid in ids:
            if mid == t:
                return mid
        ci = [mid for mid in ids if mid.lower() == low]
        if len(ci) == 1:
            return ci[0]
        raise ModelServiceError(
            "model_not_found",
            f"模型 {t} 不在平台 /models 可用列表里（可用 `candidates` 查看候选）",
            404, {"discovered_count": len(ids)})

    def _switch_chat(self, target: str, *, actor: str, source: str,
                     previous: str, probe: PR.ProbeResult | None = None) -> dict[str, Any]:
        if probe is None:
            probe = self._probe_chat(target, refresh=True)
        if not probe.ok:
            self._audit_failure("chat", previous, target, source=source, actor=actor,
                                error=f"{probe.error_kind}: {probe.reason}", probe=probe)
            raise ModelServiceError(
                "probe_failed",
                f"模型 {target} 探针未通过（{probe.error_kind}）：{probe.reason}",
                422, {"probe": probe.as_dict()})
        if previous and target.lower() == previous.lower():
            return {
                "changed": False, "from": previous, "model": target,
                "probe": probe.as_dict(), "version": int(self.runtime.state().get("version") or 0),
                "source": source, "updated_by": actor,
            }
        state = self.runtime.set_chat_model(
            target, vision_model="", source=source, updated_by=actor,
            probe=probe.as_dict(), previous=previous)
        logger.info("chat model switched: %s -> %s by %s (%s)",
                    previous, target, actor, source)
        return {
            "changed": True, "from": previous, "model": target,
            "probe": probe.as_dict(), "version": int(state.get("version") or 0),
            "source": source, "updated_by": actor,
        }

    def upgrade_chat(self, target: str | None = None, *, actor: str = "",
                     source: str = "cli") -> dict[str, Any]:
        """升级聊天模型：默认选策略推荐（按排名逐个新鲜探针直到通过）；--to 需在 /models 且过探针。"""
        active = self.runtime.active_chat_model(pinned=str(self.llm.model or ""))
        try:
            ids = self._discover("chat")
        except ModelServiceError as exc:
            self._audit_failure("chat", active, str(target or ""), source=source, actor=actor,
                                error=f"{exc.code}: {exc.message}")
            raise
        if target is not None and str(target).strip():
            try:
                chosen = self._resolve_explicit(str(target), ids)
            except ModelServiceError as exc:
                self._audit_failure("chat", active, str(target), source=source, actor=actor,
                                    error=f"{exc.code}: {exc.message}")
                raise
            return self._switch_chat(chosen, actor=actor, source=source, previous=active)

        ranked = MS.rank_chat_models(ids, deny=self.deny)
        if not ranked:
            self._audit_failure("chat", active, "", source=source, actor=actor,
                                error="no_candidate")
            raise ModelServiceError(
                "no_candidate",
                "平台 /models 里没有符合策略的聊天模型（qwen*-max / deepseek-v*-flash）",
                404)
        attempts: list[dict[str, Any]] = []
        for mid in ranked:
            probe = self._probe_chat(mid, refresh=True)
            if probe.ok:
                res = self._switch_chat(mid, actor=actor, source=source, previous=active,
                                        probe=probe)
                if attempts:
                    res["skipped"] = attempts
                return res
            attempts.append({"model": mid, "error_kind": probe.error_kind,
                             "reason": probe.reason})
        self._audit_failure("chat", active, ranked[0], source=source, actor=actor,
                            error=f"all candidates failed probe: {len(attempts)}")
        raise ModelServiceError(
            "probe_failed",
            f"策略候选 {len(ranked)} 个全部探针失败：" + "；".join(
                f"{a['model']}({a['error_kind']})" for a in attempts[:5]),
            422, {"attempts": attempts})

    def rollback_chat(self, *, actor: str = "", source: str = "cli") -> dict[str, Any]:
        """按审计历史切回上一个聊天模型（需在 /models 且过探针）。"""
        active = self.runtime.active_chat_model(pinned=str(self.llm.model or ""))
        hist = list(self.runtime.state().get("history") or [])
        prev = ""
        for h in reversed(hist):
            if (str(h.get("kind") or "") == "chat" and str(h.get("result") or "ok") != "failed"
                    and str(h.get("to") or "").lower() == active.lower()):
                cand = str(h.get("from") or "").strip()
                if cand and cand.lower() != active.lower():
                    prev = cand
                    break
        if not prev:
            raise ModelServiceError(
                "no_rollback_target",
                f"没有可回滚的上一版聊天模型（当前生效：{active}）",
                409)
        try:
            ids = self._discover("chat")
        except ModelServiceError as exc:
            self._audit_failure("chat", active, prev, source=source, actor=actor,
                                error=f"{exc.code}: {exc.message}")
            raise
        try:
            resolved = self._resolve_explicit(prev, ids)
        except ModelServiceError as exc:
            self._audit_failure("chat", active, prev, source=source, actor=actor,
                                error=f"{exc.code}: {exc.message}")
            raise
        return self._switch_chat(resolved, actor=actor, source=source, previous=active)

    # ---------- 启动选型（Web lifespan 调用；fail-soft 不抛异常） ----------

    def startup_chat(self, *, source: str = "startup", actor: str = "startup",
                     cancel_event: threading.Event | None = None) -> dict[str, Any]:
        """启动时决定聊天模型：

        - `LLM_MODEL_DYNAMIC=false` -> 跳过（用 .env pinned）；
        - runtime 有当前聊天模型 -> 探针通过则沿用（不因重启擅自跳新版）；
          明确不可用（model_unavailable/capability）才尝试策略候选；transient/auth -> 保留不切；
        - 无 runtime 或当前失效 -> 按策略候选逐个新鲜探针（最多 LLM_STARTUP_MAX_CANDIDATES，默认 3），
          选通过的第一个写入 runtime；全失败时尝试 pinned `.env` 固定值；再失败保持现状；
        - 任何异常都 fail-soft 返回结果字典，绝不拖垮启动；
        - `cancel_event` 被置位（如外层启动超时）时立即放弃，且**不再写 runtime**（防超时后偷改）。
        """
        active = ""

        def _cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        try:
            active = self.runtime.active_chat_model(pinned=str(self.llm.model or ""))
            if _cancelled():
                return {"action": "cancelled", "changed": False, "model": active}
            if not _env_bool("LLM_MODEL_DYNAMIC", True):
                return {"action": "skipped", "reason": "LLM_MODEL_DYNAMIC=false",
                        "model": active, "changed": False}
            st = self.runtime.state(force=False)
            raw_cur = str((st.get("chat") or {}).get("model") or "").strip()
            if raw_cur:
                cur_probe = self._probe_chat(raw_cur, refresh=True)
                if _cancelled():
                    return {"action": "cancelled", "changed": False, "model": active}
                if cur_probe.ok:
                    return {"action": "kept", "model": raw_cur, "changed": False,
                            "probe": cur_probe.as_dict()}
                if cur_probe.error_kind not in ("model_unavailable", "capability"):
                    logger.warning("startup chat keep %s: probe %s (%s)",
                                   raw_cur, cur_probe.error_kind, cur_probe.reason)
                    return {"action": "kept", "model": raw_cur, "changed": False,
                            "probe": cur_probe.as_dict(), "reason": cur_probe.error_kind}

            if _cancelled():
                return {"action": "cancelled", "changed": False, "model": active}
            ids = self._discover("chat")
            ranked = MS.rank_chat_models(ids, deny=self.deny)
            attempts: list[dict[str, Any]] = []
            chosen = ""
            chosen_probe: PR.ProbeResult | None = None
            for mid in ranked[:_startup_max_candidates()]:
                if _cancelled():
                    return {"action": "cancelled", "changed": False, "model": active}
                if raw_cur and mid.lower() == raw_cur.lower():
                    continue
                probe = self._probe_chat(mid, refresh=True)
                if _cancelled():
                    return {"action": "cancelled", "changed": False, "model": active}
                if probe.ok:
                    chosen = mid
                    chosen_probe = probe
                    break
                attempts.append({"model": mid, "error_kind": probe.error_kind,
                                 "reason": probe.reason})
            if chosen and chosen_probe is not None:
                if _cancelled():
                    return {"action": "cancelled", "changed": False, "model": active}
                state = self.runtime.set_chat_model(
                    chosen, vision_model="", source=source, updated_by=actor,
                    probe=chosen_probe.as_dict(), previous=active)
                logger.info("startup chat selected: %s -> %s", active, chosen)
                return {"action": "selected", "changed": True, "from": active,
                        "model": chosen, "probe": chosen_probe.as_dict(),
                        "version": int(state.get("version") or 0), "attempts": attempts}

            # 策略候选全失败：若 runtime 当前模型已失效，尝试回退 .env pinned 固定值
            pinned = str(self.llm.model or "").strip()
            if raw_cur and pinned and pinned.lower() != raw_cur.lower():
                if _cancelled():
                    return {"action": "cancelled", "changed": False, "model": active}
                pin_probe = self._probe_chat(pinned, refresh=True)
                if _cancelled():
                    return {"action": "cancelled", "changed": False, "model": active}
                if pin_probe.ok:
                    state = self.runtime.set_chat_model(
                        pinned, vision_model="", source=source, updated_by=actor,
                        probe=pin_probe.as_dict(), previous=active)
                    logger.warning("startup chat fell back to pinned model: %s", pinned)
                    return {"action": "fallback_pinned", "changed": True, "from": active,
                            "model": pinned, "probe": pin_probe.as_dict(),
                            "version": int(state.get("version") or 0), "attempts": attempts}
            logger.warning("startup chat: no candidate passed probe; keep %s", active)
            return {"action": "kept" if raw_cur else "fallback_pinned",
                    "changed": False, "model": active, "attempts": attempts}
        except Exception as exc:
            logger.warning("startup chat selection failed (%s); keep %s", type(exc).__name__, active)
            return {"action": "error", "changed": False, "model": active,
                    "error": self._redact(f"{type(exc).__name__}: {exc}")[:200]}

    # ---------- Embedding（后台蓝绿迁移 + 协作取消 + 启动 rescue） ----------

    def _settings_obj(self):
        if self.settings is None:
            from src.config.settings import load_settings

            self.settings = load_settings()
        return self.settings

    def _embedding_ctx(self) -> tuple[Any, int, str]:
        s = self._settings_obj()
        vs = getattr(getattr(s, "memory", None), "vector_store", None)
        dims = int(getattr(vs, "embedding_model_dims", 0) or self.runtime.embedding_dims or 0)
        base = str(getattr(vs, "collection_name", "") or "user_preferences")
        return s, dims, base

    def _active_migration(self, *, force: bool = False) -> dict[str, Any]:
        return dict(self.runtime.state(force=force).get("migration") or {})

    def _enqueue_embedding_migration(self, *, old_model: str, target: str,
                                     probe: dict[str, Any] | None, dims: int,
                                     base_collection: str, actor: str, source: str,
                                     rescue: bool = False) -> dict[str, Any]:
        settings, _, _ = self._embedding_ctx()
        try:
            ensure_qdrant_server_mode(settings)
        except EmbeddingMigrationError as exc:
            raise ModelServiceError(exc.code, exc.message, exc.http_status) from exc
        st = self.runtime.state(force=True)
        mig = dict(st.get("migration") or {})
        if str(mig.get("status") or "idle") in ACTIVE_STATUSES:
            raise ModelServiceError(
                "migration_in_progress",
                f"已有 embedding 迁移进行中（status={mig.get('status')}, "
                f"phase={mig.get('phase') or '-'}, job_id={mig.get('job_id') or '-'}）",
                409, {"migration": mig})
        if not old_model:
            old_model = self.runtime.active_embedding_model(pinned=str(self.llm.embedding_model or ""))
        old_collection = self.runtime.active_collection(base_collection)
        new_collection = target_collection_name(base_collection, target, dims)
        if (target.lower() == old_model.lower()) or new_collection == old_collection:
            raise ModelServiceError(
                "already_active",
                f"embedding 模型已是 {target}（collection={old_collection}），无需迁移", 400)
        from src.jobs.spec import JobSpec

        payload = migration_prepare_payload(
            from_model=old_model, to_model=target, dims=dims,
            old_collection=old_collection, new_collection=new_collection,
            actor=actor, source=source, rescue=rescue, probe=probe)
        timeout_s = env_migration_timeout_s()
        spec = JobSpec(
            kind=EMBEDDING_MIGRATE_KIND, payload=payload,
            idempotency_key=f"embedding-migrate:{old_model}:{target}",
            partition_key=EMBEDDING_PARTITION_KEY,
            user_id="", username=(actor or ("rescue" if rescue else "")),
            thread_id="", priority=0, timeout_s=timeout_s, max_attempts=3)
        now = _now_iso()
        queued_fields = {
            "job_id": spec.job_id, "status": "queued", "phase": "",
            "from_model": old_model, "to_model": target,
            "old_collection": old_collection, "new_collection": new_collection,
            "dims": int(dims), "processed": 0, "total": 0, "percent": 0.0,
            "upserted": 0, "deleted": 0, "rate": 0.0, "eta_s": None,
            "checkpoint": {}, "cancel_requested": False, "error": "",
            "started_at": "", "updated_at": now, "finished_at": "",
        }

        def _queue_state(s: dict[str, Any]) -> dict[str, Any]:
            m = s.setdefault("migration", {})
            m.update(queued_fields)
            hist = list(s.get("history") or [])
            hist.append({
                "kind": "embedding", "at": now, "from": old_model, "to": target,
                "collection": new_collection, "source": source, "updated_by": actor,
                "probe_ok": bool((probe or {}).get("ok", True)), "result": "queued",
                "job_id": spec.job_id, "rescue": bool(rescue),
            })
            s["history"] = hist[-HISTORY_LIMIT:]
            return s

        self.runtime.update(_queue_state)
        try:
            if self.job_submitter is not None:
                sub = self.job_submitter(spec) or {}
            else:
                from src.jobs.enqueue import submit_job_sync

                sub = submit_job_sync(settings, spec) or {}
        except Exception as exc:
            err = f"job_submit_failed: {type(exc).__name__}"
            now2 = _now_iso()

            def _fail(s: dict[str, Any]) -> dict[str, Any]:
                m = s.setdefault("migration", {})
                if str(m.get("job_id") or "") == spec.job_id:
                    m.update({"status": "failed", "phase": "failed", "error": err,
                              "finished_at": now2, "updated_at": now2})
                    hist = list(s.get("history") or [])
                    hist.append({
                        "kind": "embedding", "at": now2, "from": old_model, "to": target,
                        "collection": new_collection, "source": source, "updated_by": actor,
                        "probe_ok": bool((probe or {}).get("ok", True)),
                        "result": "failed", "error": err, "job_id": spec.job_id,
                    })
                    s["history"] = hist[-HISTORY_LIMIT:]
                return s

            with contextlib.suppress(Exception):
                self.runtime.update(_fail)
            raise ModelServiceError(
                "job_submit_failed",
                f"提交 embedding 迁移任务失败（{type(exc).__name__}）", 502) from exc
        actual_job = str(sub.get("job_id") or spec.job_id)
        merged = bool(sub.get("merged"))
        if actual_job != spec.job_id:
            def _fix_job(s: dict[str, Any]) -> dict[str, Any]:
                m = s.setdefault("migration", {})
                if str(m.get("job_id") or "") == spec.job_id:
                    m["job_id"] = actual_job
                    m["updated_at"] = _now_iso()
                    hist = list(s.get("history") or [])
                    for h in reversed(hist):
                        if (str(h.get("kind")) == "embedding" and h.get("result") == "queued"
                                and str(h.get("job_id") or "") == spec.job_id):
                            h["job_id"] = actual_job
                            break
                    s["history"] = hist[-HISTORY_LIMIT:]
                return s

            self.runtime.update(_fix_job)
        logger.info("embedding migration queued: job=%s %s -> %s (%s -> %s) by %s (%s)",
                    actual_job, old_model, target, old_collection, new_collection,
                    actor, source)
        return {
            "job_id": actual_job, "merged": merged, "status": "queued",
            "from_model": old_model, "to_model": target, "dims": int(dims),
            "old_collection": old_collection, "new_collection": new_collection,
            "timeout_s": timeout_s, "rescue": bool(rescue),
            "message": "embedding 迁移已入队（后台执行，17 条也走队列）；用 migration-status 查看进度",
        }

    def upgrade_embedding(self, target: str | None = None, *, actor: str = "",
                          source: str = "cli") -> dict[str, Any]:
        """入队 embedding 后台蓝绿迁移（仅 QDRANT_MODE=server；无论条数多少一律走队列）。"""
        settings, dims, base_collection = self._embedding_ctx()
        try:
            ensure_qdrant_server_mode(settings)
        except EmbeddingMigrationError as exc:
            raise ModelServiceError(exc.code, exc.message, exc.http_status) from exc
        if dims <= 0:
            raise ModelServiceError("config_error", "embedding_model_dims 未配置，无法迁移", 400)
        active_model = self.runtime.active_embedding_model(
            pinned=str(self.llm.embedding_model or ""))
        mig = self._active_migration()
        if str(mig.get("status") or "idle") in ACTIVE_STATUSES:
            raise ModelServiceError(
                "migration_in_progress",
                f"已有 embedding 迁移进行中（status={mig.get('status')}, "
                f"phase={mig.get('phase') or '-'}, job_id={mig.get('job_id') or '-'}）",
                409, {"migration": mig})
        try:
            ids = self._discover("embedding")
        except ModelServiceError as exc:
            self._audit_failure("embedding", active_model, str(target or ""), source=source,
                                actor=actor, error=f"{exc.code}: {exc.message}")
            raise
        probe: PR.ProbeResult | None = None
        chosen = ""
        if target is not None and str(target).strip():
            try:
                chosen = self._resolve_explicit(str(target), ids)
            except ModelServiceError as exc:
                self._audit_failure("embedding", active_model, str(target), source=source,
                                    actor=actor, error=f"{exc.code}: {exc.message}")
                raise
            probe = self._probe_embedding(chosen, dims=dims, refresh=True)
            if not probe.ok:
                self._audit_failure("embedding", active_model, chosen, source=source,
                                    actor=actor, error=f"{probe.error_kind}: {probe.reason}",
                                    probe=probe)
                raise ModelServiceError(
                    "probe_failed",
                    f"模型 {chosen} 探针未通过（{probe.error_kind}）：{probe.reason}",
                    422, {"probe": probe.as_dict()})
        else:
            ranked = MS.rank_embedding_models(ids, deny=self.deny)
            if not ranked:
                self._audit_failure("embedding", active_model, "", source=source, actor=actor,
                                    error="no_candidate")
                raise ModelServiceError(
                    "no_candidate",
                    "平台 /models 里没有符合策略的 embedding 模型（qwen*-text-embedding[-flash]）", 404)
            # 默认升级只考虑比当前生效模型「更新（排名更靠前）」的候选；不降级
            active_idx = next((i for i, m in enumerate(ranked)
                               if m.lower() == active_model.lower()), None)
            if active_idx is not None:
                newer = ranked[:active_idx]
            else:
                newer = ranked
            if not newer:
                self._audit_failure("embedding", active_model, "", source=source, actor=actor,
                                    error="already latest candidate")
                raise ModelServiceError(
                    "already_active",
                    f"当前 embedding 模型已是策略最新可用候选 {active_model}，没有更新的版本可升级", 400)
            attempts: list[dict[str, Any]] = []
            for mid in newer:
                pr = self._probe_embedding(mid, dims=dims, refresh=True)
                if pr.ok:
                    chosen, probe = mid, pr
                    break
                attempts.append({"model": mid, "error_kind": pr.error_kind,
                                 "reason": pr.reason})
            if not chosen or probe is None:
                self._audit_failure("embedding", active_model, newer[0], source=source,
                                    actor=actor, error=f"all candidates failed probe: {len(attempts)}")
                raise ModelServiceError(
                    "probe_failed",
                    "embedding 候选全部探针失败：" + "；".join(
                        f"{a['model']}({a['error_kind']})" for a in attempts[:5]),
                    422, {"attempts": attempts})
        if chosen.lower() == active_model.lower():
            raise ModelServiceError(
                "already_active", f"embedding 模型已是 {chosen}，无需迁移", 400)
        return self._enqueue_embedding_migration(
            old_model=active_model, target=chosen, probe=probe.as_dict() if probe else None,
            dims=dims, base_collection=base_collection, actor=actor, source=source,
            rescue=False)

    def cancel_embedding_upgrade(self, *, actor: str = "", source: str = "cli") -> dict[str, Any]:
        """协作式取消：queued 直接置 cancelled；running/cutover 置 cancel_requested 等 worker 安全退出。"""
        st = self.runtime.state(force=True)
        mig = dict(st.get("migration") or {})
        status = str(mig.get("status") or "idle")
        if status not in ACTIVE_STATUSES:
            return {"cancelled": False, "message": "没有进行中的 embedding 迁移任务",
                    "migration": mig}
        job_id = str(mig.get("job_id") or "")
        now = _now_iso()
        queued = status == "queued"
        fields: dict[str, Any] = {"cancel_requested": True, "updated_at": now,
                                   "cancel_requested_by": actor, "cancel_source": source}
        if queued:
            fields.update({"status": "cancelled", "phase": "cancelled",
                           "finished_at": now, "error": ""})

        def _mut(s: dict[str, Any]) -> dict[str, Any]:
            m = s.setdefault("migration", {})
            if str(m.get("job_id") or "") != job_id:
                raise ModelServiceError("migration_changed", "迁移任务状态已变化，请重新查看", 409)
            m.update(fields)
            if queued:
                hist = list(s.get("history") or [])
                hist.append({
                    "kind": "embedding", "at": now, "from": m.get("from_model") or "",
                    "to": m.get("to_model") or "", "collection": m.get("new_collection") or "",
                    "source": source, "updated_by": actor, "result": "cancelled",
                    "job_id": job_id,
                })
                s["history"] = hist[-HISTORY_LIMIT:]
            return s

        self.runtime.update(_mut)
        if queued and job_id:
            # 终止队列表里尚未被消费的 job 行，避免同一 idempotency_key 在取消后仍被合并到旧任务
            try:
                from src.jobs.store import build_job_store

                store = build_job_store(self._settings_obj())
                store.ensure_schema()
                store.mark_dead(job_id, error="cancelled by admin")
            except Exception as exc:
                logger.warning("mark cancelled migration job dead failed: %s", type(exc).__name__)
        new_mig = self._active_migration(force=True)
        logger.info("embedding migration cancel requested: job=%s status=%s by %s (%s)",
                    job_id, status, actor, source)
        if queued:
            return {"cancelled": True, "cancelled_now": True, "job_id": job_id,
                    "message": f"迁移任务已取消（job_id={job_id}）", "migration": new_mig}
        return {"cancelled": True, "requested": True, "job_id": job_id,
                "message": "已请求协作取消：将在当前批次/切指针前安全退出，旧 collection 不受影响",
                "migration": new_mig}

    def startup_embedding(self, *, actor: str = "rescue", source: str = "rescue") -> dict[str, Any]:
        """启动 embedding 检查（后台线程调用；fail-soft）：

        - 正常发现新版只提示不自动切；
        - 当前模型确认不可用（重试后仍 404 且 `/models` 确认不存在）→ 标 degraded（记忆降级 Noop）
          → 自动选最新可用候选（探针通过）→ 自动入队 rescue 迁移；
        - transient/auth/网络问题不触发 rescue（保持当前，仅告警）。
        """
        active = ""
        try:
            if not _env_bool("EMBEDDING_MODEL_DYNAMIC", True):
                return {"action": "skipped", "reason": "EMBEDDING_MODEL_DYNAMIC=false"}
            st = self.runtime.state(force=True)
            mig = dict(st.get("migration") or {})
            emb = dict(st.get("embedding") or {})
            if str(mig.get("status") or "idle") in ACTIVE_STATUSES:
                return {"action": "skipped", "reason": "migration_in_progress",
                        "job_id": mig.get("job_id")}
            active = self.runtime.active_embedding_model(
                pinned=str(self.llm.embedding_model or ""))
            settings, dims, base_collection = self._embedding_ctx()
            if not active:
                return {"action": "skipped", "reason": "no_embedding_model"}
            probe: PR.ProbeResult | None = None
            for attempt in range(3):
                probe = self._probe_embedding(active, dims=dims, refresh=True)
                if probe.ok or probe.error_kind != "model_unavailable":
                    break
                if attempt < 2:
                    self._sleep(0.2 * (attempt + 1))
            assert probe is not None
            if probe.ok:
                if str(emb.get("status") or "active") == "degraded":
                    now = _now_iso()

                    def _recover(s: dict[str, Any]) -> dict[str, Any]:
                        e = s.setdefault("embedding", {})
                        e["status"] = "active"
                        e["updated_at"] = now
                        return s

                    with contextlib.suppress(Exception):
                        self.runtime.update(_recover)
                    return {"action": "recovered", "model": active, "probe": probe.as_dict()}
                return {"action": "kept", "model": active, "probe": probe.as_dict()}
            if probe.error_kind != "model_unavailable":
                logger.warning("startup embedding check: %s %s (%s); keep current, no rescue",
                               active, probe.error_kind, probe.reason)
                return {"action": "warn", "reason": probe.error_kind,
                        "model": active, "probe": probe.as_dict()}
            # 确认模型确实不在 /models（防 404 来自 base_url 配置错误等）
            try:
                ids = self._discover("embedding")
            except Exception as exc:
                logger.warning("startup embedding rescue skipped: model list failed (%s)",
                               type(exc).__name__)
                return {"action": "warn", "reason": "discovery_failed",
                        "model": active, "probe": probe.as_dict()}
            if active in ids:
                logger.warning("startup embedding probe 404 but model %s is still listed; no rescue",
                               active)
                return {"action": "warn", "reason": "model_listed",
                        "model": active, "probe": probe.as_dict()}
            now = _now_iso()

            def _degrade(s: dict[str, Any]) -> dict[str, Any]:
                e = s.setdefault("embedding", {})
                e["status"] = "degraded"
                e["updated_at"] = now
                hist = list(s.get("history") or [])
                hist.append({
                    "kind": "embedding", "at": now, "from": active, "to": "",
                    "collection": self.runtime.active_collection(base_collection),
                    "source": source, "updated_by": actor, "probe_ok": False,
                    "result": "degraded", "error": f"{probe.error_kind}: {probe.reason}"[:200],
                })
                s["history"] = hist[-HISTORY_LIMIT:]
                return s

            with contextlib.suppress(Exception):
                self.runtime.update(_degrade)
            ranked = MS.rank_embedding_models(ids, deny=self.deny)
            chosen = ""
            chosen_probe: PR.ProbeResult | None = None
            attempts: list[dict[str, Any]] = []
            for mid in ranked:
                if mid.lower() == active.lower():
                    continue
                pr = self._probe_embedding(mid, dims=dims, refresh=True)
                if pr.ok:
                    chosen, chosen_probe = mid, pr
                    break
                attempts.append({"model": mid, "error_kind": pr.error_kind})
            if not chosen or chosen_probe is None:
                logger.warning("startup embedding degraded: no rescue candidate passed probe")
                return {"action": "degraded", "model": active, "reason": "no_candidate",
                        "attempts": attempts}
            try:
                res = self._enqueue_embedding_migration(
                    old_model=active, target=chosen, probe=chosen_probe.as_dict(),
                    dims=dims, base_collection=base_collection, actor=actor, source=source,
                    rescue=True)
            except ModelServiceError as exc:
                logger.warning("startup embedding rescue enqueue failed: %s (%s)",
                               exc.code, exc.message)
                return {"action": "degraded", "model": active, "reason": exc.code,
                        "message": exc.message}
            logger.warning("startup embedding rescue queued: %s -> %s job=%s",
                           active, chosen, res.get("job_id"))
            return {"action": "rescue_queued", "from_model": active, "to_model": chosen,
                    "job_id": res.get("job_id"), "status": "queued", "migration": res}
        except Exception as exc:
            logger.warning("startup embedding check failed (%s)", type(exc).__name__)
            return {"action": "error", "model": active, "error": type(exc).__name__}


def build_service(settings=None, *, runtime: RuntimeManager | None = None) -> ModelService:
    """CLI/独立脚本用：取默认 runtime（没有则 configure_runtime），构造 ModelService。"""
    from src.config.settings import load_settings
    from src.llm.runtime import configure_runtime

    s = settings or load_settings()
    rt = runtime or get_default_runtime() or configure_runtime(s)
    return ModelService(rt, s.llm, settings=s)
