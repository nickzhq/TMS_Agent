"""Chainlit frontend (P8 front/back split): a thin UI over the FastAPI Agent backend.

It no longer runs the graph in-process. Instead it: logs into the backend (real auth, replacing
the P7 mock), opens ONE authenticated WebSocket per chat, and renders what the backend streams —
interrupts become Chainlit Ask*/AskAction (parsed back via web/hitl.py), synthesis becomes Markdown
(web/render.py). The left history sidebar reads the backend's /sessions REST via HttpSessionsDataLayer.

The graph state / checkpointer / mem0 / DB all live in the BACKEND now; thread_id is Chainlit's own
(opaque UUID) and is the shared key across the WS, the checkpointer and the sessions store.

Run the backend first (uvicorn src.api.app:app), then: chainlit run src/web/chainlit_app.py
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import sys
from pathlib import Path

# Ensure the project root is importable when launched via `chainlit run src/web/chainlit_app.py`.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import chainlit as cl
import httpx
from fastapi import HTTPException, Request

from src.bill.upload_store import UploadError, cleanup_expired, stage_upload
from src.config.settings import load_settings
from src.web.backend_client import (
    BackendWS, SessionsREST, bind_thread_token, cache_token, cached_token, login,
)
from src.web.hitl import (
    classify_interrupt, parse_mileage, parse_params_edit, candidate_label, fmt_params,
    parse_bill_period_edit, fmt_bill_view, parse_bill_run_pick, parse_bill_shipper_pick,
    looks_like_detail_question,
    parse_bill_import_pick, parse_bill_import_confirm, parse_bill_import_fix,
    PARAMS, DESTINATION, AMBIGUITY, MILEAGE, FOLLOWUP, BILL_PERIOD, BILL_CLOSE_CONFIRM,
    BILL_RUN_PICK, BILL_SHIPPER_PICK, PROFIT_RANGE, PROFIT_FORECAST, parse_forecast_edit,
    BILL_IMPORT_PICK, BILL_IMPORT_FIX, BILL_IMPORT_CONFIRM,
    WT_PERIOD, WT_CONFIRM, fmt_wt_view, parse_wt_period_edit, parse_wt_confirm_answer,
    INVOICE_CONFIRM, parse_invoice_confirm,
    WT_CLOSE_CONFIRM, parse_wt_close_answer,
    WT_CLOSE_PROMPT, parse_wt_close_prompt,
)
from src.web.render import render_synthesis
from src.web.http_data_layer import HttpSessionsDataLayer

logger = logging.getLogger("tms.web")
_SETTINGS = load_settings()
_ASK_TIMEOUT = 1800   # seconds to wait for a HITL reply (looking up mileage on the phone takes a while)


# ---- model-info same-origin proxy (top-right badge; logged-in users only) ----
# The browser JS cannot hold the backend JWT (it lives in Chainlit's server-side session/cookie).
# Chainlit 2.12 has no public @cl.custom_route API, so we insert one GET route directly into
# chainlit.server.app BEFORE its catch-all UI route. Auth = Chainlit JWT cookie (login required),
# then the Chainlit server calls backend GET /models/current with that user's cached backend token.

def _model_info_path() -> str:
    try:
        from chainlit.config import config as _cl_config
        root = str(getattr(getattr(_cl_config, "run", None), "root_path", "") or "").rstrip("/")
    except Exception:
        root = ""
    return f"{root}/model-info"


async def _model_info_endpoint(request: Request) -> dict:
    """Signed-in users only: proxy backend current model (whitelisted non-sensitive fields)."""
    from chainlit.auth import decode_jwt, get_token_from_cookies

    token = get_token_from_cookies(request.cookies) or ""
    if not token:
        auth_hdr = request.headers.get("authorization", "") if request.headers else ""
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        user = decode_jwt(token)
    except Exception:
        raise HTTPException(status_code=401, detail="unauthorized")
    uid = str(getattr(user, "identifier", "") or "")
    md = getattr(user, "metadata", None)
    backend_token = str((md or {}).get("token") or "") if isinstance(md, dict) else ""
    backend_token = backend_token or cached_token(uid)
    if not uid or not backend_token:
        raise HTTPException(status_code=401, detail="unauthorized")
    base = str(_SETTINGS.backend.base_url or "").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(f"{base}/models/current",
                                    headers={"Authorization": f"Bearer {backend_token}"})
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail="model info unavailable")
        data = resp.json() or {}
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("model-info proxy failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="model info unavailable")
    return {
        "chat_model": str(data.get("chat_model") or ""),
        "embedding_model": str(data.get("embedding_model") or ""),
        "updated_at": str(data.get("updated_at") or ""),
        "source": str(data.get("source") or ""),
    }


def _register_model_info_route() -> None:
    """Insert /model-info before Chainlit's catch-all route (idempotent).

    Chainlit loads this module after chainlit.server.app is built; routes appended after the
    catch-all `/{full_path:path}` would never be reached. We insert our APIRoute right before the
    included router group so GET /model-info resolves before the SPA fallback.
    """
    try:
        from fastapi.routing import APIRoute
        from chainlit.server import app as cl_server_app

        path = _model_info_path()
        routes = cl_server_app.router.routes
        if any(getattr(r, "path", None) == path for r in routes):
            return
        route = APIRoute(path, endpoint=_model_info_endpoint, methods=["GET"],
                         include_in_schema=False)
        idx = len(routes)
        for i, r in enumerate(routes):
            if type(r).__name__ == "_IncludedRouter" or getattr(r, "path", None) == "/{full_path:path}":
                idx = i
                break
        routes.insert(idx, route)
        logger.info("registered frontend model-info route: %s", path)
    except Exception:
        logger.warning("register model-info route failed", exc_info=True)


_register_model_info_route()


# ---- auth + data layer ----

@cl.password_auth_callback
def password_auth_callback(username: str, password: str):
    """Real auth (P8): forward credentials to the backend /auth/login. On success, stash the backend
    JWT + uid in the Chainlit user's metadata (the WS/REST clients present it). None -> login fails.
    Chainlit still signs its own session cookie with CHAINLIT_AUTH_SECRET (two tokens, see plan)."""
    res = login(_SETTINGS.backend.base_url, username, password)
    if not res:
        return None
    # Stash the backend JWT by uid: Chainlit rebuilds the user via data_layer.get_user(identifier) on
    # later requests (dropping metadata) and caches the data layer as a singleton, so the token must
    # be resolvable by identifier — not captured once. See backend_client._TOKEN_CACHE.
    cache_token(res["uid"], res["access_token"])
    return cl.User(identifier=res["uid"], display_name=res.get("username") or res["uid"],
                   metadata={"token": res["access_token"]})


@cl.data_layer
def _data_layer():
    """Chainlit builds the data layer ONCE (a cached singleton), lazily — often during login auth,
    before any session context exists. So it must NOT capture a token here: HttpSessionsDataLayer
    resolves the backend token per call (current context user's metadata, else the login-time cache
    by identifier). create_user/get_user are local no-ops that need no token."""
    return HttpSessionsDataLayer(_SETTINGS.backend.base_url)


def _token() -> str:
    """The logged-in user's backend JWT (resolved by uid). NOTE: the user hangs off the SESSION
    (cl.context.session.user) — ChainlitContext has NO .user attribute, so cl.context.user raises
    AttributeError (this was masked by the old latest-token fallback). Fails CLOSED ('' -> the backend
    returns 401), never borrowing another user's token."""
    try:
        user = getattr(cl.context.session, "user", None)
        if user is not None:
            return (user.metadata or {}).get("token", "") or cached_token(user.identifier)
    except Exception:
        pass
    return ""


