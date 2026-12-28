#!/usr/bin/env python3
"""将本地 SQLite（data/db/database.db）与本地 Cookie（data/cookiesFile/）迁移到服务器 PostgreSQL 17。

用法：
    # 1. 清空服务器旧数据并把远程电脑全量数据导入、绑定到指定用户名（推荐）：
    backend/.venv/Scripts/python.exe scripts/migrate_sqlite_to_pg.py --reset --user 电脑A

    # 2. 增量幂等导入（不清空，不覆盖已有主键）：
    backend/.venv/Scripts/python.exe scripts/migrate_sqlite_to_pg.py --user 电脑A
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from conf import BASE_DIR
import db as _db
from init_db import init_database, migrate_database

# 按外键父子依赖排序
TABLE_ORDER = [
    "user_info",
    "tags",
    "account_tags",
    "account_owners",
    "account_owner_bindings",
    "settings",
    "file_records",
    "image_records",
    "materials",
    "drafts",
    "image_drafts",
    "publish_batches",
    "publish_details",
    "publish_work_stats",
    "upload_sessions",
    "upload_chunks",
    "guanghe_runs",
    "guanghe_items",
    "tencent_image_assets",
    "tencent_batch_runs",
    "tencent_batch_tasks",
    "tencent_account_daily_quotas",
    "tencent_autopilot_daily_slots",
]

# 需要写入 workspace_user 字段的表（按用户名隔离）
WORKSPACE_SCOPED_TABLES = {
    "tags",
    "account_owners",
    "materials",
    "drafts",
    "image_drafts",
    "publish_batches",
    "publish_details",
    "guanghe_runs",
    "tencent_batch_runs",
}

IDENTITY_TABLES = [
    ("user_info", "id"),
    ("file_records", "id"),
    ("drafts", "id"),
    ("tags", "id"),
    ("publish_work_stats", "id"),
    ("account_owners", "id"),
]

# PG 中为 TIMESTAMP 类型的列（SQLite 中空字符串 "" 需转为 NULL）
TIMESTAMP_COLS = {
    "upload_time",
    "created_at",
    "updated_at",
    "started_at",
    "finished_at",
    "uploaded_at",
    "captured_at",
}

# 以下表中的时间列在 schema 中保持 TEXT，无需转换
TEXT_TIME_TABLES = {
    "account_owners",
    "account_owner_bindings",
    "tencent_image_assets",
    "tencent_batch_runs",
    "tencent_batch_tasks",
    "tencent_account_daily_quotas",
    "tencent_autopilot_daily_slots",
}


def reset_pg_tables(dst) -> None:
    """清空服务器 PG17 中的所有业务表数据（保留表结构，供单数据源干净重导）。"""
    all_tables = list(TABLE_ORDER) + ["account_cookies", "account_workspaces", "app_users"]
    existing = [t for t in all_tables if _db.table_exists(dst, t)]
    if existing:
        dst.execute(f"TRUNCATE TABLE {', '.join(existing)} RESTART IDENTITY CASCADE")
        dst.commit()
        print(f"  - 已清空 {len(existing)} 张表数据并重置自增序列")


def migrate_sqlite_to_pg(sqlite_path: Path, workspace_user: str = "", reset: bool = False) -> None:
    if not _db.is_postgres():
        raise RuntimeError(
            "当前未处于 PostgreSQL 模式！请确认根目录 .env 中 SAU_DB_MODE=postgres 且已配置 DATABASE_URL。"
        )
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"未找到本地 SQLite 文件: {sqlite_path}")

    ws_user = (workspace_user or "").strip()

    print(f"[1/5] 初始化服务器 PostgreSQL 17 表结构 ({_db.get_db_status_summary()}) ...")
    init_database()
    migrate_database()

    src = sqlite3.connect(str(sqlite_path))
    src.row_factory = sqlite3.Row
    src_tables = {
        r[0]
        for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }

    with _db.connect() as dst:
        if reset:
            print("[1.5/5] 正在清空服务器旧数据 (--reset) ...")
            reset_pg_tables(dst)

        if ws_user:
            _db.upsert_app_user(ws_user)
            _db.save_local_workspace_user(ws_user)
            print(f"[工作区] 本次导入的数据将全部绑定到用户名: 「{ws_user}」")

        print(f"[2/5] 从 {sqlite_path} 迁移数据到 PostgreSQL 17 ...")
        for tbl in TABLE_ORDER:
            if tbl not in src_tables or not _db.table_exists(dst, tbl):
                continue

            src_cols = [r[1] for r in src.execute(f"PRAGMA table_info({tbl})").fetchall()]
            dst_cols_lower = {c.lower(): c for c in _db.get_table_columns(dst, tbl)}
            common_cols = [c for c in src_cols if c.lower() in dst_cols_lower]
            if not common_cols:
                continue

            inject_ws_col = (
                bool(ws_user)
                and tbl in WORKSPACE_SCOPED_TABLES
                and "workspace_user" in dst_cols_lower
                and "workspace_user" not in {c.lower() for c in common_cols}
            )
            insert_cols = common_cols + (["workspace_user"] if inject_ws_col else [])

            rows = src.execute(
                f"SELECT {', '.join(common_cols)} FROM {tbl}"
            ).fetchall()
            if not rows:
                print(f"  - {tbl}: 0 行（跳过）")
                continue

            placeholders = ", ".join(["?"] * len(insert_cols))
            col_list = ", ".join(insert_cols)
            insert_sql = f"INSERT INTO {tbl} ({col_list}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"

            inserted = 0
            for row in rows:
                vals = []
                for idx, col in enumerate(common_cols):
                    v = row[idx]
                    if (
                        tbl not in TEXT_TIME_TABLES
                        and col.lower() in TIMESTAMP_COLS
                        and isinstance(v, str)
                        and v.strip() == ""
                    ):
                        v = None
                    if ws_user and col.lower() == "workspace_user" and not v:
                        v = ws_user
                    vals.append(v)
                if inject_ws_col:
                    vals.append(ws_user)
                cur = dst.execute(insert_sql, tuple(vals))
                if cur.rowcount and cur.rowcount > 0:
                    inserted += cur.rowcount
            dst.commit()
            print(f"  - {tbl}: 源 {len(rows)} 行，新导入 {inserted} 行")

        print("[3/5] 同步自增主键序列 ...")
        for tbl, col in IDENTITY_TABLES:
            if not _db.table_exists(dst, tbl):
                continue
            dst.execute(
                f"SELECT setval(pg_get_serial_sequence('{tbl}', '{col}'), "
                f"COALESCE((SELECT MAX({col}) FROM {tbl}), 1), "
                f"(SELECT COUNT(*) > 0 FROM {tbl}))"
            )
        dst.commit()

        print("[4/5] 同步本地账号 Cookie 文件并绑定账号工作区 ...")
        acc_rows = dst.execute("SELECT id, filePath, userName FROM user_info").fetchall()
        synced_cookies = 0
        bound_accounts = 0
        for acc in acc_rows:
            acc_id, cookie_file, nick = acc[0], acc[1], acc[2]
            if ws_user:
                _db.bind_account_workspace(acc_id, username=ws_user)
                bound_accounts += 1
            if not cookie_file:
                continue
            cookie_path = BASE_DIR / "cookiesFile" / cookie_file
            if cookie_path.is_file():
                _db.save_cookie_to_db(cookie_file, account_id=acc_id)
                synced_cookies += 1
                print(f"  - 已同步账号 Cookie: id={acc_id} ({nick}) -> {cookie_file}")
            else:
                print(f"  - 本地未找到 Cookie 文件（跳过）: id={acc_id} ({nick}) -> {cookie_file}")

    src.close()
    print(f"[5/5] 迁移完成！共同步 {synced_cookies} 个账号 Cookie，绑定 {bound_accounts} 个账号到用户「{ws_user or '未指定'}」。")


def main():
    parser = argparse.ArgumentParser(description="将本地 SQLite 数据迁移到服务器 PostgreSQL 17")
    parser.add_argument(
        "--sqlite",
        default=str(BASE_DIR / "db" / "database.db"),
        help="本地 SQLite 文件路径（默认 data/db/database.db）",
    )
    parser.add_argument(
        "--user",
        default="",
        help="将导入的账号/草稿/素材/历史/标签/人员全部绑定到指定用户名（如：电脑A）",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="导入前清空服务器 PG17 所有表数据（用于以某台电脑的全量数据覆盖初始化）",
    )
    args = parser.parse_args()
    migrate_sqlite_to_pg(Path(args.sqlite), workspace_user=args.user, reset=args.reset)


if __name__ == "__main__":
    main()
