# -*- coding: utf-8 -*-
"""账号拥有者（人员）管理与账号归属绑定 Blueprint。

数据模型（不修改 user_info 现有列，100% 兼容现有 SELECT * 数组下标读取）：
- account_owners: 人员表（姓名唯一、备注、头像色块、排序）
- account_owner_bindings: 绑定表（account_id 为主键，严格保证一个账号最多绑定一人）
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from typing import Any

from flask import Blueprint, jsonify, request

from conf import BASE_DIR
from util._logger import get_channel_logger

logger = get_channel_logger("owners")

owners_bp = Blueprint("owners", __name__, url_prefix="/api")

DB_PATH = BASE_DIR / "db" / "database.db"

DEFAULT_OWNER_COLORS = (
    "#6366f1",
    "#06b6d4",
    "#10b981",
    "#f59e0b",
    "#ec4899",
    "#8b5cf6",
    "#ef4444",
    "#14b8a6",
)

_lock = threading.Lock()
_initialized = False


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


VALID_OWNER_TYPES = ("personal", "enterprise")


def _normalize_owner_type(raw: Any, default: str = "personal") -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    if val in ("personal", "个人"):
        return "personal"
    if val in ("enterprise", "company", "企业"):
        return "enterprise"
    raise ValueError("归属人属性仅支持「个人(personal)」或「企业(enterprise)」")


def ensure_owner_tables() -> None:
    """幂等创建人员表和账号归属绑定表，并补齐增量字段。"""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                owner_type TEXT NOT NULL DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )
            """
        )
        # 存量库平滑迁移：补充 owner_type 列
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(account_owners)").fetchall()}
        if "owner_type" not in cols:
            conn.execute(
                "ALTER TABLE account_owners ADD COLUMN owner_type TEXT NOT NULL DEFAULT 'personal'"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                bound_at TEXT DEFAULT '',
                FOREIGN KEY (owner_id) REFERENCES account_owners(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_aob_owner ON account_owner_bindings(owner_id)"
        )
        conn.commit()


@owners_bp.before_request
def _init_once():
    global _initialized
    if _initialized:
        return
    with _lock:
        if not _initialized:
            ensure_owner_tables()
            _initialized = True


def _ok(data: Any = None, msg: str = "ok"):
    return jsonify({"code": 200, "msg": msg, "data": data})


def _err(msg: str, status: int = 400):
    return jsonify({"code": status, "msg": msg}), status


def _pick_color(conn: sqlite3.Connection, color: str | None) -> str:
    c = (color or "").strip()
    if c:
        return c
    cnt = conn.execute("SELECT COUNT(*) FROM account_owners").fetchone()[0]
    return DEFAULT_OWNER_COLORS[cnt % len(DEFAULT_OWNER_COLORS)]


def build_owners_payload(conn: sqlite3.Connection) -> dict[str, Any]:
    """聚合人员列表、账号绑定映射与统计数。"""
    # 自动清理指向已删除 user_info 的孤儿绑定记录
    conn.execute(
        "DELETE FROM account_owner_bindings WHERE account_id NOT IN (SELECT id FROM user_info)"
    )

    owner_rows = conn.execute(
        """
        SELECT o.id, o.name, COALESCE(NULLIF(o.owner_type, ''), 'personal') AS owner_type,
               o.remark, o.color, o.sort_order, o.created_at, o.updated_at,
               COUNT(u.id) AS account_count,
               SUM(CASE WHEN u.id IS NOT NULL AND COALESCE(u.status, 0) != 1 THEN 1 ELSE 0 END) AS invalid_count
        FROM account_owners o
        LEFT JOIN account_owner_bindings b ON b.owner_id = o.id
        LEFT JOIN user_info u ON u.id = b.account_id
        GROUP BY o.id
        ORDER BY o.sort_order ASC, o.id ASC
        """
    ).fetchall()

    owners = [
        {
            "id": int(r["id"]),
            "name": r["name"],
            "owner_type": r["owner_type"] or "personal",
            "remark": r["remark"] or "",
            "color": r["color"] or "#6366f1",
            "sort_order": int(r["sort_order"] or 0),
            "account_count": int(r["account_count"] or 0),
            "invalid_count": int(r["invalid_count"] or 0),
            "created_at": r["created_at"] or "",
            "updated_at": r["updated_at"] or "",
        }
        for r in owner_rows
    ]

    binding_rows = conn.execute(
        """
        SELECT b.account_id, b.owner_id, o.name AS owner_name,
               COALESCE(NULLIF(o.owner_type, ''), 'personal') AS owner_type,
               o.color AS owner_color
        FROM account_owner_bindings b
        JOIN account_owners o ON o.id = b.owner_id
        JOIN user_info u ON u.id = b.account_id
        """
    ).fetchall()

    bindings: dict[str, dict[str, Any]] = {}
    for br in binding_rows:
        bindings[str(br["account_id"])] = {
            "owner_id": int(br["owner_id"]),
            "owner_name": br["owner_name"],
            "owner_type": br["owner_type"] or "personal",
            "owner_color": br["owner_color"] or "#6366f1",
        }

    total_accounts = conn.execute("SELECT COUNT(*) FROM user_info").fetchone()[0]
    unbound_count = max(0, int(total_accounts) - len(bindings))

    return {
        "owners": owners,
        "bindings": bindings,
        "total_accounts": int(total_accounts),
        "unbound_count": unbound_count,
    }


@owners_bp.get("/owners")
def list_owners():
    with _connect() as conn:
        payload = build_owners_payload(conn)
        conn.commit()
    return _ok(payload)


@owners_bp.post("/owners")
def create_owner():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    remark = str(data.get("remark") or "").strip()
    if not name:
        return _err("人员姓名不能为空", 400)
    if len(name) > 40:
        return _err("人员姓名不能超过 40 个字符", 400)
    try:
        owner_type = _normalize_owner_type(data.get("owner_type"), default="personal")
    except ValueError as exc:
        return _err(str(exc), 400)

    now = datetime.now().isoformat()
    try:
        with _connect() as conn:
            color = _pick_color(conn, data.get("color"))
            cur = conn.execute(
                """
                INSERT INTO account_owners (name, owner_type, remark, color, sort_order, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (name, owner_type, remark, color, now, now),
            )
            owner_id = int(cur.lastrowid)
            conn.commit()
            row = conn.execute(
                "SELECT id, name, owner_type, remark, color, sort_order, created_at, updated_at FROM account_owners WHERE id = ?",
                (owner_id,),
            ).fetchone()
        return _ok(
            {
                **dict(row),
                "account_count": 0,
                "invalid_count": 0,
            },
            msg="人员创建成功",
        )
    except sqlite3.IntegrityError:
        return _err(f"人员「{name}」已存在", 400)


@owners_bp.put("/owners/<int:owner_id>")
def update_owner(owner_id: int):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    remark = str(data.get("remark") or "").strip()
    color = str(data.get("color") or "").strip()
    if not name:
        return _err("人员姓名不能为空", 400)
    if len(name) > 40:
        return _err("人员姓名不能超过 40 个字符", 400)

    now = datetime.now().isoformat()
    try:
        with _connect() as conn:
            existing = conn.execute(
                "SELECT id, owner_type, color FROM account_owners WHERE id = ?", (owner_id,)
            ).fetchone()
            if not existing:
                return _err("人员不存在", 404)
            try:
                owner_type = _normalize_owner_type(
                    data.get("owner_type"),
                    default=(existing["owner_type"] or "personal"),
                )
            except ValueError as exc:
                return _err(str(exc), 400)
            conn.execute(
                """
                UPDATE account_owners
                SET name = ?, owner_type = ?, remark = ?, color = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, owner_type, remark, color or existing["color"] or "#6366f1", now, owner_id),
            )
            conn.commit()
        return _ok(
            {"id": owner_id, "name": name, "owner_type": owner_type, "remark": remark},
            msg="人员信息已更新",
        )
    except sqlite3.IntegrityError:
        return _err(f"人员「{name}」已存在", 400)


