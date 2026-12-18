"""账单产物下载 REST（统一入口，2026-12-10 批一合并）。

`GET /bill/runs/{run_id}/artifacts[/{kind}]` 按 **run_id 里的货主 key** 分派台账：
- `202612_youhe_…`      → 优合台账（DB 优先、文件系统兜底；kind = bill/tax/info）
- `202611_weihengtong_…` → 巍恒通台账（文件系统；kind = bill/tax/info/vouchers）

鉴权：`Authorization: Bearer <JWT>` **或** `?token=<JWT>`（浏览器点链接带不了 header）。
**归属校验（2026-12-16 第⑤步，硬性）**：登录之外还要求 run 的产物目录属于当前登录用户
（`{output_root}/{用户名}/{货主}/{YYYYMM}` 的第一段 == 当前登录名；大小写不敏感）。
历史 run 的 output_dir 解析不出用户层时不默认放行：仅当台账 operator 等于当前用户
（巍恒通台账有 operator 列）才放行；都没有 -> **403**。

安全（硬性）：路径/字节**只**来自台账 run（artifacts 解析层），**MUST NOT** 接受调用方
传入的路径 → 无目录穿越 / 任意文件读取风险。kind 白名单按货主，run_id 只当数据库键用。

`/bill/wt/*` 旧端点保留一个版本期作别名（src/api/wt_files.py），之后删除。

注：本文件为公司业务实现，不上传 GitHub。
"""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.api.deps import get_app
from src.auth.security import decode_token
from src.bill.artifacts import KINDS as YH_KINDS, resolve_artifacts
from src.bill.ownership import (
    LEGACY_RUN_OWNERS,
    owner_from_dir as _owner_from_dir,
    run_owned_by as _run_owned_by,
)
from src.bill.prior_source import ledger_from_settings
from src.bill.wt.artifacts import KINDS as WT_KINDS, KIND_VOUCHERS, resolve_wt_artifacts

logger = logging.getLogger("tms.api.bill_files")
router = APIRouter(prefix="/bill", tags=["bill"])
_bearer = HTTPBearer(auto_error=False)

# 归属判定（含显式历史归属表 LEGACY_RUN_OWNERS）已上收到 src/bill/ownership.py，
# 与对话下载旁路（bill_unified.unified_download）共用同一口径；这里保留原名再导出供测试/旧调用。


async def _uid(request: Request,
               credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> str:
    """Bearer 头优先，其次 `?token=`（浏览器下载链接用）；都无效 -> 401。"""
    cfg = get_app()["settings"].auth
    token = credentials.credentials if credentials else request.query_params.get("token")
    uid = decode_token(token, cfg.jwt_secret, cfg.jwt_algorithm) if token else None
    if not uid:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    return uid


def _shipper_of(run_id: str) -> str:
    """run_id 里的货主 key（格式 {YYYYMM}_{shipperkey}_{时间戳}；imported run 带 import_ 前缀）。"""
    parts = str(run_id or "").split("_")
    for p in parts:
        if p in ("youhe", "weihengtong", "wehengtong"):
            return p
    return parts[1] if len(parts) >= 3 else ""


def _is_wt(run_id: str) -> bool:
    # 2026-12-10 货主 key 改名 wehengtong -> weihengtong（巍恒通拼音 Wei 开头）；
    # 历史台账 run_id 不改写（封账数据不动），旧 key 永久兼容分派。
    return _shipper_of(run_id) in ("weihengtong", "wehengtong")


def _forbidden() -> HTTPException:
    return HTTPException(status_code=403, detail="无权访问：这份账单不属于当前登录用户")


def _owner_root():
    from src.bill.pipeline import resolve_output_root

    return resolve_output_root(get_app()["settings"])


async def _username_of(uid: str) -> str:
    """当前登录用户的用户名（产物目录用户层用的就是它）；失败返回 '' -> 调用方 fail-closed 403。

    同时校验下载权限（bill.download；viewer 预设包含；显式无权限则 403）。
    """
    try:
        row = await get_app()["users"].get_by_id(uid)
    except Exception:
        logger.warning("resolve username failed uid=%s", str(uid)[:8], exc_info=True)
        return ""
    if not row:
        return ""
    role = row.get("role") if "role" in row else "viewer"
    from src.auth.permissions import PERM_BILL_DOWNLOAD, can

    if not can(str(role or ""), row.get("permissions"), PERM_BILL_DOWNLOAD):
        raise HTTPException(status_code=403, detail="当前账号没有下载账单权限")
    return str(row.get("username") or "")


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


def _wt_run_or_404(run_id: str) -> dict:
    from src.bill.wt.ledger import build_wt_ledger

    store = build_wt_ledger(get_app()["settings"])
    try:
        run = store.get_run(run_id)
    except Exception:
        logger.warning("wt ledger get_run failed: %s", run_id, exc_info=True)
        run = None
    if not run:
        raise HTTPException(status_code=404, detail=f"台账里没有这份对账单：{run_id}")
    return run


def _list(run_id: str, *, username: str, root) -> dict:
    if _is_wt(run_id):
        run = _wt_run_or_404(run_id)
        if not _run_owned_by(run.get("output_dir"), username, root=root,
                             operator=str(run.get("operator") or ""), run_id=run_id):
            raise _forbidden()
        arts = resolve_wt_artifacts(run)
        return {"run_id": run_id, "artifacts": [a.as_dict(run_id) for a in arts]}
    ledger = _open_ledger()
    try:
        run = _run_or_404(ledger, run_id)
        if not _run_owned_by(getattr(run, "output_dir", ""), username, root=root, run_id=run_id):
            raise _forbidden()
        arts = resolve_artifacts(run, ledger)
    finally:
        _close_ledger(ledger)
    return {"run_id": run_id, "artifacts": [a.as_dict() for a in arts]}


def _zip_vouchers_on_demand(run: dict, name: str):
    """凭证集合按需打包（2026-12-10）：临时 zip → 流式返回 → 传完即删。

    桌面产物目录不再预生成 zip（文件夹与 zip 重复占盘）；PDF 本身已压缩，
    ZIP_STORED 打包基本是纯 IO（25MB 约 1~3 秒）。客户端中途断连时 background
    可能不执行，残留的临时 zip 交给系统临时目录清理。
    """
    import os
    import tempfile

    from starlette.background import BackgroundTask

    from src.bill.wt.vouchers import VOUCHER_DIR_NAME, zip_dir

    folder = Path(str(run.get("output_dir") or "")) / VOUCHER_DIR_NAME
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="凭证集合目录不存在（可能已被移动/删除）")
    fd, tmp = tempfile.mkstemp(suffix=".zip", prefix="wt_vouchers_")
    os.close(fd)
    try:
        zip_dir(folder, tmp)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return FileResponse(tmp, filename=name, media_type="application/zip",
                        background=BackgroundTask(os.unlink, tmp))


