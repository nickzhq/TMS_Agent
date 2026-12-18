"""Embedding 在线蓝绿迁移（2026-12-17，第三步）。

**只支持 QDRANT_MODE=server**（`memory.provider=mem0` + `vector_store.mode=server`）：
Qdrant local 是进程内嵌/独占目录锁，worker 子进程无法与 Web 共享；检测到非 server 模式直接
拒绝（`EmbeddingMigrationError("qdrant_mode_unsupported", ..., 400)`），文件头即此硬约束。

流程（后台 job `kind=llm.embedding_migrate`，`partition_key=llm:embedding`）：
  preparing   校验 + 探针新模型 + 复刻旧 collection 完整 schema（dense 维度/距离、sparse
              `bm25` 配置、payload 索引、on_disk 等）→ 新 collection `{base}_{model}_{dims}`
  backfilling 分批 scroll 旧 collection：保留 id / 完整 payload / 所有稀疏向量，只重算 dense
              向量 → upsert 新 collection；每批落 checkpoint（offset）+ 进度/速率/ETA
  catching_up 对比新旧 collection（payload指纹 + 稀疏向量），补嵌新增/变更、删除已删，
              循环到差集收敛（default max 20 passes）
  cutover     获取跨进程独占写闸门（`src/llm/write_gate.py`）→ 闸门内最后增量追平 + 条数校验
              → 原子切换 runtime `{embedding.model, embedding.collection}` + version+1
              → `migration.status=done`（同一 CAS 写入）→ 释放闸门
  done        旧 collection 保留备份（`migration.backups`；超过 `EMBEDDING_BACKUP_KEEP_DAYS` 清理）
  failed/cancelled  旧 collection 保持 active 不动；清理半成品新 collection；错误写 runtime/job

约束/保障：
- 崩溃/重投：checkpoint 续跑（新 collection 已建且 `checkpoint.target_ready` 时按 offset 续传）；
  worker 崩溃窗口若已切完但 job 未 finish，重投检测 runtime status=done 幂等结束；
  `partition_key=llm:embedding` 同键串行防双跑；
- 取消：协作式（runtime `migration.cancel_requested=true`，worker 在批次/阶段间检查后清理新
  collection 并标记 cancelled；queued 取消后 worker 认领即跳过）；
- 进度：runtime snapshot 每批更新（含 checkpoint/rate/eta）；job progress 事件节流（≥1s 或
  ≥1%），末条必达；
- 写闸门只包 mem0 写入口（见 `GatedMemory`），不挡读/聊天/出账/估价；
- 不迁移/不改 `data/mem0_history.db`；不修改旧 collection；
- 切换后不承诺自动无损回滚（旧 collection 保留作备份/审计；新写入只在新 collection）。
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from src.config.settings import LLMSettings
from src.llm import probes as PR
from src.llm import model_select as MS
from src.llm.runtime import RuntimeManager

logger = logging.getLogger("tms.llm.embedding_migrate")

__all__ = [
    "EMBEDDING_MIGRATE_KIND",
    "EMBEDDING_PARTITION_KEY",
    "ACTIVE_STATUSES",
    "EmbeddingMigrationError",
    "EmbeddingMigrator",
    "QdrantGateway",
    "ensure_qdrant_server_mode",
    "run_migration_job",
    "target_collection_name",
    "build_default_embedder",
    "migration_prepare_payload",
]

EMBEDDING_MIGRATE_KIND = "llm.embedding_migrate"
EMBEDDING_PARTITION_KEY = "llm:embedding"
ACTIVE_STATUSES = ("queued", "running", "cutover")


class EmbeddingMigrationError(RuntimeError):
    """embedding 迁移的可控错误（带 code/http_status，service 映射为 ModelServiceError）。"""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.http_status = int(http_status)


class _Cancelled(Exception):
    """内部：协作式取消。"""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return int(default)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return float(default)


def env_batch_size() -> int:
    return max(1, _env_int("EMBEDDING_MIGRATE_BATCH", 64))


def env_rps() -> float:
    return max(0.0, _env_float("EMBEDDING_MIGRATE_RPS", 5.0))


def env_max_passes() -> int:
    return max(1, _env_int("EMBEDDING_MIGRATE_MAX_PASSES", 20))


def env_backup_keep_days() -> int:
    return max(0, _env_int("EMBEDDING_BACKUP_KEEP_DAYS", 7))


def env_migration_timeout_s() -> int:
    # 可配置的大兜底值；hard timeout = timeout_s × JOBS_HARD_TIMEOUT_MULT（默认 2×）
    return max(60, _env_int("EMBEDDING_MIGRATE_TIMEOUT_S", 14400))


def env_gate_timeout_s() -> float:
    return max(1.0, _env_float("EMBEDDING_MIGRATE_GATE_TIMEOUT_S", 300.0))


# ---------------------------------------------------------------------------
# 模式校验 / 命名
# ---------------------------------------------------------------------------

def ensure_qdrant_server_mode(settings: Any) -> tuple[str, int]:
    """仅 QDRANT_MODE=server；返回 (host, port)。"""
    mem = getattr(settings, "memory", None)
    vs = getattr(mem, "vector_store", None)
    provider = str(getattr(mem, "provider", "mem0") or "mem0").lower()
    mode = str(getattr(vs, "mode", "local") or "local").lower()
    if provider != "mem0" or mode != "server":
        raise EmbeddingMigrationError(
            "qdrant_mode_unsupported",
            "embedding 在线蓝绿迁移仅支持 Qdrant server 模式"
            f"（memory.provider=mem0 且 QDRANT_MODE=server；当前 provider={provider}, mode={mode}）。"
            " local 嵌入模式不支持后台迁移。",
            400)
    host = str(getattr(vs, "host", "localhost") or "localhost")
    port = int(getattr(vs, "port", 6333) or 6333)
    return host, port


def _safe_part(text: str, default: str = "x") -> str:
    part = re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "").strip()).strip("_")
    return part or default


def target_collection_name(base_collection: str, model: str, dims: int) -> str:
    """新 collection 名：`{base}_{model}_{dims}`（Qdrant 命名安全化，最多 255 字符）。"""
    base = _safe_part(base_collection or "user_preferences", "user_preferences")
    model_part = _safe_part(model, "model")
    return f"{base}_{model_part}_{int(dims)}"[:255]


def migration_prepare_payload(*, from_model: str, to_model: str, dims: int,
                              old_collection: str, new_collection: str,
                              actor: str = "", source: str = "admin",
                              rescue: bool = False,
                              probe: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "from_model": str(from_model or ""),
        "to_model": str(to_model or ""),
        "dims": int(dims or 0),
        "old_collection": str(old_collection or ""),
        "new_collection": str(new_collection or ""),
        "actor": str(actor or ""),
        "source": str(source or "admin"),
        "rescue": bool(rescue),
        "probe": dict(probe or {}),
    }


# ---------------------------------------------------------------------------
# 向量 / 文本 / 指纹
# ---------------------------------------------------------------------------

def _plain_id(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _plain_offset(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _is_dense_value(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and (not value or isinstance(value[0], (int, float)))


def _plain_sparse(value: Any) -> dict[str, list]:
    if isinstance(value, dict):
        return {"indices": list(value.get("indices") or []),
                "values": list(value.get("values") or [])}
    if hasattr(value, "indices") and hasattr(value, "values"):
        return {"indices": list(value.indices), "values": list(value.values)}
    return {"indices": [], "values": []}


def _normalize_raw_vector(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, dict):
        out: dict[str, Any] = {}
        for k, v in raw.items():
            if _is_dense_value(v):
                out[k] = [float(x) for x in v]
            elif isinstance(v, (dict,)) or (hasattr(v, "indices") and hasattr(v, "values")):
                out[k] = _plain_sparse(v)
            else:
                out[k] = v
        return out
    if isinstance(raw, (list, tuple)):
        return [float(x) for x in raw]
    return raw


def _replace_dense_vector(raw_vector: Any, new_dense: list[float]) -> Any:
    """保留稀疏向量与其它命名向量，只替换稠密向量。"""
    dense = [float(x) for x in new_dense]
    if isinstance(raw_vector, (list, tuple)) or raw_vector is None:
        return dense
    if isinstance(raw_vector, dict):
        out: dict[str, Any] = {}
        replaced = False
        for k, v in raw_vector.items():
            if _is_dense_value(v) and not replaced:
                out[k] = dense
                replaced = True
            else:
                out[k] = v
        if not replaced:
            out[""] = dense
        return out
    return dense


def _point_fingerprint(point: dict[str, Any]) -> str:
    """比较用指纹：完整 payload（data/text_lemmatized/hash/updated_at 等）。

    稀疏向量由 payload 文本派生；不计 dense（新旧模型稠密向量本就不同）。
    """
    payload = point.get("payload") or {}
    try:
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        text = repr(payload)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _point_text(point: dict[str, Any]) -> str:
    payload = point.get("payload") or {}
    text = payload.get("data")
    if not text:
        text = payload.get("text_lemmatized")
    return str(text or " ")


# ---------------------------------------------------------------------------
# Qdrant server gateway（真实服务器；测试可注入 fake 实现同接口）
# ---------------------------------------------------------------------------

class QdrantGateway:
    """Qdrant server 操作封装（保留 schema/sparse/payload；只读写指定 collection）。"""

    def __init__(self, host: str, port: int, timeout: float = 30.0):
        from qdrant_client import QdrantClient

        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._client = QdrantClient(host=host, port=int(port), timeout=timeout)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._client.close()

    def collection_exists(self, name: str) -> bool:
        try:
            return bool(self._client.collection_exists(name))
        except Exception:
            try:
                self._client.get_collection(name)
                return True
            except Exception:
                return False

    def clone_collection(self, source: str, target: str) -> None:
        """按旧 collection 完整复刻 schema：dense 配置、sparse bm25、payload 索引、on_disk 等。"""
        info = self._client.get_collection(source)
        params = info.config.params
        kwargs: dict[str, Any] = {
            "collection_name": target,
            "vectors_config": copy.deepcopy(params.vectors),
            "on_disk_payload": bool(getattr(params, "on_disk_payload", True)),
        }
        sparse = getattr(params, "sparse_vectors", None)
        if sparse:
            kwargs["sparse_vectors_config"] = copy.deepcopy(sparse)
        for attr in ("shard_number", "replication_factor", "write_consistency_factor"):
            val = getattr(params, attr, None)
            if val:
                kwargs[attr] = val
        with contextlib.suppress(Exception):
            hnsw = getattr(info.config, "hnsw_config", None)
            if hnsw is not None:
                from qdrant_client import models as qm

                kwargs["hnsw_config"] = qm.HnswConfigDiff(
                    m=getattr(hnsw, "m", None), ef_construct=getattr(hnsw, "ef_construct", None),
                    full_scan_threshold=getattr(hnsw, "full_scan_threshold", None),
                    max_indexing_threads=getattr(hnsw, "max_indexing_threads", None),
                    on_disk=getattr(hnsw, "on_disk", None))
        self._client.create_collection(**kwargs)
        for field, idx in (getattr(info, "payload_schema", None) or {}).items():
            schema = getattr(idx, "params", None)
            if schema is None:
                schema = getattr(idx, "data_type", None)
            if hasattr(schema, "value"):
                schema = schema.value
            if not schema:
                continue
            try:
                self._client.create_payload_index(
                    collection_name=target, field_name=field, field_schema=schema)
            except Exception:
                logger.warning("clone payload index failed field=%s collection=%s",
                               field, target, exc_info=True)

    def delete_collection(self, name: str) -> None:
        self._client.delete_collection(name)

    def count(self, name: str) -> int:
        res = self._client.count(collection_name=name, exact=True)
        return int(getattr(res, "count", 0) or 0)

    def scroll(self, name: str, *, offset: Any = None, limit: int = 64,
               with_vectors: bool = True) -> tuple[list[dict[str, Any]], Any]:
        records, next_off = self._client.scroll(
            collection_name=name, offset=offset, limit=int(limit),
            with_payload=True, with_vectors=bool(with_vectors))
        pts: list[dict[str, Any]] = []
        for r in records or []:
            pts.append({
                "id": _plain_id(getattr(r, "id", None)),
                "payload": dict(getattr(r, "payload", None) or {}),
                "vector": _normalize_raw_vector(getattr(r, "vector", None)),
            })
        return pts, _plain_offset(next_off)

    def upsert(self, name: str, points: list[dict[str, Any]]) -> None:
        from qdrant_client import models as qm

        structs = []
        for p in points:
            raw = p.get("vector")
            if isinstance(raw, dict):
                vec: dict[str, Any] = {}
                for k, v in raw.items():
                    if isinstance(v, dict) and "indices" in v and "values" in v:
                        vec[k] = qm.SparseVector(indices=list(v["indices"]), values=list(v["values"]))
                    else:
                        vec[k] = v
            else:
                vec = raw
            structs.append(qm.PointStruct(id=p["id"], vector=vec, payload=p.get("payload") or {}))
        if structs:
            self._client.upsert(collection_name=name, points=structs, wait=True)

    def delete_points(self, name: str, ids: list[Any]) -> None:
        from qdrant_client import models as qm

        if ids:
            self._client.delete(collection_name=name,
                                points_selector=qm.PointIdsList(points=list(ids)), wait=True)


# ---------------------------------------------------------------------------
# Embedding 函数
# ---------------------------------------------------------------------------

def build_default_embedder(llm: LLMSettings, model: str, dims: int, *,
                           timeout: float | None = None) -> Callable[[list[str]], list[list[float]]]:
    """默认 embedder：OpenAI 兼容 embeddings endpoint（embedding_* 端点，空回退主端点）。"""
    base, key = PR.embedding_endpoint(llm)
    if not base or not key:
        raise EmbeddingMigrationError("config_error", "embedding endpoint 未配置（base_url/api_key）", 400)
    from openai import OpenAI

    client = OpenAI(base_url=base, api_key=key,
                    timeout=float(timeout or _env_float("LLM_PROBE_TIMEOUT_S", 10.0) * 3))

    def _embed(texts: list[str]) -> list[list[float]]:
        resp = client.embeddings.create(model=model, input=list(texts), dimensions=int(dims))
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
            out.append([float(x) for x in vec])
        if len(out) != len(texts):
            raise EmbeddingMigrationError(
                "embedding_count_mismatch",
                f"embedding 返回数量不符：got {len(out)}, expected {len(texts)}", 502)
        for vec in out:
            if len(vec) != int(dims):
                raise EmbeddingMigrationError(
                    "dimension_mismatch",
                    f"embedding 维度不符：got {len(vec)}, expected {dims}", 502)
        return out

    return _embed


# ---------------------------------------------------------------------------
# 迁移器
# ---------------------------------------------------------------------------

class EmbeddingMigrator:
    """在线蓝绿迁移核心（可注入 gateway / embed_fn / gate / probe_fn / sleep_fn 离线测试）。"""

    def __init__(self, runtime: RuntimeManager, settings: Any, gateway: Any, *,
                 embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
                 gate: Any = None, job_id: str = "", payload: dict[str, Any] | None = None,
                 progress_cb: Callable[[str], None] | None = None,
                 probe_fn: Callable[[str, int], PR.ProbeResult] | None = None,
                 batch_size: int | None = None, rps: float | None = None,
                 max_passes: int | None = None, sleep_fn: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 gate_timeout_s: float | None = None,
                 update_interval_s: float | None = None):
        self.runtime = runtime
        self.settings = settings
        self.gateway = gateway
        self.embed_fn = embed_fn
        self.gate = gate
        self.job_id = str(job_id or "")
        self.payload = dict(payload or {})
        self.progress_cb = progress_cb or (lambda _txt: None)
        self.probe_fn = probe_fn
        self.batch_size = int(batch_size or env_batch_size())
        self.rps = float(env_rps() if rps is None else rps)
        self.max_passes = int(max_passes or env_max_passes())
        self.sleep_fn = sleep_fn
        self.clock = clock
        self.gate_timeout_s = float(env_gate_timeout_s() if gate_timeout_s is None
                                    else gate_timeout_s)
        self.update_interval_s = float(1.0 if update_interval_s is None else update_interval_s)
        self._last_progress_emit = 0.0
        self._last_progress_pct = -1.0
        self._next_embed_at: float | None = None
        self._started_clock: float | None = None
        self._switched = False
        self._old_collection = ""
        self._new_collection = ""
        self._to_model = ""
        self._from_model = ""
        self._dims = 0

    # ---------- runtime 快照 ----------

    def _write_migration(self, fields: dict[str, Any], *, history: dict[str, Any] | None = None,
                         require_job: bool = True) -> dict[str, Any]:
        job_id = self.job_id

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            mig = st.setdefault("migration", {})
            if require_job and job_id and str(mig.get("job_id") or "") != job_id:
                raise EmbeddingMigrationError(
                    "stale_migration_job",
                    f"运行时迁移任务已变化（current={mig.get('job_id')!r}，本任务={job_id!r}），放弃旧任务",
                    409)
            for k, v in fields.items():
                mig[k] = v
            mig["updated_at"] = _now_iso()
            if history:
                hist = list(st.get("history") or [])
                hist.append(history)
                st["history"] = hist[-20:]
            return st

        return self.runtime.update(_mut)

    def _is_cancelled(self) -> bool:
        st = self.runtime.state(force=True)
        mig = st.get("migration") or {}
        if self.job_id and str(mig.get("job_id") or "") != self.job_id:
            return True
        return bool(mig.get("cancel_requested")) or str(mig.get("status") or "") == "cancelled"

    def _check_cancel(self) -> None:
        if self._is_cancelled():
            raise _Cancelled()

    def _emit_progress(self, text: str, *, pct: float = 0.0, force: bool = False) -> None:
        now = self.clock()
        should = force or self._last_progress_emit <= 0.0 or \
            (now - self._last_progress_emit) >= self.update_interval_s or \
            abs(float(pct) - self._last_progress_pct) >= 1.0
        if not should:
            return
        self._last_progress_emit = now
        self._last_progress_pct = float(pct)
        try:
            self.progress_cb(str(text))
        except Exception:
            logger.debug("progress callback failed", exc_info=True)

    def _update_progress(self, *, phase: str, processed: int, total: int,
                         upserted: int = 0, deleted: int = 0,
                         checkpoint: dict[str, Any] | None = None,
                         status: str = "running", force_emit: bool = False,
                         extra: dict[str, Any] | None = None) -> None:
        total = max(0, int(total))
        processed = max(0, int(processed))
        if phase == "done":
            pct = 100.0
        elif total > 0:
            pct = min(100.0, round(processed * 100.0 / total, 2))
        else:
            pct = 0.0
        elapsed = max(0.001, (self.clock() - self._started_clock)) if self._started_clock else 0.0
        rate = round(processed / elapsed, 2) if elapsed > 0 and processed else 0.0
        eta = None
        if rate > 0 and total > processed:
            eta = int(max(0.0, (total - processed) / rate))
        fields: dict[str, Any] = {
            "status": status, "phase": phase, "processed": processed, "total": total,
            "percent": pct, "upserted": int(upserted), "deleted": int(deleted),
            "rate": rate, "eta_s": eta,
        }
        if checkpoint is not None:
            fields["checkpoint"] = checkpoint
        if extra:
            fields.update(extra)
        self._write_migration(fields)
        self._emit_progress(
            f"embedding 迁移 {phase}: {processed}/{total} ({pct:.1f}%) "
            f"速率 {rate}/s" + (f" 预计剩余 {eta}s" if eta is not None else ""),
            pct=pct, force=force_emit or phase == "done")

    # ---------- embed 调用（限速 + 重试 + 维度校验） ----------

    def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if self.embed_fn is None:
            raise EmbeddingMigrationError("config_error", "embed_fn is not configured", 400)
        if self.rps and self.rps > 0:
            now = self.clock()
            if self._next_embed_at is not None and self._next_embed_at > now:
                self.sleep_fn(self._next_embed_at - now)
                now = self.clock()
            self._next_embed_at = max(now, self._next_embed_at or now) + len(texts) / self.rps
        last_exc: Exception | None = None
        for attempt in range(3):
            self._check_cancel()
            try:
                vecs = self.embed_fn(list(texts))
                if len(vecs) != len(texts):
                    raise EmbeddingMigrationError(
                        "embedding_count_mismatch",
                        f"embedding 返回数量不符：got {len(vecs)}, expected {len(texts)}", 502)
                for vec in vecs:
                    if self._dims and len(vec) != self._dims:
                        raise EmbeddingMigrationError(
                            "dimension_mismatch",
                            f"embedding 维度不符：got {len(vec)}, expected {self._dims}", 502)
                return vecs
            except _Cancelled:
                raise
            except EmbeddingMigrationError:
                raise
            except Exception as exc:
                last_exc = exc
                kind = PR.classify_error(exc, "embedding")[0]
                if attempt >= 2 or kind in ("auth", "config", "capability"):
                    break
                self.sleep_fn(0.5 * (2 ** attempt))
            self._check_cancel()
        raise EmbeddingMigrationError(
            "embedding_failed",
            f"embedding 调用失败（{type(last_exc).__name__}）", 502) from last_exc

    # ---------- catch-up diff ----------

    def _catch_up_once(self, old_col: str, new_col: str) -> dict[str, int]:
        # 1) 新 collection 的 id -> 指纹（只需 payload；稀疏向量由 payload 文本派生）
        new_fp: dict[Any, str] = {}
        offset = None
        while True:
            self._check_cancel()
            pts, offset = self.gateway.scroll(new_col, offset=offset, limit=self.batch_size,
                                              with_vectors=False)
            if not pts:
                break
            for p in pts:
                new_fp[p["id"]] = _point_fingerprint(p)
            if offset is None:
                break
        # 2) 扫旧 collection：补嵌新增/变更点；同时记录 old_ids
        old_ids: set = set()
        changed: list[dict[str, Any]] = []
        upserted = 0
        offset = None
        while True:
            self._check_cancel()
            pts, offset = self.gateway.scroll(old_col, offset=offset, limit=self.batch_size,
                                              with_vectors=True)
            if not pts:
                break
            for p in pts:
                pid = p["id"]
                old_ids.add(pid)
                fp = _point_fingerprint(p)
                if new_fp.get(pid) != fp:
                    changed.append(p)
            while len(changed) >= self.batch_size:
                batch, changed = changed[:self.batch_size], changed[self.batch_size:]
                upserted += self._upsert_changed(new_col, batch, new_fp)
            if offset is None:
                break
        if changed:
            upserted += self._upsert_changed(new_col, changed, new_fp)
        # 3) 删除旧 collection 已删的 id
        to_delete = [pid for pid in new_fp.keys() if pid not in old_ids]
        deleted = 0
        if to_delete:
            self._check_cancel()
            self.gateway.delete_points(new_col, to_delete)
            deleted = len(to_delete)
            for pid in to_delete:
                new_fp.pop(pid, None)
        return {"upserted": upserted, "deleted": deleted}

    def _upsert_changed(self, new_col: str, batch: list[dict[str, Any]],
                        new_fp: dict[Any, str]) -> int:
        if not batch:
            return 0
        vecs = self._embed_texts([_point_text(p) for p in batch])
        out = [{"id": p["id"], "payload": p.get("payload") or {},
                "vector": _replace_dense_vector(p.get("vector"), vec)}
               for p, vec in zip(batch, vecs)]
        self.gateway.upsert(new_col, out)
        for p in batch:
            new_fp[p["id"]] = _point_fingerprint(p)
        return len(batch)

    # ---------- main ----------

    def _prepare_params(self, mig0: dict[str, Any]) -> tuple[str, str, str, str, int]:
        from_model = str(self.payload.get("from_model")
                         or mig0.get("from_model")
                         or self.runtime.active_embedding_model())
        to_model = str(self.payload.get("to_model") or mig0.get("to_model") or "")
        memory = getattr(self.settings, "memory", None)
        vs = getattr(memory, "vector_store", None)
        default_coll = str(getattr(vs, "collection_name", "") or "")
        old_collection = str(self.payload.get("old_collection")
                             or mig0.get("old_collection")
                             or self.runtime.active_collection(default_coll))
        new_collection = str(self.payload.get("new_collection")
                             or mig0.get("new_collection") or "")
        dims = int(self.payload.get("dims") or mig0.get("dims")
                   or self.runtime.embedding_dims or 0)
        if not to_model or not old_collection or not new_collection:
            raise EmbeddingMigrationError("invalid_payload",
                                          "迁移 payload 缺少 to_model/collection", 400)
        if not dims:
            raise EmbeddingMigrationError("invalid_dims", "embedding dims 未配置", 400)
        if old_collection == new_collection:
            raise EmbeddingMigrationError("same_collection", "新旧 collection 不能相同", 400)
        ensure_qdrant_server_mode(self.settings)
        return from_model, to_model, old_collection, new_collection, dims

    def run(self) -> dict[str, Any]:
        st0 = self.runtime.state(force=True)
        mig0 = dict(st0.get("migration") or {})
        cur_job = str(mig0.get("job_id") or "")
        if self.job_id and cur_job != self.job_id:
            return {"skipped": True, "reason": "migration_not_current",
                    "job_id": self.job_id, "current_job_id": cur_job}
        status0 = str(mig0.get("status") or "idle")
        if status0 == "cancelled":
            return {"cancelled": True, "skipped": True, "job_id": self.job_id}
        if status0 == "done":
            emb = st0.get("embedding") or {}
            return {"status": "done", "already_done": True, "job_id": self.job_id,
                    "model": emb.get("model") or "", "collection": emb.get("collection") or ""}

        self._started_clock = self.clock()
        now = _now_iso()

        try:
            (self._from_model, self._to_model, self._old_collection,
             self._new_collection, self._dims) = self._prepare_params(mig0)
            source = str(self.payload.get("source") or "admin")
            actor = str(self.payload.get("actor") or "")

            # ---- preparing ----
            self._write_migration({
                "status": "running", "phase": "preparing", "started_at": mig0.get("started_at") or now,
                "finished_at": "", "error": "", "cancel_requested": bool(mig0.get("cancel_requested")),
                "from_model": self._from_model, "to_model": self._to_model,
                "old_collection": self._old_collection, "new_collection": self._new_collection,
                "dims": self._dims,
            })
            self._emit_progress(f"embedding 迁移 preparing: {self._old_collection} -> {self._new_collection}",
                                pct=0.0, force=True)
            self._check_cancel()
            probe_dict = dict(self.payload.get("probe") or {})
            if self.probe_fn is not None:
                pr = self.probe_fn(self._to_model, self._dims)
                if not pr.ok:
                    raise EmbeddingMigrationError(
                        "probe_failed", f"目标 embedding 模型探针失败（{pr.error_kind}）：{pr.reason}", 422)
                probe_dict = pr.as_dict()
            elif not probe_dict.get("ok"):
                pr = PR.probe_embedding_model(
                    self.runtime.effective_llm(getattr(self.settings, "llm", None)),
                    self._to_model, dims=self._dims)
                if not pr.ok:
                    raise EmbeddingMigrationError(
                        "probe_failed", f"目标 embedding 模型探针失败（{pr.error_kind}）：{pr.reason}", 422)
                probe_dict = pr.as_dict()

            if not self.gateway.collection_exists(self._old_collection):
                raise EmbeddingMigrationError(
                    "old_collection_missing", f"旧 collection 不存在：{self._old_collection}", 404)

            cp = dict(mig0.get("checkpoint") or {})
            resuming = bool(cp.get("target_ready")) and self.gateway.collection_exists(self._new_collection)
            if not resuming:
                if self.gateway.collection_exists(self._new_collection):
                    self.gateway.delete_collection(self._new_collection)
                self.gateway.clone_collection(self._old_collection, self._new_collection)
                total = self.gateway.count(self._old_collection)
                cp = {"target_ready": True, "offset": None, "backfill_done": False}
                processed = 0
                upserted = 0
                deleted = 0
                self._write_migration({
                    "phase": "backfilling", "total": total, "processed": 0,
                    "upserted": 0, "deleted": 0, "percent": 0.0, "rate": 0.0,
                    "eta_s": None, "checkpoint": cp, "started_at": now,
                })
            else:
                total = int(mig0.get("total") or self.gateway.count(self._old_collection))
                processed = int(mig0.get("processed") or 0)
                upserted = int(mig0.get("upserted") or 0)
                deleted = int(mig0.get("deleted") or 0)
                phase_resume = "catching_up" if cp.get("backfill_done") else "backfilling"
                self._write_migration({"phase": phase_resume, "total": total})

            # ---- backfilling ----
            if not cp.get("backfill_done"):
                self._update_progress(phase="backfilling", processed=processed, total=total,
                                      upserted=upserted, deleted=deleted, checkpoint=cp,
                                      force_emit=True)
                while True:
                    self._check_cancel()
                    offset = cp.get("offset")
                    pts, next_off = self.gateway.scroll(
                        self._old_collection, offset=offset, limit=self.batch_size,
                        with_vectors=True)
                    if not pts:
                        cp["backfill_done"] = True
                        cp["offset"] = None
                        break
                    vecs = self._embed_texts([_point_text(p) for p in pts])
                    self._check_cancel()
                    out = [{"id": p["id"], "payload": p.get("payload") or {},
                            "vector": _replace_dense_vector(p.get("vector"), vec)}
                           for p, vec in zip(pts, vecs)]
                    self.gateway.upsert(self._new_collection, out)
                    processed += len(pts)
                    upserted += len(pts)
                    cp["offset"] = next_off
                    backfill_done = next_off is None
                    if backfill_done:
                        cp["backfill_done"] = True
                        cp["offset"] = None
                    self._update_progress(
                        phase="catching_up" if backfill_done else "backfilling",
                        processed=processed, total=total, upserted=upserted, deleted=deleted,
                        checkpoint=cp, force_emit=backfill_done)
                    if backfill_done:
                        break

            # ---- catching_up ----
            self._write_migration({"phase": "catching_up"})
            self._update_progress(phase="catching_up", processed=max(processed, total),
                                  total=total, upserted=upserted, deleted=deleted, checkpoint=cp,
                                  force_emit=True)
            passes = 0
            while True:
                self._check_cancel()
                delta = self._catch_up_once(self._old_collection, self._new_collection)
                upserted += delta["upserted"]
                deleted += delta["deleted"]
                passes += 1
                self._update_progress(
                    phase="catching_up", processed=max(processed, total), total=total,
                    upserted=upserted, deleted=deleted, checkpoint=cp,
                    force_emit=(delta["upserted"] == 0 and delta["deleted"] == 0),
                    extra={"pass": passes})
                if delta["upserted"] == 0 and delta["deleted"] == 0:
                    break
                if passes >= self.max_passes:
                    raise EmbeddingMigrationError(
                        "catch_up_not_converged",
                        f"增量追平 {passes} 轮仍未收敛（max_passes={self.max_passes}），保留旧 collection", 409)
                self.sleep_fn(0.2)

            # ---- cutover（跨进程写闸门内：最后 delta + 条数校验 + 原子切换） ----
            self._check_cancel()
            if self.gate is None:
                return self._cutover(self._old_collection, self._new_collection,
                                     total=total, processed=processed, upserted=upserted,
                                     deleted=deleted, checkpoint=cp, probe=probe_dict,
                                     source=source, actor=actor, passes=passes)
            with self.gate.exclusive(timeout=self.gate_timeout_s):
                return self._cutover(self._old_collection, self._new_collection,
                                     total=total, processed=processed, upserted=upserted,
                                     deleted=deleted, checkpoint=cp, probe=probe_dict,
                                     source=source, actor=actor, passes=passes)
        except _Cancelled:
            self._cleanup_target()
            now = _now_iso()
            cur_mig = dict(self.runtime.state(force=True).get("migration") or {})
            cancelled_by = str(cur_mig.get("cancel_requested_by") or "")
            cancel_source = str(cur_mig.get("cancel_source") or source)
            with contextlib.suppress(Exception):
                self._write_migration({
                    "status": "cancelled", "phase": "cancelled", "error": "",
                    "finished_at": now, "cancel_requested": True, "eta_s": 0,
                }, history={
                    "kind": "embedding", "at": now, "from": self._from_model,
                    "to": self._to_model, "collection": self._new_collection,
                    "source": cancel_source, "updated_by": cancelled_by, "result": "cancelled",
                    "job_id": self.job_id,
                })
            logger.info("embedding migration cancelled job=%s", self.job_id)
            return {"status": "cancelled", "job_id": self.job_id,
                    "from_model": self._from_model, "to_model": self._to_model}
        except Exception as exc:
            self._cleanup_target()
            msg = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
            if isinstance(exc, EmbeddingMigrationError):
                err_text = f"{exc.code}: {exc.message}"
            else:
                err_text = f"{type(exc).__name__}: {str(exc)[:240]}"
            now = _now_iso()
            with contextlib.suppress(Exception):
                self._write_migration({
                    "status": "failed", "phase": "failed", "error": str(err_text)[:400],
                    "finished_at": now,
                }, history={
                    "kind": "embedding", "at": now, "from": self._from_model,
                    "to": self._to_model, "collection": self._new_collection,
                    "source": "migration", "updated_by": "", "result": "failed",
                    "job_id": self.job_id, "error": str(err_text)[:200],
                })
            logger.warning("embedding migration failed job=%s: %s", self.job_id, err_text)
            raise

    def _cutover(self, old_col: str, new_col: str, *, total: int, processed: int,
                 upserted: int, deleted: int, checkpoint: dict[str, Any],
                 probe: dict[str, Any], source: str, actor: str, passes: int) -> dict[str, Any]:
        self._check_cancel()
        self._write_migration({"status": "cutover", "phase": "switching"})
        self._update_progress(phase="switching", processed=max(processed, total), total=total,
                              upserted=upserted, deleted=deleted, checkpoint=checkpoint,
                              status="cutover", force_emit=True)
        # 闸门内最后增量追平（此时所有 mem0 写已结束，新写被 exclusive 阻塞）
        final_passes = 0
        while True:
            self._check_cancel()
            delta = self._catch_up_once(old_col, new_col)
            upserted += delta["upserted"]
            deleted += delta["deleted"]
            final_passes += 1
            if delta["upserted"] == 0 and delta["deleted"] == 0:
                break
            if final_passes >= 5:
                raise EmbeddingMigrationError("catch_up_not_converged",
                                              "cutover 最后增量追平未收敛，放弃切换", 409)
        self._check_cancel()
        old_count = self.gateway.count(old_col)
        new_count = self.gateway.count(new_col)
        if old_count != new_count:
            raise EmbeddingMigrationError(
                "count_mismatch",
                f"切换前条数校验失败：old={old_count}, new={new_count}，保留旧 collection", 409)
        migrated_total = old_count
        now = _now_iso()
        done_cp = dict(checkpoint)
        done_cp.update({"target_ready": True, "offset": None, "backfill_done": True})
        probe_dict = dict(probe or {"ok": True, "model": self._to_model, "kind": "embedding",
                                    "error_kind": "ok", "reason": "", "checks": {"dims": self._dims}})
        job_id = self.job_id
        old_model = self._from_model
        to_model = self._to_model
        dims = self._dims

        def _mut(st: dict[str, Any]) -> dict[str, Any]:
            mig = st.setdefault("migration", {})
            if mig.get("job_id"):
                if job_id and str(mig.get("job_id") or "") != job_id:
                    raise EmbeddingMigrationError("stale_migration_job",
                                                  "runtime migration job changed before switch", 409)
                if mig.get("cancel_requested"):
                    # 切指针前毫秒级竞态：在 CAS mutator 内部再检查一次取消标志
                    raise _Cancelled()
            emb = st.setdefault("embedding", {})
            prev_model = str(emb.get("model") or "") or old_model
            emb["model"] = to_model
            emb["collection"] = new_col
            emb["dims"] = int(dims)
            emb["status"] = "active"
            emb["source"] = str(source or "admin")
            emb["updated_at"] = now
            emb["updated_by"] = str(actor or "")
            emb["probe"] = probe_dict
            emb["probe_checked_at"] = now
            hist = list(st.get("history") or [])
            hist.append({
                "kind": "embedding", "at": now, "from": prev_model, "to": to_model,
                "collection": new_col, "source": str(source or "admin"),
                "updated_by": str(actor or ""), "probe_ok": True, "result": "ok",
                "job_id": job_id,
            })
            st["history"] = hist[-20:]
            mig.update({
                "status": "done", "phase": "done", "from_model": old_model, "to_model": to_model,
                "old_collection": old_col, "new_collection": new_col, "dims": int(dims),
                "processed": migrated_total, "total": migrated_total, "percent": 100.0,
                "upserted": upserted, "deleted": deleted, "eta_s": 0,
                "checkpoint": done_cp, "cancel_requested": False, "error": "",
                "finished_at": now, "updated_at": now, "pass": passes,
            })
            backups = [b for b in list(mig.get("backups") or [])
                       if not (isinstance(b, dict) and b.get("collection") == new_col)]
            if old_col and old_col != new_col and not any(
                    isinstance(b, dict) and b.get("collection") == old_col for b in backups):
                backups.append({
                    "collection": old_col, "retired_at": now,
                    "from_model": old_model, "reason": "embedding_migration",
                })
            mig["backups"] = backups
            return st

        self.runtime.update(_mut)
        self._switched = True
        self._emit_progress(
            f"embedding 迁移完成：{to_model} @ {new_col}（{migrated_total} 条，旧 collection {old_col} 保留备份）",
            pct=100.0, force=True)
        self._prune_backups()
        return {
            "status": "done", "job_id": job_id, "from_model": old_model, "to_model": to_model,
            "model": to_model, "collection": new_col, "old_collection": old_col,
            "dims": int(dims), "processed": migrated_total, "total": migrated_total,
            "upserted": upserted, "deleted": deleted, "old_count": old_count,
            "new_count": new_count, "backups": [old_col],
        }

    def _cleanup_target(self) -> None:
        if self._switched or not self._new_collection or not self._old_collection:
            return
        if self._new_collection == self._old_collection:
            return
        try:
            st = self.runtime.state(force=True)
            active = str((st.get("embedding") or {}).get("collection") or "")
            if active and active == self._new_collection:
                return
            if self.gateway.collection_exists(self._new_collection):
                self.gateway.delete_collection(self._new_collection)
        except Exception:
            logger.warning("cleanup half-built collection failed: %s", self._new_collection,
                           exc_info=True)

    def _prune_backups(self) -> None:
        keep_days = env_backup_keep_days()
        try:
            st = self.runtime.state(force=True)
            mig = st.get("migration") or {}
            active = str((st.get("embedding") or {}).get("collection") or "")
            now_ts = time.time()
            remaining: list[dict[str, Any]] = []
            changed = False
            for entry in list(mig.get("backups") or []):
                if not isinstance(entry, dict):
                    changed = True
                    continue
                coll = str(entry.get("collection") or "")
                retired = str(entry.get("retired_at") or "")
                expired = False
                if keep_days >= 0 and retired:
                    try:
                        from datetime import datetime as _dt
                        age_days = (now_ts - _dt.fromisoformat(retired).timestamp()) / 86400.0
                        expired = age_days >= keep_days
                    except Exception:
                        expired = False
                if expired and coll and coll != active:
                    try:
                        if self.gateway.collection_exists(coll):
                            self.gateway.delete_collection(coll)
                        changed = True
                        logger.info("pruned expired embedding backup collection: %s", coll)
                        continue
                    except Exception:
                        logger.warning("prune backup collection failed: %s", coll, exc_info=True)
                remaining.append(entry)
            if changed:
                def _mut(s: dict[str, Any]) -> dict[str, Any]:
                    m = s.setdefault("migration", {})
                    if str(m.get("job_id") or "") == self.job_id:
                        m["backups"] = remaining
                    return s

                self.runtime.update(_mut)
        except Exception:
            logger.debug("prune backups failed", exc_info=True)


# ---------------------------------------------------------------------------
# Job handler
# ---------------------------------------------------------------------------

def run_migration_job(spec: Any, progress: Callable[[str], None] | None = None) -> dict:
    """job handler（kind=llm.embedding_migrate）：在 worker 进程执行。"""
    from src.config.settings import load_settings
    from src.llm.runtime import configure_runtime_safe, get_default_runtime
    from src.llm.write_gate import write_gate_for_runtime

    settings = load_settings()
    rt = get_default_runtime() or configure_runtime_safe(settings)
    if rt is None:
        raise RuntimeError("llm runtime state unavailable in worker")
    payload = dict(getattr(spec, "payload", None) or {})
    job_id = str(getattr(spec, "job_id", "") or "")
    st = rt.state(force=True)
    mig = dict(st.get("migration") or {})
    if job_id and str(mig.get("job_id") or "") != job_id:
        return {"skipped": True, "reason": "migration_not_current", "job_id": job_id}
    if str(mig.get("status") or "") == "cancelled":
        return {"cancelled": True, "skipped": True, "job_id": job_id}
    if str(mig.get("status") or "") == "done":
        emb = st.get("embedding") or {}
        return {"status": "done", "already_done": True, "job_id": job_id,
                "model": emb.get("model") or "", "collection": emb.get("collection") or ""}

    host, port = ensure_qdrant_server_mode(settings)
    to_model = str(payload.get("to_model") or mig.get("to_model") or "")
    dims = int(payload.get("dims") or mig.get("dims")
               or getattr(getattr(getattr(settings, "memory", None), "vector_store", None),
                          "embedding_model_dims", 0) or 0)
    llm = getattr(settings, "llm", None)
    try:
        embed_fn = build_default_embedder(llm, to_model, dims)
    except Exception as exc:
        now = _now_iso()

        def _fail_no_embedder(s: dict[str, Any]) -> dict[str, Any]:
            m = s.setdefault("migration", {})
            if job_id and str(m.get("job_id") or "") != job_id:
                return s
            m.update({
                "status": "failed", "phase": "failed",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "finished_at": now, "updated_at": now,
            })
            return s

        with contextlib.suppress(Exception):
            rt.update(_fail_no_embedder)
        raise
    gateway = QdrantGateway(host, port, timeout=float(_env_int("EMBEDDING_MIGRATE_HTTP_TIMEOUT_S", 60)))
    gate = write_gate_for_runtime(rt, settings)
    try:
        migrator = EmbeddingMigrator(
            rt, settings, gateway, embed_fn=embed_fn, gate=gate, job_id=job_id,
            payload=payload, progress_cb=progress)
        return migrator.run()
    finally:
        gateway.close()