def _uid() -> str:
    """The logged-in user's backend uid (= Chainlit user identifier). '' outside a session."""
    try:
        user = getattr(getattr(cl.context, "session", None), "user", None)
        return str(getattr(user, "identifier", "") or "")
    except Exception:
        return ""


async def _open_ws() -> BackendWS | None:
    """Open this chat's authenticated WS to the backend (thread_id = Chainlit's own). None on failure.

    Also binds thread_id -> token HERE (the session context is available), so the context-less
    data-layer thread/step calls can later resolve the right user's token by thread_id."""
    thread_id = getattr(getattr(cl.context, "session", None), "thread_id", None) or "anon"
    token = _token()
    bind_thread_token(thread_id, token)
    try:
        ws = await BackendWS(_SETTINGS.backend.ws_url, thread_id, token).__aenter__()
    except Exception as exc:
        logger.warning("backend WS connect failed: %s", type(exc).__name__)
        return None
    cl.user_session.set("ws", ws)
    cl.user_session.set("thread_id", thread_id)
    return ws


def _bind_thread_token_now() -> None:
    """Bind thread_id -> token synchronously at chat start/resume (no network hop).

    The data layer resolves tokens by thread_id; binding before the first persisted step avoids a
    first-call 401 race (previously happened implicitly inside _open_ws, which is now lazy).
    """
    tid = getattr(getattr(cl.context, "session", None), "thread_id", None)
    if tid:
        bind_thread_token(tid, _token())


_GREET_TIMEOUT = 5.0   # seconds to wait for the backend greeting frame (best-effort only)


async def _connect_ws() -> BackendWS | None:
    """Open this chat's backend WS (lazy, once). The greeting frame is read separately."""
    return await _open_ws()


async def _ensure_ws() -> BackendWS | None:
    """This chat's backend WS, connected lazily on first need (welcome never waits for it)."""
    task = cl.user_session.get("ws_task")
    if task is None:
        task = asyncio.create_task(_connect_ws())
        cl.user_session.set("ws_task", task)
    try:
        ws = await task
    except Exception:
        logger.warning("backend connect failed", exc_info=True)
        ws = None
    if ws is None:
        cl.user_session.set("ws_task", None)   # allow a later retry (backend may come back up)
    return ws


async def _close_ws() -> None:
    """Drop the current backend WS + connect task (the next query reconnects to the same thread).

    Called when the socket is found dead (_pump recv / send_query failure) and at chat end: leaving
    a dead connection cached in user_session would make every later message fail until reload.
    """
    task = cl.user_session.get("ws_task")
    if task is not None and not task.done():
        task.cancel()
    cl.user_session.set("ws_task", None)
    ws = cl.user_session.get("ws")
    cl.user_session.set("ws", None)
    if ws is not None:
        try:
            await ws.__aexit__(None, None, None)
        except Exception:
            pass


async def _greet_note_async() -> None:
    """Read the backend greeting frame (mem0 recall note) and append it as a small message.

    Best-effort and off the critical path: the welcome is already on screen. As soon as the user
    speaks, _run_query cancels this reader BEFORE _pump starts reading (websockets allows only ONE
    concurrent recv()); an unread greeting frame stays queued and _pump ignores it as unknown type.
    The note is shown ONLY while the chat is still empty (user_started/busy -> dropped).
    """
    try:
        task = cl.user_session.get("ws_task")
        if task is None:
            task = asyncio.create_task(_connect_ws())
            cl.user_session.set("ws_task", task)
        # shield: being cancelled by _take_over_ws_reader must NOT cancel the shared connect task
        ws = await asyncio.shield(task)
        if ws is None or cl.user_session.get("user_started") or cl.user_session.get("busy"):
            return
        try:
            greet = await asyncio.wait_for(ws.recv(), timeout=_GREET_TIMEOUT)
        except Exception:
            logger.warning("greeting recv failed", exc_info=True)
            return
        note = greet.get("text", "") if isinstance(greet, dict) and greet.get("type") == "greeting" else ""
        note = str(note or "").strip()
        if not note:
            return
        if cl.user_session.get("user_started") or cl.user_session.get("busy"):
            return
        await cl.Message(content=note).send()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("greet note failed", exc_info=True)


async def _take_over_ws_reader() -> None:
    """Stop the background greeting reader so _pump can own the socket's recv() (single reader)."""
    task = cl.user_session.get("note_task")
    cl.user_session.set("note_task", None)
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


def _unlink_chainlit_upload(path: Path) -> None:
    """Delete Chainlit's own temporary copy of an upload, ONLY if it sits under FILES_DIRECTORY.

    The private staged copy lives under data/bill_upload/; Chainlit's .files/<session>/<uuid>.xlsx
    copy is only kept during the current turn (so the message bubble can still open it) and removed
    when the turn ends (2026-12-16 security contract).
    """
    try:
        from chainlit.config import FILES_DIRECTORY
        root = Path(FILES_DIRECTORY).resolve()
        p = path.resolve()
        if p.is_file() and p.is_relative_to(root):
            p.unlink()
    except Exception:
        pass


