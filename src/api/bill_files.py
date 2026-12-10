"""账单产物下载 REST（2026-12-08 / 2026-12-09 入库）：按 run_id 下载账单、税率表、账单信息。

来源优先级：**台账库 `bill_artifact`（字节入库）→ 文件系统兜底**（兼容入库前的老 run）。
鉴权：与 WS 同款——`Authorization: Bearer <JWT>` **或** `?token=<JWT>`（浏览器点链接带不了
header，所以允许 query token）。**任何登录用户**都可下载（只读，与查账期/出账记录一致）。

安全（硬性）：
- 路径/字节**只**来自台账 run（`src/bill/artifacts.py`），**MUST NOT** 接受调用方传入的路径
  → 无目录穿越 / 任意文件读取风险。
- `kind` 白名单（bill / tax / info），run_id 只当数据库键用。

注：本文件为公司业务实现，不上传 GitHub。
"""
from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.api.deps import get_app
from src.auth.security import decode_token
from src.bill.artifacts import KINDS, resolve_artifacts
from src.bill.prior_source import ledger_from_settings

logger = logging.getLogger("estimate.api.bill_files")
router = APIRouter(prefix="/bill", tags=["bill"])
_bearer = HTTPBearer(auto_error=False)


async def _uid(request: Request,
               credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> str:
    """Bearer 头优先，其次 `?token=`（浏览器下载链接用）；都无效 -> 401。"""
    cfg = get_app()["settings"].auth
    token = credentials.credentials if credentials else request.query_params.get("token")
    uid = decode_token(token, cfg.jwt_secret, cfg.jwt_algorithm) if token else None
    if not uid:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    return uid


def _open_ledger():
    return ledger_from_settings(get_app()["settings"])


def _close_ledger(ledger) -> None:
    close_fn = getattr(ledger, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            logger.debug("close ledger failed", exc_info=True)


def _run_or_404(ledger, run_id: str):
    run = ledger.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"台账里没有这份账单：{run_id}")
    return run


@router.get("/runs/{run_id}/artifacts")
async def list_artifacts(run_id: str, uid: str = Depends(_uid)) -> dict:
    """这份账单有哪些可下载产物（含是否已入库 / sha256）。"""
    ledger = _open_ledger()
    try:
        run = _run_or_404(ledger, run_id)
        arts = resolve_artifacts(run, ledger)
    finally:
        _close_ledger(ledger)
    return {"run_id": run_id, "artifacts": [a.as_dict() for a in arts]}


@router.get("/runs/{run_id}/artifacts/{kind}")
async def download_artifact(run_id: str, kind: str, uid: str = Depends(_uid)):
    """下载某个产物（bill / tax / info）；优先给库里的字节，没有再回退文件系统。"""
    if kind not in KINDS:
        raise HTTPException(status_code=404, detail=f"未知产物类型：{kind}（可选 {'/'.join(KINDS)}）")
    ledger = _open_ledger()
    try:
        run = _run_or_404(ledger, run_id)
        stored = None
        try:
            stored = ledger.get_artifact(run_id, kind)
        except Exception:
            logger.warning("get artifact from ledger failed", exc_info=True)
        if stored and stored.get("content"):
            fname = str(stored.get("filename") or kind)
            return Response(
                content=stored["content"],
                media_type=str(stored.get("mime") or "application/octet-stream"),
                headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
            )
        for a in resolve_artifacts(run, ledger):
            if a.kind == kind and a.path:
                return FileResponse(a.path, filename=a.name)
    finally:
        _close_ledger(ledger)
    raise HTTPException(status_code=404, detail=f"这份账单没有可下载的 {kind}（文件可能已被移动/删除）")