def _download(run_id: str, kind: str, *, username: str, root):
    if _is_wt(run_id):
        if kind not in WT_KINDS:
            raise HTTPException(status_code=404,
                                detail=f"未知产物类型：{kind}（可选 {'/'.join(WT_KINDS)}）")
        run = _wt_run_or_404(run_id)
        if not _run_owned_by(run.get("output_dir"), username, root=root,
                             operator=str(run.get("operator") or ""), run_id=run_id):
            raise _forbidden()
        for a in resolve_wt_artifacts(run):
            if a.kind != kind:
                continue
            if a.path:
                return FileResponse(a.path, filename=a.name, media_type=a.mime or None)
            if kind == KIND_VOUCHERS:
                return _zip_vouchers_on_demand(run, a.name)
        raise HTTPException(status_code=404,
                            detail=f"这份对账单没有可下载的 {kind}（文件可能已被移动/删除）")

    if kind not in YH_KINDS:
        raise HTTPException(status_code=404,
                            detail=f"未知产物类型：{kind}（可选 {'/'.join(YH_KINDS)}）")
    ledger = _open_ledger()
    try:
        run = _run_or_404(ledger, run_id)
        if not _run_owned_by(getattr(run, "output_dir", ""), username, root=root, run_id=run_id):
            raise _forbidden()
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


async def list_for_user(run_id: str, uid: str) -> dict:
    """列表入口（带归属校验）：run 的产物目录必须属于当前登录用户。"""
    username = await _username_of(uid)
    return _list(run_id, username=username, root=_owner_root())


async def download_for_user(run_id: str, kind: str, uid: str):
    """下载入口（带归属校验）：先 kind 白名单（不碰台账），再归属校验，再给文件。"""
    if kind not in WT_KINDS and kind not in YH_KINDS:
        raise HTTPException(status_code=404,
                            detail=f"未知产物类型：{kind}（可选 {'/'.join(YH_KINDS + WT_KINDS)}）")
    username = await _username_of(uid)
    return _download(run_id, kind, username=username, root=_owner_root())


@router.get("/runs/{run_id}/artifacts")
async def list_artifacts(run_id: str, uid: str = Depends(_uid)) -> dict:
    """这份账单有哪些可下载产物（仅本人产物目录下的账单）。"""
    return await list_for_user(run_id, uid)


@router.get("/runs/{run_id}/artifacts/{kind}")
async def download_artifact(run_id: str, kind: str, uid: str = Depends(_uid)):
    """下载某个产物（仅本人账单）；优合优先给库里的字节，巍恒通走文件系统。"""
    return await download_for_user(run_id, kind, uid)
