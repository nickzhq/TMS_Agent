"""权限点（Permission）单一事实源（2026-12-18）。

设计（轻量 RBAC = 权限点 + 角色预设）：
- 业务代码只判断**权限点**（如 `bill.close`），不再直接比较 role 字符串；
- 现有 `viewer / finance / admin` 作为预设角色（preset）保留，保证存量用户行为不变；
- 以后用户可被显式授予多个权限（`users.permissions`）：**NULL -> 回退 role 预设；显式列表 -> 以列表为准**
  （空列表 = 明确无权限，不等于回退预设）；
- 权限点缺失/未知角色/解析失败一律 fail-closed（无权限）。

SQLite 说明：2026-12-18 用户确认新权限存储只做 Postgres（`users.permissions` 列），
SQLite 为历史/开发兜底，不再扩展；`effective_permissions(role, None)` 仍兼容老 SQLite 用户（仅 role）。
"""
from __future__ import annotations

import json
from collections.abc import Iterable

__all__ = [
    "ALL_PERMISSIONS",
    "ROLE_PERMISSIONS",
    "PERM_BILL_GENERATE",
    "PERM_BILL_SKIP_CONFIRM",
    "PERM_BILL_CLOSE",
    "PERM_BILL_IMPORT",
    "PERM_BILL_QUERY",
    "PERM_BILL_DOWNLOAD",
    "PERM_INVOICE_READ",
    "PERM_INVOICE_WRITE",
    "PERM_MODEL_ADMIN",
    "PERM_USER_ADMIN",
    "can",
    "can_from_config",
    "effective_permissions",
    "effective_permissions_from_config",
    "deny_text",
    "deny_close_text",
    "parse_permissions",
    "validate_permissions",
]

PERM_BILL_GENERATE = "bill.generate"
PERM_BILL_SKIP_CONFIRM = "bill.skip_confirm"
PERM_BILL_CLOSE = "bill.close"
PERM_BILL_IMPORT = "bill.import"
PERM_BILL_QUERY = "bill.query"
PERM_BILL_DOWNLOAD = "bill.download"
PERM_INVOICE_READ = "invoice.read"
PERM_INVOICE_WRITE = "invoice.write"
PERM_MODEL_ADMIN = "model.admin"
PERM_USER_ADMIN = "user.admin"

ALL_PERMISSIONS: frozenset[str] = frozenset({
    PERM_BILL_GENERATE,
    PERM_BILL_SKIP_CONFIRM,
    PERM_BILL_CLOSE,
    PERM_BILL_IMPORT,
    PERM_BILL_QUERY,
    PERM_BILL_DOWNLOAD,
    PERM_INVOICE_READ,
    PERM_INVOICE_WRITE,
    PERM_MODEL_ADMIN,
    PERM_USER_ADMIN,
})

# 角色预设（保持现有三种角色行为不变；bill.import 2026-12-18 起收紧到 finance/admin）
_VIEWER = frozenset({
    PERM_BILL_GENERATE,
    PERM_BILL_QUERY,
    PERM_BILL_DOWNLOAD,
    PERM_INVOICE_READ,
})
_FINANCE = _VIEWER | frozenset({
    PERM_BILL_SKIP_CONFIRM,
    PERM_BILL_CLOSE,
    PERM_BILL_IMPORT,
    PERM_INVOICE_WRITE,
})
_ADMIN = ALL_PERMISSIONS

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": _VIEWER,
    "finance": _FINANCE,
    "admin": _ADMIN,
}


def parse_permissions(raw) -> list[str]:
    """把 DB / config / CLI 里的权限表示解析成合法权限点列表（未知权限丢弃=fail-closed）。

    支持：None、逗号分隔字符串、JSON 数组字符串、Python 列表/元组/集合。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                raw = json.loads(s)
            except (TypeError, ValueError):
                return []
        else:
            raw = s.split(",")
    if isinstance(raw, dict):
        raw = raw.get("permissions") if "permissions" in raw else []
    if isinstance(raw, (bytes, bytearray)) or not isinstance(raw, Iterable):
        return []
    out: list[str] = []
    for item in raw:
        p = str(item or "").strip()
        if not p or p not in ALL_PERMISSIONS:
            continue
        if p not in out:
            out.append(p)
    return out


def validate_permissions(raw) -> list[str]:
    """严格校验（CLI/写接口用）：支持逗号字符串/列表；遇到未知权限直接 ValueError。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                raw = json.loads(s)
            except ValueError as exc:
                raise ValueError(f"权限列表 JSON 解析失败：{raw!r}") from exc
        else:
            raw = s.split(",")
    if isinstance(raw, dict):
        raw = raw.get("permissions") if "permissions" in raw else []
    if isinstance(raw, (bytes, bytearray)) or not isinstance(raw, Iterable):
        raise ValueError(f"权限列表格式非法：{raw!r}")
    out: list[str] = []
    for item in raw:
        p = str(item or "").strip()
        if not p:
            continue
        if p not in ALL_PERMISSIONS:
            raise ValueError(f"未知权限：{p}（可用：{', '.join(sorted(ALL_PERMISSIONS))}）")
        if p not in out:
            out.append(p)
    return out


def effective_permissions(role: str | None, explicit=None) -> frozenset[str]:
    """角色的有效权限：explicit 为 None -> 回退 role 预设；否则按显式列表（未知丢弃）。"""
    if explicit is None:
        return ROLE_PERMISSIONS.get(str(role or "").strip().lower(), frozenset())
    return frozenset(parse_permissions(explicit))


def effective_permissions_from_config(cfg: dict | None) -> frozenset[str]:
    """从 LangGraph `config.configurable` 解析有效权限。

    沿用旧约定：`user_role` 缺失时按 viewer 预设（WS 正常连接总会注入真实角色）；
    显式 `user_permissions`（含空列表）则以其为准。
    """
    c = cfg or {}
    role = c.get("user_role") or "viewer"
    return effective_permissions(role, c.get("user_permissions"))


def can(role: str | None, explicit, permission: str) -> bool:
    return str(permission or "") in effective_permissions(role, explicit)


def can_from_config(cfg: dict | None, permission: str) -> bool:
    return str(permission or "") in effective_permissions_from_config(cfg)


def deny_text(role: str | None, what: str) -> str:
    """统一无权限提示（信息一致原则：只报「当前账号角色 + 所缺权限」，不透露业务信息）。"""
    return f"当前账号角色是 **{role or 'viewer'}**，{what}"


def deny_close_text(role: str | None) -> str:
    """封账 / 改封账无权限提示（各处封账入口统一用这一句）。"""
    return deny_text(role, "封账/改封账需财务或管理员（finance/admin）操作。")
