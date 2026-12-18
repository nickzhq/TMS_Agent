"""FastAPI Agent backend (P8 front/back split): runs the LangGraph estimate flow behind REST + WS.

Topology: this is the Agent BACKEND process. The Chainlit frontend (src/web) drives an inquiry
over WebSocket (/ws/{thread_id}) and reads the history list over REST (/sessions). Business
logic stays in src/graph + src/agents; this layer is generic glue (no business rules) -> committed.

App-level singletons (settings/llm/checkpointer/sessions/amap/memory) are built once in the
lifespan and shared across all connections — mirroring the Chainlit _app_deps atomic-publish
pattern (a mid-init failure must never leave a half-filled dict). The registry lives in
src/api/deps.py so routers can reach it without importing this module (avoids a circular import).

Run: uvicorn src.api.app:app --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.config.settings import Settings, load_settings
from src.llm.openai_compat import OpenAICompatClient
from src.tools.amap import AmapMCPClient
from src.persistence.checkpointer import async_sqlite_checkpointer
from src.persistence.sessions_db import build_sessions
from src.auth.store import build_user_store
from src.api.deps import publish, clear_app, get_app
from src.api.auth_router import router as auth_router
from src.api.sessions import router as sessions_router
from src.api.ws import router as ws_router
from src.api.bill_files import router as bill_files_router
from src.api.wt_files import router as wt_files_router
from src.api.admin_models import router as admin_models_router
from src.api.models_info import router as models_info_router

logger = logging.getLogger("tms.api")

_SETTINGS: Settings | None = None


def _settings() -> Settings:
    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = load_settings()
    return _SETTINGS


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """Build the app-level singletons once; release async resources on shutdown.

    persistence.provider selects the backend for the checkpointer + sessions + auth store:
      - sqlite   -> AsyncSqliteSaver + SessionsDB + UserStore (files under data/; dev/tests)
      - postgres -> ONE shared psycopg pool -> AsyncPostgresSaver + PostgresSessionsDB + PostgresUserStore
    The graph runs via ainvoke/astream -> needs the ASYNC checkpointer. Postgres deps are imported
    lazily, so a sqlite-only environment needs neither psycopg nor a running Postgres.
    """
    s = _settings()
    stack = contextlib.AsyncExitStack()
    provider = (s.persistence.provider or "sqlite").lower()

    pool = None
    if provider == "postgres":
        from src.persistence.pg_pool import pg_pool
        from src.persistence.checkpointer import async_postgres_checkpointer
        if not s.postgres.dsn:
            raise RuntimeError("persistence.provider=postgres requires postgres.dsn (set POSTGRES_DSN in .env)")
        pool = await stack.enter_async_context(pg_pool(s.postgres.dsn, s.postgres.pool_min, s.postgres.pool_max))
        checkpointer = await stack.enter_async_context(async_postgres_checkpointer(pool))
    else:
        checkpointer = await stack.enter_async_context(async_sqlite_checkpointer(s.persistence.checkpointer_path))

    sessions = build_sessions(s.persistence, pool)
    users = build_user_store(s.persistence, s.auth, pool)
    await sessions.init()
    await users.init()

    # LLM runtime state (2026-12-17): 热切换/多进程刷新的单一事实源；不可用时 fail-soft 用 .env 固定模型
    runtime_manager = None
    try:
        from src.llm.runtime import clear_default_runtime, configure_runtime

        clear_default_runtime()            # 清掉同进程上一次 lifespan 的残留
        runtime_manager = configure_runtime(s)
        logger.info("llm runtime ready: chat=%s embedding=%s",
                    runtime_manager.active_chat_model(),
                    runtime_manager.active_embedding_model())
    except Exception as exc:
        runtime_manager = None
        logger.warning("llm runtime store unavailable (%s); using pinned model from .env",
                       type(exc).__name__)

    # 启动选型（聊天模型；fail-soft + 超时保护，不阻塞启动太久；不在此处做 embedding 迁移）
    if runtime_manager is not None:
        import threading

        _cancel_startup = threading.Event()
        try:
            from src.llm.model_service import ModelService

            _startup_timeout = float(os.getenv("LLM_STARTUP_TIMEOUT_S", "20") or 20)
            _svc = ModelService(runtime_manager, s.llm, settings=s)
            outcome = await asyncio.wait_for(
                asyncio.to_thread(_svc.startup_chat, cancel_event=_cancel_startup),
                timeout=max(1.0, _startup_timeout))
            logger.info("startup chat selection: action=%s model=%s",
                        outcome.get("action"), outcome.get("model"))
        except asyncio.TimeoutError:
            _cancel_startup.set()      # 超时后线程即使返回也不再写 runtime
            logger.warning("startup chat selection timed out; keep current/pinned model")
        except Exception as exc:
            _cancel_startup.set()
            logger.warning("startup chat selection failed (%s); keep current/pinned model",
                           type(exc).__name__)

    built = {
        "settings": s,
        "llm": OpenAICompatClient(s.llm, runtime=runtime_manager),
        "llm_runtime": runtime_manager,
        "sessions": sessions,
        "users": users,
        "amap": AmapMCPClient(s.amap.api_key) if s.amap.api_key else None,
        "checkpointer": checkpointer,
        "stack": stack,
    }
    publish(built)              # atomic publish (only after every dep is ready)

    # 启动 embedding 检查（后台线程：不阻塞启动；正常新版只提示不切；旧模型确认 404 才 degraded +
    # 自动入队 rescue 迁移。迁移本身永远在 job worker 跑，这里不同步迁移。
    if runtime_manager is not None:
        import threading as _threading

        if str(os.getenv("EMBEDDING_MODEL_DYNAMIC", "true") or "").strip().lower() not in (
                "0", "false", "no", "off"):
            def _startup_embedding_check() -> None:
                try:
                    from src.llm.model_service import ModelService

                    out = ModelService(runtime_manager, s.llm, settings=s).startup_embedding()
                    logger.info("startup embedding check: action=%s model=%s",
                                out.get("action"), out.get("model"))
                except Exception as exc:
                    logger.warning("startup embedding check failed (%s)", type(exc).__name__)

            _threading.Thread(target=_startup_embedding_check,
                              name="startup-embedding-check", daemon=True).start()
    if not s.auth.jwt_secret:
        logger.warning("AUTH_JWT_SECRET is not set; /auth/login and protected routes will reject until configured")
    logger.info("backend startup: deps ready (provider=%s: llm + checkpointer + sessions + users)", provider)
    try:
        yield
    finally:
        await stack.aclose()
        clear_app()
        try:
            from src.llm.runtime import clear_default_runtime

            clear_default_runtime()
        except Exception:
            pass
        logger.info("backend shutdown: deps released")


def create_app() -> FastAPI:
    s = _settings()
    app = FastAPI(title="TMS Agent API", version="0.8.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.api.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(auth_router)
    app.include_router(sessions_router)
    app.include_router(ws_router)
    app.include_router(bill_files_router)
    app.include_router(wt_files_router)
    app.include_router(admin_models_router)
    app.include_router(models_info_router)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "deps": sorted(k for k in get_app() if k != "stack")}

    return app


app = create_app()


if __name__ == "__main__":
    # Backend entry point: run via `python -m src.api.app` (NOT `uvicorn src.api.app:app`).
    # On Windows, uvicorn's own loop factory (uvicorn.loops.asyncio.asyncio_loop_factory) returns
    # ProactorEventLoop, which psycopg async REJECTS ("Psycopg cannot use the 'ProactorEventLoop'"),
    # and it ignores set_event_loop_policy. So we drive the server ourselves with an explicit
    # SelectorEventLoop factory (Python 3.12+ asyncio.run(loop_factory=...)). amap's npx subprocess
    # is unaffected: geocode._amap_geocode creates its own ProactorEventLoop in a worker thread.
    import uvicorn
    _s = _settings()
    # WS 心跳：出账是**分钟级**长任务（取数 + 上百张凭证 PDF）。现在重活已搬出进程（子进程/未来的
    # 队列 worker），事件循环本身不再被 GIL 抢占；ping 间隔放宽到 60s、超时 180s，避免偶发卡顿
    # 把长任务连接掐掉（前端报 ConnectionClosedError、任务却还在后台跑完）。
    _ws_ping = {"ws_ping_interval": 60.0, "ws_ping_timeout": 180.0}
    if sys.platform == "win32":
        _server = uvicorn.Server(uvicorn.Config(app, host=_s.api.host, port=_s.api.port, **_ws_ping))
        asyncio.run(_server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        uvicorn.run(app, host=_s.api.host, port=_s.api.port, **_ws_ping)
