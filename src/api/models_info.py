"""轻量只读：当前正在使用的模型信息（页面顶栏角标用，2026-12-17）。

- 仅要求登录（任意角色 JWT），**不是**管理员接口；只返回非敏感展示字段；
- 数据源与真实调用同源：RuntimeManager（runtime state）；runtime 不可用时回退 `.env` pinned；
- 不返回 key / 审计历史 / 探针 / 黑名单等管理信息；
- 前端不直接拿后端 JWT 调这里：由 Chainlit 同源代理路由 `/model-info` 携带用户 token 转发。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from src.api.deps import get_app, get_current_user

logger = logging.getLogger("tms.api.models_info")

router = APIRouter(prefix="/models", tags=["models"])


class CurrentModelOut(BaseModel):
    chat_model: str = ""
    embedding_model: str = ""
    updated_at: str = ""
    source: str = ""


@router.get("/current", response_model=CurrentModelOut)
def current_model(uid: str = Depends(get_current_user)) -> CurrentModelOut:
    """当前生效聊天/embedding 模型（登录可见；无敏感字段）。"""
    app = get_app()
    rt = app.get("llm_runtime")
    s = app.get("settings")
    chat = ""
    emb = ""
    updated_at = ""
    source = ""
    if rt is not None:
        try:
            st = rt.state()
            chat = str(rt.active_chat_model() or "")
            emb = str(rt.active_embedding_model() or "")
            c = st.get("chat") or {}
            updated_at = str(c.get("updated_at") or "")
            source = str(c.get("source") or "")
        except Exception:
            logger.warning("current model read failed; fallback to pinned", exc_info=True)
    if not chat or not emb:
        llm = getattr(s, "llm", None)
        if llm is not None:
            chat = chat or str(getattr(llm, "model", "") or "")
            emb = emb or str(getattr(llm, "embedding_model", "") or "")
            if not source and chat:
                source = "pinned"
    return CurrentModelOut(chat_model=chat, embedding_model=emb,
                           updated_at=updated_at, source=source)