async def _stage_uploads(message) -> tuple[list[dict], list[Path]]:
    """Move uploaded attachments into the private staging store; return opaque refs for the backend.

    Chainlit stores uploads as .files/<session>/<uuid>.<ext> and attaches them to `message.elements`.
    Each file is copied to data/bill_upload/<uid>/<thread_id>/<upload_id>/<original name> (original
    name kept for period/shipper detection). Only .xlsx is accepted; rejected files are reported
    here and never sent to the backend. The backend receives only {upload_id, name} and re-verifies
    ownership (uid + thread_id) against the store.

    Returns (refs, cleanup_paths): Chainlit's own copies are NOT deleted here — the caller deletes
    them in a finally block when the turn ends (keeps the attachment in the message bubble openable
    while the confirmation cards are up; rejected files are removed the same way).
    """
    els = [el for el in (getattr(message, "elements", None) or [])
           if getattr(el, "path", None) or getattr(el, "name", None)]
    if not els:
        return [], []
    uid = _uid()
    tid = str(getattr(getattr(cl.context, "session", None), "thread_id", None) or "")
    out: list[dict] = []
    cleanup: list[Path] = []
    for el in els:
        src = Path(str(getattr(el, "path", "") or ""))
        name = str(getattr(el, "name", "") or src.name or "账单.xlsx")
        cleanup.append(src)
        try:
            if not uid or not tid:
                raise UploadError("会话未就绪，请刷新页面后重试。")
            meta = await asyncio.to_thread(
                stage_upload, uid=uid, thread_id=tid, src_path=src, original_name=name)
            out.append({"upload_id": meta["upload_id"], "name": meta["name"]})
        except Exception as exc:
            logger.warning("upload rejected name=%s err=%s", name, type(exc).__name__)
            reason = str(exc) if isinstance(exc, UploadError) else "保存上传文件失败，请重试。"
            await cl.Message(content=f"上传的文件未接受（{name}）：{reason}").send()
    return out, cleanup


async def _create_thread_row(text: str) -> None:
    """Create the backend row on the FIRST real interaction (idempotent; never renames an old row).

    This is the ONLY place a chat row is born — besides the example buttons, which call
    _retitle_thread. Opening or refreshing a chat writes NOTHING: doing that used to leave a
    "新对话" entry on every refresh, which users read as "refresh creates a new chat"
    (reported 2026-10-22). Must run BEFORE any message step is persisted, otherwise Chainlit's
    step writes race the row creation and get dropped (the assistant reply vanished, observed).
    """
    try:
        tid = getattr(getattr(cl.context, "session", None), "thread_id", None)
        token = _token()
        if tid and token:
            await SessionsREST(_SETTINGS.backend.base_url, token).ensure(
                tid, title=(text or "")[:24])
    except Exception:
        logger.warning("create thread row failed", exc_info=True)


# ---- lifecycle ----

# ---- welcome / examples ----
# One single source of truth for the user-facing examples: the welcome table, the clickable
# Starter buttons and the 「帮助」 reply are all rendered from _EXAMPLES, so they can never drift.
# (scene, what you can say, what you get)
_EXAMPLES: list[tuple[str, str, str]] = [
    ("线路报价", "天津港到汉沽的运费，进口，单拖",
     "三价对比（协议价 / 历史成交价 / 理论报价）+ 建议报价区间 + 历史成交明细"),
    ("查账期与封账状态", "查一下账期和封账状态",
     "各账期的出账次数、账单总额、箱数与封账状态；说出账期还能看逐份出账记录（含出账编号），照着挑一份封账（首次各 10 条，说「加载更多」继续，每次 20 条）"),
    ("追一笔费用怎么算的", "查一下箱号 XXXX1234567 的提箱费怎么算的",
     "逐期逐笔（台账）+ 原始费用行（业务库，能看「3 天 × 1,200.00」这种计算过程）"),
    ("出账", "出 2026-10 的账单",
     "先确认账期与货主 → 生成账单三件套（中途显示进度）→ 账单摘要"),
    ("封账", "把 2026-10 那份账单封成 2026-10 的应收",
     "说了「第几份」或出账编号就直接确认那一份，没说清才列候选让你选 → 确认归属期 → 写封账记录"),
    ("下载账单", "下载 202612 的账单",
     "只给你点名的那一份（默认是该期生效封账账单）；多份会先让你选，可一次说多期或多份；说「税率表」/「三件套」还能拿对应文件"),
    ("改封账", "把 2026-10 那份改成 2026-09 的应收",
     "提示受影响账期，并告知下一期基线已指向这份账单"),
    ("利润分析", "生成 2026 年 1 月的利润分析",
     "Excel（桌面「利润分析_AI生成」）：总览 + 每月六节（每趟利润 / 货主贡献 / 公里分档 / 盈亏平衡）；超过 2 个月只给文件路径"),
    ("盈利预测", "预测 2026 年 10 月要跑多少趟、配多少司机和车",
     "A 规则法 + B 趋势季节法，各给保守 / 中性 / 乐观三档：平衡趟数、司机、车辆、差距与预计盈亏（回看 24 个月，含税 9%）"),
    ("财务利润表", "生成 2026 年 2 月的利润表",
     "按公司财务模板生成 Excel（桌面「利润表_AI生成」）：只填箱量 / 公里 / 桥票 / 油费 / 租车 / 营业收入 6 个字段，其余留空"),
    ("对账单", "生成 2026 年 11 月的对账单",
     "按货主模板一票一行，按发票类型分四列（运输6% / 港荣6% / 国际0% / 运费0%）；自动核对收费清单 PDF，缺凭证标黄、算不出数标红；运费0%列留空由你出表后手工填"),
    ("发票税率", "2026 年 11 月还有哪些发票待确认",
     "查发票（按发票号 / 提单号 / 月份）、改税率、作废、手工登记；改税率前会让确认，且修改/作废/登记需财务或管理员权限"),
]

_WELCOME_HEAD = """你好，我是物流业务助手，能帮你做这几件事：**线路报价**、**月度账单**、**对账单**、**利润分析与盈利预测**、**财务利润表**；
结果里的术语或数字不懂，也可以直接问我（比如“P25 是什么”“平衡趟数怎么算”）。
下面每一行都是一句可以直接说的话——**点按钮会告诉你要提供什么**（不需要补充信息的会直接跑），或挑一句复制发给我、照着自己改。"""

