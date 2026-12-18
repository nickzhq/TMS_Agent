"""巍恒通下载旧端点（**别名，保留一个版本期后删除**，2026-12-10 批一）。

实现已并入 `src/api/bill_files.py`（统一入口按 run_id 里的货主 key 分派）。
本文件只把 `/bill/wt/*` 转发到同一实现，保证旧链接/旧前端消息在一个版本期内仍可用。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from src.api import bill_files
from src.api.bill_files import _uid

router = APIRouter(prefix="/bill/wt", tags=["bill"])


@router.get("/runs/{run_id}/artifacts")
async def list_artifacts(run_id: str, uid: str = Depends(_uid)) -> dict:
    return await bill_files.list_for_user(run_id, uid)


@router.get("/runs/{run_id}/artifacts/{kind}")
async def download_artifact(run_id: str, kind: str, uid: str = Depends(_uid)):
    return await bill_files.download_for_user(run_id, kind, uid)
