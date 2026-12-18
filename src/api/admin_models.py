"""模型管理 REST（管理员专用；2026-12-17 管理面）。

端点（全部要求 JWT Bearer 且具备 model.admin 权限，fail-closed 403；详见 docs/升级文档.md）：
- `GET  /admin/models/status`
- `GET  /admin/models/candidates?kind=chat|embedding&refresh=false`
- `POST /admin/models/chat/upgrade`      `{ "model": "可选" }`    秒级热切换
- `POST /admin/models/chat/rollback`                               切回上一版（过探针）
- `POST /admin/models/embedding/upgrade` `{ "model": "可选" }`    后台蓝绿迁移入队（202 -> job_id）
- `GET  /admin/models/migration`                                   embedding 迁移快照
- `POST /admin/models/migration/cancel`                           协作式取消

注意：
- 角色每次从 users 表实时读取（不信任 JWT/前端传值）；
- 路由函数定义为同步 `def`，由 FastAPI 放进线程池执行，避免探针/网络调用阻塞事件循环；
- 审计 actor = 当前管理员 username，source = `rest`。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from src.api.deps import get_app, get_current_user
from src.llm.model_service import ModelService, ModelServiceError

logger = logging.getLogger("tms.api.admin_models")

router = APIRouter(prefix="/admin/models", tags=["admin-models"])


class UpgradeBody(BaseModel):
    model: str | None = None


async def require_admin_user(uid: str = Depends(get_current_user)) -> dict:
    """fail-closed 管理员校验：从 users 表读 role/permissions，检查 model.admin 权限点。"""
    from src.auth.permissions import PERM_MODEL_ADMIN, can

    users = get_app().get("users")
    row = None
    try:
        if users is not None:
            row = await users.get_by_id(uid)
    except Exception:
        logger.warning("admin role lookup failed uid=%s", str(uid)[:8], exc_info=True)
        row = None
    if not row or not can(str(row.get("role") or ""), row.get("permissions"), PERM_MODEL_ADMIN):
        raise HTTPException(status_code=403, detail="需要模型管理权限（model.admin）")
    return row


def _actor(row: dict) -> str:
    return str(row.get("username") or row.get("id") or "")


def _service() -> ModelService:
    app = get_app()
    rt = app.get("llm_runtime")
    if rt is None:
        raise HTTPException(
            status_code=503,
            detail="模型运行时状态不可用（启动时存储不可达或未初始化，详见服务端日志）")
    s = app.get("settings")
    llm = getattr(s, "llm", None) or rt.llm
    return ModelService(rt, llm, settings=s)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ModelServiceError as exc:
        logger.warning("admin model op error code=%s status=%s", exc.code, exc.http_status)
        raise HTTPException(status_code=exc.http_status, detail=exc.message) from exc


@router.get("/status")
def status(admin: dict = Depends(require_admin_user)) -> dict:
    """当前聊天/embedding 模型、pinned 值、迁移快照与审计历史。"""
    return _call(_service().status)


@router.get("/candidates")
def candidates(kind: str = Query("chat"), refresh: bool = Query(False),
               admin: dict = Depends(require_admin_user)) -> dict:
    """策略候选 + 顶部候选探针结果（TTL 缓存；refresh=true 强制重探）。"""
    return _call(_service().candidates, kind, refresh=refresh)


@router.post("/chat/upgrade")
def chat_upgrade(body: UpgradeBody | None = None,
                 admin: dict = Depends(require_admin_user)) -> dict:
    """升级聊天模型（默认策略推荐最新；可指定 model；探针通过后热切换）。"""
    target = body.model if body is not None else None
    return _call(_service().upgrade_chat, target, actor=_actor(admin), source="rest")


@router.post("/chat/rollback")
def chat_rollback(admin: dict = Depends(require_admin_user)) -> dict:
    """按审计历史切回上一个聊天模型（需重新探针通过）。"""
    return _call(_service().rollback_chat, actor=_actor(admin), source="rest")


@router.post("/embedding/upgrade", status_code=202)
def embedding_upgrade(body: UpgradeBody | None = None,
                      admin: dict = Depends(require_admin_user)) -> dict:
    """embedding 升级：入队后台蓝绿迁移任务（仅 QDRANT_MODE=server），立即返回 202 + job_id。"""
    target = body.model if body is not None else None
    return _call(_service().upgrade_embedding, target, actor=_actor(admin), source="rest")


@router.get("/migration")
def migration(admin: dict = Depends(require_admin_user)) -> dict:
    """embedding 迁移快照（与 /status 同源）。"""
    st = _call(_service().status)
    return {
        "version": st.get("version"),
        "embedding": st.get("embedding"),
        "migration": st.get("migration"),
    }


@router.post("/migration/cancel")
def migration_cancel(admin: dict = Depends(require_admin_user)) -> dict:
    """协作式取消 embedding 迁移（无进行中任务返回 cancelled=false）。"""
    return _call(_service().cancel_embedding_upgrade, actor=_actor(admin), source="rest")