@owners_bp.delete("/owners/<int:owner_id>")
def delete_owner(owner_id: int):
    """删除人员：仅解除其名下账号的归属绑定，绝不删除平台账号和 Cookie。"""
    with _connect() as conn:
        existing = conn.execute(
            "SELECT id, name FROM account_owners WHERE id = ?", (owner_id,)
        ).fetchone()
        if not existing:
            return _err("人员不存在", 404)
        unbound = conn.execute(
            "DELETE FROM account_owner_bindings WHERE owner_id = ?", (owner_id,)
        ).rowcount
        conn.execute("DELETE FROM account_owners WHERE id = ?", (owner_id,))
        conn.commit()
    return _ok(
        {"id": owner_id, "unbound_accounts": unbound},
        msg=f"已删除「{existing['name']}」，名下 {unbound} 个账号已回到未绑定状态",
    )


@owners_bp.put("/owners/<int:owner_id>/accounts")
def bind_accounts_to_owner(owner_id: int):
    """将一批账号绑定到指定人员（支持覆盖转移已有归属）。

    Body:
        account_ids: list[int]
        mode: "add" (默认，追加/转移绑定) | "replace" (以本次列表全量覆盖该人名下绑定)
    """
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("account_ids")
    mode = (data.get("mode") or "add").strip()
    if not isinstance(raw_ids, list):
        return _err("account_ids 必须是列表", 400)

    acc_ids = [int(x) for x in raw_ids if str(x).isdigit()]
    now = datetime.now().isoformat()

    with _connect() as conn:
        owner = conn.execute(
            "SELECT id, name FROM account_owners WHERE id = ?", (owner_id,)
        ).fetchone()
        if not owner:
            return _err("目标人员不存在", 404)

        if mode == "replace":
            conn.execute("DELETE FROM account_owner_bindings WHERE owner_id = ?", (owner_id,))

        bound = 0
        for aid in acc_ids:
            exists = conn.execute("SELECT 1 FROM user_info WHERE id = ?", (aid,)).fetchone()
            if not exists:
                continue
            conn.execute(
                """
                INSERT INTO account_owner_bindings (account_id, owner_id, bound_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    bound_at = excluded.bound_at
                """,
                (aid, owner_id, now),
            )
            bound += 1
        conn.commit()

    return _ok(
        {"owner_id": owner_id, "bound_count": bound},
        msg=f"已绑定 {bound} 个账号到「{owner['name']}」",
    )