_WELCOME_TAIL = """> 补充说明：
> - 报价里的**理论报价**需要你在手机高德「货车模式」查双路线里程与桥费给我（货车路线是收费接口，暂未接入）。
> - **出账**耗时较长（取数 + 生成上百张凭证），中途会显示进度；**封账**若同账期有多份账单，我会先列候选让你选，绝不默认取最新。
> - **利润分析**支持 2017 年起的历史月份；单月/多月都会生成 Excel 到桌面；超过 2 个月时页面只给文件路径。
> - **盈利预测**回看 24 个月，固定成本/工资/效率默认用均值，确认卡里可改（也可手工填写）。
> - **财务利润表**按公司模板生成，只填 6 个可统计字段（箱量 / 公里 / 桥票 / 油费 / 租车 / 营业收入），其余留空；
>   单月只填该月，不会带出其他月份；箱量与营业收入单元格会显示口径提示。
> - **对账单**按货主自己的版式（一票一行 + 四个发票桶），与月度账单（宽表）是两套东西；
>   应收运费 = 明细金额 − 直收金额；「运费0%票」列恒为 0，出表后由你手工把免税部分从运输6% 移过去。
> - **发票税率**可以直接对话维护：查询 / 待确认清单任何人可看；改税率、作废、登记需要财务或管理员，
>   改之前会先让你看一眼当前记录再确认。
>
> 忘了怎么说？直接发「帮助」或「示例」就行。
>
> **一个对话办一件事**：报价、账单（出账 / 查账 / 封账）、利润分析建议分开对话——上下文不同，混在一起历史列表会乱；若上一条还没处理完就改说别的，那条会被放弃。"""

# NOTE on clickable starters: Chainlit only renders @cl.set_starters while the thread is EMPTY.
# on_chat_start sends the welcome message immediately, so starters get disabled and unmounted within
# ~1-3s -> the user can never click them (verified in the browser). Message-level cl.Action buttons
# have no such limitation, so the clickable examples live ON the welcome message instead.
#
# Only the examples that can really run end-to-end are clickable: the billing-generate one would write
# a ledger row, and the box-trace one needs the user's own box number (XXXX1234567 is a placeholder),
# so those two stay copy-only to avoid a stray click producing a real invoice or an empty lookup.
_CLICKABLE = (0, 1, 6)   # indexes into _EXAMPLES: 线路报价 / 查账期 / 利润分析（只读）

# 2026-12-11 用户反馈：按钮名是「场景名」，用户当它是功能入口，点完却被直接跑了一条写死的示例
# （天津港→汉沽），根本没机会输入自己的终点。需要用户补充信息的场景 → 按钮改成**引导入口**：
# 只告诉用户要提供什么，不替他跑示例；不需要补充信息的场景（查账期）仍然直接跑。
_GUIDE: dict[str, str] = {
    "线路报价": "请告诉我**终点**（起点固定为天津港太平洋国际集装箱码头），例如：\n\n"
              "「天津港到汉沽的运费，进口，单拖」\n\n"
              "可以照这句改终点和进出口方向再发给我。",
    "利润分析": "请告诉我要分析**哪个月**（或哪几个月），例如：\n\n"
              "「生成 2026 年 1 月的利润分析」",
}

# Short help phrases -> reply locally with the example table (no backend / LLM round-trip).
_HELP_HINTS = ("帮助", "怎么用", "能做什么", "会做什么", "有什么功能", "有哪些功能",
               "示例", "例子", "help")


def _examples_md() -> str:
    """Example table (scene | what to say | what you get)."""
    lines = ["| 我想… | 你可以这样说 | 你会得到 |", "| --- | --- | --- |"]
    for scene, say, got in _EXAMPLES:
        lines.append(f"| {scene} | 「{say}」 | {got} |")
    return "\n".join(lines)


def _welcome_md() -> str:
    return _WELCOME_HEAD + "\n\n" + _examples_md() + "\n\n" + _WELCOME_TAIL


# 首屏欢迎语（2026-12-16）：瘦身版 + 本地常量、零网络依赖。
# 原来的欢迎语在 on_chat_start 里要先连后端 WS、再等 greeting（后端 mem0 检索，冷启动可达数秒）
# 才发出去：这段时间界面看着已就绪，用户开始打字/发消息，迟到的欢迎消息一落地、空会话欢迎屏
# 切到消息视图，已输入内容就被冲掉（用户实测反馈）。现在：首屏立刻发这句短的；完整示例表与
# 补充说明留在「帮助」(_welcome_md)，记忆提示异步追加（用户已开口就丢弃）。
# 2026-12-18 补充：根因不止延迟——Chainlit 2.12 空会话欢迎屏（#welcome-screen）与有消息后的
# 底部输入框是**两个不同的 ChatInput 实例**（输入文本在组件本地 state），任何首条消息（欢迎语/
# 记忆提示）抵达都会切换视图并丢掉欢迎屏里已输入的草稿。改为前端 public/auto_scroll.js 的
# 「欢迎语前置门」：欢迎语未到前隐藏 #welcome-screen 里的输入框并显示「正在加载中」，等欢迎消息
# 抵达切到消息视图后才出现输入框；**不设超时放出**（欢迎语可能较慢，提前放出又会丢字）；仅恢复的空线程
# （/thread/<id> 且无消息，不会再发欢迎语）立即放出。
_WELCOME_SHORT = (
    "你好，我是物流业务助手，能帮你做 **线路报价**、**月度账单 / 对账单**（出账 / 查账 / 封账）、"
    "**利润分析与盈利预测**、**财务利润表**。\n\n"
    "直接说一句话就行；点下面的示例可快速开始，发「帮助」看完整示例与说明。"
)


def _is_help(text: str) -> bool:
    """Short sentence + a help word -> answer with the example table (never reaches the graph)."""
    t = (text or "").strip().lower()
    return bool(t) and len(t) <= 16 and any(w in t for w in _HELP_HINTS)


def _example_actions() -> list:
    """Clickable example buttons attached to the welcome message (read-only examples only).

    The action NAME doubles as the label on purpose: Chainlit keys action callbacks by name AND uses
    that name as the initial thread title, so an internal id like "run_example" leaks straight into the
    history list. A human-readable name fixes the title with no rename round-trip needed.
    """
    return [
        cl.Action(name=_EXAMPLES[i][0], label=_EXAMPLES[i][0],
                  payload={"message": _EXAMPLES[i][1], "scene": _EXAMPLES[i][0]})
        for i in _CLICKABLE
    ]


@cl.on_app_startup
async def on_app_startup():
    """Clean up abandoned uploads from previous runs (TTL 24h) — best effort at startup."""
    try:
        n = await asyncio.to_thread(cleanup_expired)
        if n:
            logger.info("upload cleanup removed %d expired staged file(s)", n)
    except Exception:
        logger.warning("upload cleanup failed", exc_info=True)


