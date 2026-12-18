"""Postgres-backed user store (P8 batch-2) — SAME interface as UserStore (sqlite).

Uses the shared psycopg async pool. Passwords are stored ONLY as PBKDF2 hashes (see auth/security)
— never plaintext. Generic infrastructure -> committed.

role（S1.5 新增）：viewer / finance / admin，默认 viewer；init() 会给老库补列。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from src.auth.permissions import parse_permissions, validate_permissions

logger = logging.getLogger("tms.auth.store_pg")

_DDL = """CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'viewer',
    permissions   JSONB DEFAULT NULL)"""
_MIGRATE_ROLE = "ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'viewer'"
_MIGRATE_PERMISSIONS = "ALTER TABLE users ADD COLUMN IF NOT EXISTS permissions JSONB DEFAULT NULL"
_COLS = "id, username, password_hash, created_at, role, permissions"

ROLES = ("viewer", "finance", "admin")
DEFAULT_ROLE = "viewer"


def _check_role(role: str) -> str:
    r = (role or DEFAULT_ROLE).strip().lower()
    if r not in ROLES:
        raise ValueError(f"unknown role: {role} (allowed: {', '.join(ROLES)})")
    return r


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PostgresUserStore:
    """Async CRUD over the users table via a shared psycopg pool (interface == UserStore)."""

    def __init__(self, pool):
        self.pool = pool

    async def init(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(_DDL)
            await conn.execute(_MIGRATE_ROLE)     # 老库补 role 列（Postgres 支持 IF NOT EXISTS）
            await conn.execute(_MIGRATE_PERMISSIONS)   # 2026-12-18：多权限列（NULL = 回退 role 预设）

    async def create_user(self, username: str, password_hash: str,
                          role: str = DEFAULT_ROLE, permissions=None) -> dict:
        """Insert a user -> {id, username, created_at, role, permissions}. Raises ValueError if taken."""
        uid = uuid.uuid4().hex[:12]
        now = _now()
        role = _check_role(role)
        perms_json = None if permissions is None else json.dumps(validate_permissions(permissions))
        async with self.pool.connection() as conn:
            try:
                await conn.execute(
                    "INSERT INTO users (id, username, password_hash, created_at, role, permissions) "
                    "VALUES (%s,%s,%s,%s,%s,%s::jsonb)",
                    (uid, username, password_hash, now, role, perms_json))
            except psycopg.errors.UniqueViolation:
                raise ValueError(f"username already exists: {username}")
        return {"id": uid, "username": username, "created_at": now, "role": role,
                "permissions": parse_permissions(permissions) if permissions is not None else None}

    async def get_by_username(self, username: str) -> dict | None:
        async with self.pool.connection() as conn:
            conn.row_factory = dict_row
            cur = await conn.execute(f"SELECT {_COLS} FROM users WHERE username=%s", (username,))
            return await cur.fetchone()

    async def get_by_id(self, uid: str) -> dict | None:
        async with self.pool.connection() as conn:
            conn.row_factory = dict_row
            cur = await conn.execute(f"SELECT {_COLS} FROM users WHERE id=%s", (uid,))
            return await cur.fetchone()

    async def set_role(self, username: str, role: str) -> dict | None:
        """改角色（同时清空显式 permissions，回到角色预设）；账号不存在返回 None。"""
        role = _check_role(role)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE users SET role=%s, permissions=NULL WHERE username=%s",
                (role, username))
            if cur.rowcount == 0:
                return None
        return await self.get_by_username(username)

    async def set_permissions(self, username: str, permissions) -> dict | None:
        """设置显式权限列表（None = 清空回退 role 预设；[] = 明确无权限）。"""
        perms_json = None if permissions is None else json.dumps(validate_permissions(permissions))
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE users SET permissions=%s::jsonb WHERE username=%s",
                (perms_json, username))
            if cur.rowcount == 0:
                return None
        return await self.get_by_username(username)

    async def set_password(self, username: str, password_hash: str) -> dict | None:
        """重置口令（存 PBKDF2 哈希，绝不存明文）；账号不存在返回 None。"""
        if not password_hash:
            raise ValueError("empty password_hash")
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE users SET password_hash=%s WHERE username=%s", (password_hash, username))
            if cur.rowcount == 0:
                return None
        return await self.get_by_username(username)

    async def list_users(self) -> list[dict]:
        async with self.pool.connection() as conn:
            conn.row_factory = dict_row
            cur = await conn.execute(f"SELECT {_COLS} FROM users ORDER BY created_at")
            return list(await cur.fetchall())