@owners_bp.put("/accounts/<int:account_id>/owner")
def set_account_owner(account_id: int):
    """设置、切换或解绑单个账号的拥有者（owner_id 为 null/空表示解绑）。"""
    data = request.get_json(silent=True) or {}
    owner_id = data.get("owner_id")

    with _connect() as conn:
        acc = conn.execute(
            "SELECT id, userName FROM user_info WHERE id = ?", (account_id,)
        ).fetchone()
        if not acc:
            return _err("账号不存在", 404)

        if owner_id is None or owner_id == "":
            conn.execute("DELETE FROM account_owner_bindings WHERE account_id = ?", (account_id,))
            conn.commit()
            return _ok({"account_id": account_id, "owner_id": None}, msg="已解除账号归属绑定")

        try:
            oid = int(owner_id)
        except (TypeError, ValueError):
            return _err("owner_id 无效", 400)

        owner = conn.execute(
            "SELECT id, name FROM account_owners WHERE id = ?", (oid,)
        ).fetchone()
        if not owner:
            return _err("目标人员不存在", 404)

        conn.execute(
            """
            INSERT INTO account_owner_bindings (account_id, owner_id, bound_at)
            VALUES (?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                owner_id = excluded.owner_id,
                bound_at = excluded.bound_at
            """,
            (account_id, oid, datetime.now().isoformat()),
        )
        conn.commit()

    return _ok(
        {"account_id": account_id, "owner_id": oid, "owner_name": owner["name"]},
        msg=f"已将「{acc['userName']}」绑定给「{owner['name']}」",
    )


@owners_bp.put("/accounts/batch/owner")
def set_batch_accounts_owner():
    """批量设置或解绑多个账号的拥有者。"""
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("account_ids") or []
    owner_id = data.get("owner_id")
    if not isinstance(raw_ids, list) or not raw_ids:
        return _err("请至少选择一个账号", 400)

    acc_ids = [int(x) for x in raw_ids if str(x).isdigit()]
    now = datetime.now().isoformat()

    with _connect() as conn:
        if owner_id is None or owner_id == "":
            placeholders = ",".join("?" * len(acc_ids))
            conn.execute(
                f"DELETE FROM account_owner_bindings WHERE account_id IN ({placeholders})",
                acc_ids,
            )
            conn.commit()
            return _ok({"count": len(acc_ids), "owner_id": None}, msg=f"已解除 {len(acc_ids)} 个账号的归属绑定")

        try:
            oid = int(owner_id)
        except (TypeError, ValueError):
            return _err("owner_id 无效", 400)

        owner = conn.execute(
            "SELECT id, name FROM account_owners WHERE id = ?", (oid,)
        ).fetchone()
        if not owner:
            return _err("目标人员不存在", 404)

        count = 0
        for aid in acc_ids:
            if not conn.execute("SELECT 1 FROM user_info WHERE id = ?", (aid,)).fetchone():
                continue
            conn.execute(
                """
                INSERT INTO account_owner_bindings (account_id, owner_id, bound_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    bound_at = excluded.bound_at
                """,
                (aid, oid, now),
            )
            count += 1
        conn.commit()

    return _ok(
        {"count": count, "owner_id": oid, "owner_name": owner["name"]},
        msg=f"已将 {count} 个账号绑定给「{owner['name']}」",
    )