@cl.on_chat_start
async def on_chat_start():
    cl.user_session.set("flow_done", False)
    cl.user_session.set("busy", False)
    cl.user_session.set("user_started", False)
    cl.user_session.set("ws_task", None)
    cl.user_session.set("note_task", None)
    _bind_thread_token_now()
    # Welcome FIRST from a local constant (zero network hop): the old flow awaited the backend WS
    # + mem0 greeting before sending it, so the welcome arrived late and the chat view switch wiped
    # whatever the user had already typed (2026-12-16). Guard: never send it if the user already
    # spoke (on_message can win the race on a very fast connection).
    if not cl.user_session.get("user_started"):
        await cl.Message(content=_WELCOME_SHORT, actions=_example_actions()).send()
    # Connect WS + mem0 recall note in the background; the note is appended as a small separate
    # message only if the chat is still empty (see _greet_note_async). Keep a task ref so it can be
    # cancelled by _take_over_ws_reader before the first query starts reading the socket.
    cl.user_session.set("note_task", asyncio.create_task(_greet_note_async()))


async def _retitle_thread(text: str) -> None:
    """Example buttons: make the row (if new) and name it after the real sentence.

    Chainlit names a fresh thread after the clicked Action name, which is why the action names are
    human-readable scene names in the first place; this keeps the stored title equal to the sentence.
    """
    try:
        tid = getattr(getattr(cl.context, "session", None), "thread_id", None)
        if not tid or not text:
            return
        title = text.replace("\n", " ")[:24]
        rest = SessionsREST(_SETTINGS.backend.base_url, _token())
        await rest.ensure(tid, title=title)     # create if missing (keeps an existing title)
        await rest.rename(tid, title)           # explicit rename: the action name may be the title
    except Exception:
        logger.warning("retitle thread failed", exc_info=True)


async def _run_query(text: str, echo: str = "", files: list[dict] | None = None) -> None:
    """Send one sentence to the backend and pump the replies (shared by typing and example buttons).

    `files`: opaque upload refs ({upload_id, name}) staged from chat attachments — never paths.
    """
    ws = await _ensure_ws()
    if ws is None:
        await cl.Message(content="后端未连接，无法处理。请确认后端已启动后重试。").send()
        return
    if cl.user_session.get("busy"):
        await cl.Message(content=(
            "上一条还没结束：先处理上面的卡片（或回复「结束」放弃它）。"
            "要办别的事，建议点左上角「新对话」。"
        )).send()
        return
    # From here on _pump is the sole reader of the socket (websockets allows one recv at a time):
    # cancel a still-pending greeting reader first (its unread frame is ignored by _pump).
    await _take_over_ws_reader()
    if echo:
        await cl.Message(content=echo).send()
    cl.user_session.set("busy", True)
    try:
        await ws.send_query(text, files=files)
    except Exception:
        logger.exception("send_query failed")
        cl.user_session.set("busy", False)
        await _close_ws()                    # dead socket: drop it so the next message reconnects
        await cl.Message(content="发送失败：与后端的连接已断开。").send()
        return
    try:
        await _pump(ws)
    except Exception:
        # 渲染/处理阶段出错（如历史图表元素），不要误报成「连接断开」
        logger.exception("pump failed")
        await cl.Message(content="处理失败：渲染结果时出错（详见日志）。").send()
    finally:
        cl.user_session.set("busy", False)


@cl.on_message
async def on_message(message: cl.Message):
    cl.user_session.set("user_started", True)   # stops a late welcome/recall note from interleaving
    text = (message.content or "").strip()
    files: list[dict] = []
    cleanup: list[Path] = []
    try:
        files, cleanup = await _stage_uploads(message)
        if not text and not files:
            return
        if files and not text:
            text = "导入调整后的账单"            # same default as the backend (keeps triage/title sane)
        # First real interaction -> create the row (and its title) BEFORE any step is persisted.
        # Local-only replies ("帮助") need this too: they never reach the backend WS, so without it
        # the chat would never enter the history list.
        await _create_thread_row(text)
        # 「帮助 / 示例」 locally: no backend hop, and it can never be mistaken for a real request.
        # With attachments present the message is an import request even if the text reads like help.
        if _is_help(text) and not files:
            await cl.Message(content=_welcome_md()).send()
            return
        await _run_query(text, files=files or None)
    finally:
        # Chainlit's .files copy stays during this turn (message bubble can still open it) and is
        # deleted as soon as the turn ends; rejected files are removed the same way.
        for p in cleanup:
            _unlink_chainlit_upload(p)


async def on_example_clicked(action: cl.Action):
    """A clickable example on the welcome message.

    需要用户补充信息的场景（见 _GUIDE）→ 只回一句引导，**不替用户跑示例**；
    其余场景 → 行为与用户亲手输入那句话完全一致。
    """
    cl.user_session.set("user_started", True)
    text = str((action.payload or {}).get("message") or "").strip()
    if not text:
        return
    scene = str((action.payload or {}).get("scene") or getattr(action, "name", "") or "")
    guide = _GUIDE.get(scene)
    if guide:
        await _create_thread_row(text)              # 本地回复也要进历史列表
        await cl.Message(content=guide).send()
        return
    await _retitle_thread(text)                       # best effort: persisted row carries the sentence
    await _run_query(text, echo=f"按示例执行：{text}")
    await _retitle_thread(text)                       # re-apply in case it was overwritten mid-flow


# One registration per example scene name (Chainlit keys action callbacks by action name; the name is
# also the thread title, so it must stay human-readable).
for _scene_name in (_EXAMPLES[i][0] for i in _CLICKABLE):
    cl.action_callback(_scene_name)(on_example_clicked)


@cl.on_chat_resume
async def on_chat_resume(thread):
    """Rehydrate a past thread: Chainlit re-renders the stored steps (via the data layer). The
    backend WS is opened lazily on the next query (_ensure_ws), so resume no longer blocks on the
    network / greeting frame; follow-ups continue this thread's state (checkpointer, same id).

    Known limitation (carried from P7): resuming mid-inquiry re-asks the pending question — the graph
    state IS checkpointed, so nothing is lost. Seamless mid-flow resume is a later P8 batch."""
    cl.user_session.set("flow_done", False)
    cl.user_session.set("busy", False)
    cl.user_session.set("user_started", True)      # history exists: no welcome / recall note
    cl.user_session.set("ws_task", None)
    cl.user_session.set("note_task", None)
    _bind_thread_token_now()


@cl.on_chat_end
async def on_chat_end():
    task = cl.user_session.get("note_task")
    if task is not None and not task.done():
        task.cancel()
    cl.user_session.set("note_task", None)
    await _close_ws()


# ---- backend message pump + HITL rendering ----

async def _pump(ws: BackendWS) -> None:
    """Receive backend messages until done/error: render synthesis + progress, bridge interrupts."""
    progress_msg = None

    async def _progress(txt: str) -> None:
        """出账进度：覆盖同一个消息（不刷屏）；出账耗时以分钟计，没有反馈用户会以为卡死。"""
        nonlocal progress_msg
        # Chainlit 2.x Message.update() takes NO arguments: assign .content first, then update.
        # Guard it: a progress-render failure MUST NOT kill the pump, otherwise the bill summary
        # and the close-confirm interrupt never arrive and the UI sits on the first progress line
        # forever (this actually happened: update(content=...) raised TypeError on the 2nd update).
        try:
            if progress_msg is None:
                progress_msg = cl.Message(content=f"出账中：{txt}")
                await progress_msg.send()
            else:
                progress_msg.content = f"出账中：{txt}"
                await progress_msg.update()
        except Exception:
            logger.warning("progress render failed", exc_info=True)

    while True:
        try:
            msg = await ws.recv()
        except Exception as exc:
            # 关闭码/原因必须记：下次能定性（心跳超时 / 服务端关闭 / 网络）而不是猜
            logger.warning("WS recv failed: %s code=%s reason=%s", type(exc).__name__,
                           getattr(exc, "code", None), getattr(exc, "reason", None))
            await _close_ws()               # dead socket: drop it so the next message reconnects
            await cl.Message(content=(
                "与后端的连接中断了。\n\n"
                "如果刚才在跑长任务（例如出账），它**可能仍在后台继续跑完**——"
                "请到桌面「账单_AI生成」目录查看产物，或稍后问「查 202612 的出账记录」确认。")
            ).send()
            return
        t = msg.get("type")
        if t == "synthesis":
            await cl.Message(content=render_synthesis(msg.get("data") or {})).send()
        elif t == "message":
            txt = msg.get("text", "")
            if txt:
                await cl.Message(content=txt).send()
        elif t == "progress":
            txt = msg.get("text", "")
            if txt:
                await _progress(txt)
        elif t == "bill":
            md = (msg.get("data") or {}).get("markdown") or ""
            if md:
                await cl.Message(content=md).send()
        elif t == "bill_close":
            md = (msg.get("data") or {}).get("markdown") or ""
            if md:
                await cl.Message(content=md).send()
        elif t == "bill_files":
            await _send_files((msg.get("data") or {}).get("runs") or [])
        elif t == "chart":
            d = msg.get("data") or {}
            title = d.get("title") or "趋势图"
            b64 = d.get("b64") or ""
            if b64:
                # 后端直接传 base64（不落盘）：作为 Message 的 elements 发送
                img = cl.Image(content=base64.b64decode(b64), name=title, display="inline")
                await cl.Message(content=title, elements=[img]).send()
            else:
                await cl.Message(content=f"{title} 未生成").send()
        elif t == "interrupt":
            resume_val = await _render_interrupt(msg.get("payload"))
            try:
                await ws.send_resume(resume_val)
            except Exception:
                logger.exception("send_resume failed")
                await cl.Message(content="回传失败：与后端的连接已断开。").send()
                return
        elif t == "done":
            cl.user_session.set("flow_done", True)
            return
        elif t == "error":
            await cl.Message(content=f"处理出错：{msg.get('detail', '未知错误')}（详见服务端日志）").send()
            return
        # unknown types (e.g. a late greeting frame after we stopped waiting for the note) are ignored


async def _send_files(runs: list) -> None:
    """渲染可下载产物：每个文件一个 cl.File(url=后端下载接口 + ?token=)。

    用 URL 而不是本地 path：前后端分机部署时也能下载（路径只存在于后端机器）。
    """
    token = _token()
    if not token or not runs:
        return
    base = _SETTINGS.backend.base_url.rstrip("/")
    for g in runs:
        rid = str((g or {}).get("run_id") or "")
        arts = (g or {}).get("artifacts") or []
        if not rid or not arts:
            continue
        els = []
        for a in arts:
            kind = str(a.get("kind") or "")
            name = str(a.get("name") or kind)
            if not kind:
                continue
            # 后端给了 url_path 就用它（巍恒通走 /bill/wt/...），否则回退优合的拼法
            url_path = str(a.get("url_path") or f"/bill/runs/{rid}/artifacts/{kind}")
            url = f"{base}{url_path}?token={token}"
            els.append(cl.File(name=name, url=url, display="inline"))
        if els:
            note = ""
            if any(str(a.get("kind")) == "vouchers" for a in arts):
                note = "\n\n> 凭证集合为按需打包：点击后服务端打包（约 1~3 秒），浏览器随即开始下载。"
            await cl.Message(content=f"**{rid}** 可下载：{note}", elements=els).send()


async def _ask_choice(content: str, actions: list) -> str:
    """弹一张动作卡，返回所点动作的 choice（未选 / 超时返回空串）。"""
    res = await cl.AskActionMessage(content=content, actions=actions,
                                    timeout=_ASK_TIMEOUT).send()
    return str(_action_payload(res).get("choice") or "")


def _card_content(ask: str, payload, key: str, *, extra_key: str = "",
                  extra_label: str = "") -> str:
    """确认卡正文：ask + 键值视图 + 可选附加段（逐票差异 / 当前记录）。

    几张卡（封账确认、改封账、发票写入确认）原本各拼一遍字符串，
    抽出来保证“同样的卡长得一样”，也少一处漏加分隔线的机会。
    """
    view = (payload.get(key) or {}) if isinstance(payload, dict) else {}
    content = (ask + "\n\n" + fmt_wt_view(view)).rstrip()
    extra = (payload.get(extra_key) or "") if (extra_key and isinstance(payload, dict)) else ""
    if isinstance(extra, str) and extra.strip():
        content += "\n\n" + (extra_label + extra if extra_label else extra)
    return content


async def _render_interrupt(payload) -> object:
    """Render one interrupt with Chainlit Ask* and return a TRUTHY resume value. Mirrors the old
    in-process responder, now fed by the backend's payload over WS; parsing stays in web/hitl.py.
    Every branch returns a truthy value — a falsy resume would loop the graph forever."""
    kind = classify_interrupt(payload)
    ask = payload.get("ask", "") if isinstance(payload, dict) else str(payload)

    if kind == FOLLOWUP:
        res = await cl.AskUserMessage(content=ask + "\n\n（无后续请回复「结束」）", timeout=_ASK_TIMEOUT).send()
        return _reply_text(res).strip() or "结束"

    if kind == MILEAGE:
        tpl = ("请按格式填写（或回复 skip 用 DB 兜底）：\n"
               "走高速：里程 __ km，桥费 __ 元\n"
               "不走高速：里程 __ km，桥费 __ 元")
        for _ in range(3):
            res = await cl.AskUserMessage(content=ask + "\n\n" + tpl, timeout=_ASK_TIMEOUT).send()
            parsed = parse_mileage(_reply_text(res))
            if parsed is not None:
                return parsed                  # list of routes, or "skip" (both truthy)
            await cl.Message(content="没解析出里程/桥费，请照格式重试（或回复 skip）。").send()
        return "skip"

    if kind == AMBIGUITY:
        cands = payload.get("candidates", [])
        actions = [cl.Action(name="pick", label=candidate_label(c), payload={"idx": i})
                   for i, c in enumerate(cands)]
        res = await cl.AskActionMessage(content=ask, actions=actions, timeout=_ASK_TIMEOUT).send()
        idx = _action_payload(res).get("idx", 0)
        if cands and isinstance(idx, int) and 0 <= idx < len(cands):
            return cands[idx]
        return cands[0] if cands else "结束"

    if kind == DESTINATION:
        # 终点没识别出来：问用户要（永远回 truthy 的 dict；空回复由节点决定再问还是取消）
        res = await cl.AskUserMessage(content=ask, timeout=_ASK_TIMEOUT).send()
        return {"destination": _reply_text(res).strip()}

    if kind == PARAMS:
        view = (payload.get("params_view") or payload.get("params", {})) if isinstance(payload, dict) else {}
        actions = [cl.Action(name="confirm", label="确认默认值", payload={"choice": "confirm"}),
                   cl.Action(name="modify", label="修改", payload={"choice": "modify"})]
        res = await cl.AskActionMessage(content=ask + "\n\n" + fmt_params(view), actions=actions, timeout=_ASK_TIMEOUT).send()
        if _action_payload(res).get("choice") == "modify":
            keys = " / ".join(view.keys()) if isinstance(view, dict) else "参数"
            m = await cl.AskUserMessage(
                content=f"可修改：{keys}\n（键=值，空格分隔，值可用中文名），如：半径km=30 结果数=5 公里单价=8 柜型=40尺 箱型=冷箱 终点=汉沽\n"
                        "（起点是业务常量，不可修改）",
                timeout=_ASK_TIMEOUT).send()
            edits = parse_params_edit(_reply_text(m))
            return edits or True               # edited dict, or True if nothing parsed
        return True                            # confirm defaults (TRUTHY — never {})

    if kind == PROFIT_FORECAST:
        view = payload.get("forecast_view") or {} if isinstance(payload, dict) else {}
        detail = "\n".join(f"- {k}：{v}" for k, v in view.items()) if isinstance(view, dict) else ""
        actions = [cl.Action(name="confirm", label="确认，预测", payload={"choice": "confirm"}),
                   cl.Action(name="modify", label="修改参数", payload={"choice": "modify"})]
        res = await cl.AskActionMessage(content=ask + "\n\n" + detail,
                                        actions=actions, timeout=_ASK_TIMEOUT).send()
        if _action_payload(res).get("choice") == "modify":
            m = await cl.AskUserMessage(
                content="可修改：目标月份 / 回看（1-36）/ 固定成本 / 工资 / 每司机趟数 / 每车趟数 / 备用率\n"
                        "（键=值，空格分隔），如：目标月份=2026-11 回看=12 固定成本=260000 每司机趟数=20",
                timeout=_ASK_TIMEOUT).send()
            edits = parse_forecast_edit(_reply_text(m))
            return edits or True
        return {"确认": True}

    if kind == PROFIT_RANGE:
        view = payload.get("profit_view") or {} if isinstance(payload, dict) else {}
        detail = "\n".join(f"- {k}：{v}" for k, v in view.items()) if isinstance(view, dict) else ""
        actions = [cl.Action(name="confirm", label="确认，生成", payload={"choice": "confirm"}),
                   cl.Action(name="modify", label="修改区间", payload={"choice": "modify"})]
        res = await cl.AskActionMessage(content=ask + "\n\n" + detail,
                                        actions=actions, timeout=_ASK_TIMEOUT).send()
        if _action_payload(res).get("choice") == "modify":
            m = await cl.AskUserMessage(
                content="请输入月份区间（如 2024-01到2026-09；单月如 2026-01）",
                timeout=_ASK_TIMEOUT).send()
            text = _reply_text(m).strip()
            return {"区间": text} if text else True     # TRUTHY
        return {"确认": True}

    if kind == WT_CLOSE_PROMPT:
        content = _card_content(ask, payload, "wt_close_view")
        choice = await _ask_choice(content, [
            cl.Action(name="close", label="封账，定稿", payload={"choice": "close"}),
            cl.Action(name="noclose", label="先不封", payload={"choice": "noclose"})])
        return parse_wt_close_prompt("不封" if choice == "noclose" else "封账")

    if kind == WT_CLOSE_CONFIRM:
        content = _card_content(ask, payload, "wt_close_view", extra_key="wt_close_diff")
        choice = await _ask_choice(content, [
            cl.Action(name="ok", label="确认", payload={"choice": "ok"}),
            cl.Action(name="cancel", label="放弃", payload={"choice": "cancel"})])
        return parse_wt_close_answer("放弃" if choice == "cancel" else "确认")

    if kind == INVOICE_CONFIRM:
        content = _card_content(ask, payload, "invoice_view",
                                extra_key="invoice_preview", extra_label="当前库里的记录：\n")
        choice = await _ask_choice(content, [
            cl.Action(name="ok", label="确认执行", payload={"choice": "ok"}),
            cl.Action(name="cancel", label="放弃", payload={"choice": "cancel"})])
        return {"放弃": True} if choice == "cancel" else {"确认": True}

    if kind == WT_PERIOD:
        view = (payload.get("wt_view") or {}) if isinstance(payload, dict) else {}
        actions = [cl.Action(name="confirm", label="确认，生成", payload={"choice": "confirm"}),
                   cl.Action(name="modify", label="改账期", payload={"choice": "modify"})]
        res = await cl.AskActionMessage(content=ask + "\n\n" + fmt_wt_view(view),
                                        actions=actions, timeout=_ASK_TIMEOUT).send()
        if _action_payload(res).get("choice") == "modify":
            m = await cl.AskUserMessage(
                content="请输入对账单账期（如 2026-11 或 2026年11月）",
                timeout=_ASK_TIMEOUT).send()
            return parse_wt_period_edit(_reply_text(m))
        return {"确认": True}               # TRUTHY — never {}

    if kind == WT_CONFIRM:
        view = (payload.get("wt_view") or {}) if isinstance(payload, dict) else {}
        manual = (payload.get("wt_manual") or []) if isinstance(payload, dict) else []
        detail = fmt_wt_view(view)
        if manual:
            detail += "\n\n待人工（红行）：\n" + "\n".join(
                f"- {r.get('bh')}：{r.get('reason')}" for r in manual[:8])
        actions = [cl.Action(name="ok", label="确认，生成账单", payload={"choice": "ok"})]
        if payload.get("wt_can_skip") and manual:   # 无待人工时不出「先跳过（先出红行版）」
            actions.append(cl.Action(name="skip", label="先跳过（先出红行版）",
                                     payload={"choice": "skip"}))
        res = await cl.AskActionMessage(content=ask + "\n\n" + detail,
                                        actions=actions, timeout=_ASK_TIMEOUT).send()
        choice = _action_payload(res).get("choice")
        return {"action": "skip"} if choice == "skip" else {"action": "ok"}

    if kind == BILL_PERIOD:
        view = (payload.get("bill_view") or payload.get("bill", {})) if isinstance(payload, dict) else {}
        actions = [cl.Action(name="confirm", label="确认，出账", payload={"choice": "confirm"}),
                   cl.Action(name="modify", label="修改", payload={"choice": "modify"})]
        res = await cl.AskActionMessage(content=ask + "\n\n" + fmt_bill_view(view),
                                        actions=actions, timeout=_ASK_TIMEOUT).send()
        if _action_payload(res).get("choice") == "modify":
            m = await cl.AskUserMessage(
                content="可修改：账期 / 货主\n（键=值，空格分隔），如：账期=2026-09；或直接说「改成9月」",
                timeout=_ASK_TIMEOUT).send()
            edits = parse_bill_period_edit(_reply_text(m))
            return edits or True           # edited dict, or True if nothing parsed
        return {"确认": True}               # TRUTHY — never {}

    if kind == BILL_RUN_PICK:
        # TEXT input instead of buttons: users often cannot pick straight away — they first want to
        # ask about a candidate ("第 1 份的详情" / "这两份有什么区别"). Buttons forced a 2-way
        # choice with no way to ask. The node answers the question and then asks again.
        res = await cl.AskUserMessage(content=ask, timeout=_ASK_TIMEOUT).send()
        text = _reply_text(res)
        if looks_like_detail_question(text):
            return {"追问": text}            # TRUTHY -> node replies with details, then re-asks
        return parse_bill_run_pick(text)

    if kind == BILL_SHIPPER_PICK:
        cands = payload.get("bill_shipper_candidates") or []
        actions = [cl.Action(name="pick", label=str(c.get("货主") or c.get("货主key") or c),
                             payload={"choice": "pick", "key": c.get("货主key")})
                   for c in cands]
        res = await cl.AskActionMessage(content=ask, actions=actions, timeout=_ASK_TIMEOUT).send()
        key = _action_payload(res).get("key")
        if key:
            return {"货主": str(key)}       # TRUTHY
        return parse_bill_shipper_pick(_reply_text(res))

    if kind == BILL_IMPORT_PICK:
        # 补文件路径：文本输入（路径可能带账期/货主补充，节点侧再提取）
        res = await cl.AskUserMessage(content=ask, timeout=_ASK_TIMEOUT).send()
        return parse_bill_import_pick(_reply_text(res))

    if kind == BILL_IMPORT_FIX:
        # 少量不一致的对话修正：正文带不一致明细表，用户用一句话说怎么改（无需重传）
        content = _card_content(ask, payload, "bill_import_fix_view", extra_key="bill_import_fix_md")
        res = await cl.AskUserMessage(content=content, timeout=_ASK_TIMEOUT).send()
        return parse_bill_import_fix(_reply_text(res))

    if kind == BILL_IMPORT_CONFIRM:
        content = _card_content(ask, payload, "bill_import_view", extra_key="bill_import_diff")
        choice = await _ask_choice(content, [
            cl.Action(name="ok", label="确认导入", payload={"choice": "ok"}),
            cl.Action(name="cancel", label="放弃", payload={"choice": "cancel"})])
        return parse_bill_import_confirm("放弃" if choice == "cancel" else "确认")

    if kind == BILL_CLOSE_CONFIRM:
        view = (payload.get("bill_close_view") or payload.get("bill_close", {})) if isinstance(payload, dict) else {}
        actions = [cl.Action(name="close", label="按默认账期封账", payload={"choice": "close"}),
                   cl.Action(name="other", label="改成别的账期", payload={"choice": "other"}),
                   cl.Action(name="skip", label="暂不封账", payload={"choice": "skip"})]
        res = await cl.AskActionMessage(content=ask + "\n\n" + fmt_bill_view(view),
                                        actions=actions, timeout=_ASK_TIMEOUT).send()
        choice = _action_payload(res).get("choice")
        if choice == "skip":
            return {"不封账": True}         # TRUTHY — never {}
        if choice == "other":
            m = await cl.AskUserMessage(content="封到哪个应收账期？（如：9月 / 2026-09）",
                                        timeout=_ASK_TIMEOUT).send()
            edits = parse_bill_period_edit(_reply_text(m))
            if edits.get("账期"):
                return {"归属账期": edits["账期"]}
            return {"不封账": True}
        return {"确认": True}               # TRUTHY — never {}

    res = await cl.AskUserMessage(content=ask or "请补充信息", timeout=_ASK_TIMEOUT).send()   # UNKNOWN fallback
    return _reply_text(res).strip() or "确认"


def _reply_text(res) -> str:
    """User text from an AskUserMessage.send() result (a StepDict -> 'output'; be defensive)."""
    if res is None:
        return ""
    if isinstance(res, dict):
        return str(res.get("output") or res.get("content") or "")
    return str(getattr(res, "content", "") or "")


def _action_payload(res) -> dict:
    """Clicked action's payload from an AskActionMessage.send() result (AskActionResponse TypedDict)."""
    p = res.get("payload") if isinstance(res, dict) else getattr(res, "payload", None)
    return p if isinstance(p, dict) else {}
