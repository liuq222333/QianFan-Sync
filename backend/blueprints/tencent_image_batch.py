# -*- coding: utf-8 -*-
"""腾讯文档批量图文发布 Blueprint（/api/tencent-batch）。

支持：
- L1 匿名拉取腾讯文档《图文IP文案》并预览有效行
- 自动勾选目标平台（抖音/小红书/知乎/百家号）下所有已登录有效账号
- 策略 B（全量广播：默认，适合测试与全账号分发）与策略 A（同平台轮询均分）
- 自动下载 docimg 内嵌配图入库本地 materials（带 URL 缓存去重）
- 抖音/小红书走 publish_image，知乎/百家号自动拼装富文本 HTML 走 publish_article
- 复用全局 publish_executor 单线程串行执行，支持取消、失败重试、进度追踪
- 结合 work_stats_sync 与独立 Edge 持久化会话回写发布账号与发布链接到腾讯文档
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from flask import Blueprint, Response, jsonify, request

from conf import BASE_DIR
import db as _db
from impl.registry import get_platform
from services import publish_executor
from services.article_cover import prepare_article_cover
from services.platform_ai_rewrite import (
    AIRewriteBlockedError,
    review_and_rewrite_for_platform,
)
from services.tencent_sheet import (
    DEFAULT_XHS_BLOCK_KEYWORDS,
    PLATFORM_SHEET_COLUMNS,
    TencentSheetError,
    build_article_html,
    download_docimg,
    evaluate_xhs_eligibility,
    load_sheet_snapshot,
    normalize_sheet_url,
    normalize_xhs_keywords,
    parse_content_rows,
    parse_topics,
)
from services.tencent_writer import check_auth, open_login_window, write_cells_by_code
from storage import get_storage, resolve_material_path
from util._logger import get_channel_logger

logger = get_channel_logger("tencent_batch")

tencent_batch_bp = Blueprint("tencent_batch", __name__, url_prefix="/api/tencent-batch")

DB_PATH = BASE_DIR / "db" / "database.db"
SETTING_SHEET_URL_KEY = "tencent_batch_sheet_url"
SETTING_FIFO_PERSONAL_KEY = "tencent_batch_fifo_personal"
SETTING_FIFO_ENTERPRISE_KEY = "tencent_batch_fifo_enterprise"
SETTING_AUTOPILOT_CFG_KEY = "tencent_batch_autopilot_config"
SETTING_XHS_BLOCK_KEYWORDS_KEY = "tencent_batch_xhs_block_keywords"
SETTING_EXCLUDED_ACCOUNTS_KEY = "tencent_batch_excluded_account_ids"
SETTING_OWNER_LAST_XHS_BUCKET_KEY = "tencent_batch_owner_last_xhs_bucket"
SETTING_WRITEBACK_MASTER_KEY = "tencent_writeback_master_node"
DEFAULT_SHEET_URL = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
_DRY_RUN_SENTINEL = "演练模式未实际发布"
_AUTO_WRITEBACK_POLL_SECONDS = 90
_AUTO_WRITEBACK_FAILED_RETRY_SECONDS = 600
_AUTOPILOT_MAX_FAILS_PER_DAY = 2
_RAMP_DAYS_PER_WEEK = 6
_ROW_CLAIM_LEASE_MINUTES = 30
_SHEET_CACHE_TTL_SECONDS = 180
_TIME_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

# 当前项目支持图文/文章发布的全部 11 个平台
SUPPORTED_PLATFORMS: dict[str, dict[str, Any]] = {
    "douyin": {
        "key": "douyin",
        "id": 3,
        "name": "抖音",
        "mode": "image",
        "min_title": 1,
        "max_title": 20,
        "max_tags": 5,
        "supports_list_works": True,
    },
    "xiaohongshu": {
        "key": "xiaohongshu",
        "id": 1,
        "name": "小红书",
        "mode": "image",
        "min_title": 1,
        "max_title": 20,
        "max_tags": 10,
        "supports_list_works": True,
    },
    "zhihu": {
        "key": "zhihu",
        "id": 14,
        "name": "知乎",
        "mode": "article",
        "min_title": 1,
        "max_title": 100,
        "max_tags": 3,
        "supports_list_works": True,
    },
    "baijiahao": {
        "key": "baijiahao",
        "id": 6,
        "name": "百家号",
        "mode": "article",
        "min_title": 2,
        "max_title": 64,
        "max_tags": 0,
        "supports_list_works": True,
    },
    "kuaishou": {
        "key": "kuaishou",
        "id": 4,
        "name": "快手",
        "mode": "image",
        "min_title": 1,
        "max_title": 30,
        "max_tags": 4,
        "supports_list_works": True,
    },
    "toutiao": {
        "key": "toutiao",
        "id": 13,
        "name": "今日头条",
        "mode": "article",
        "min_title": 2,
        "max_title": 30,
        "max_tags": 0,
        "supports_list_works": True,
    },
    "dayu": {
        "key": "dayu",
        "id": 21,
        "name": "大鱼号",
        "mode": "article",
        "min_title": 5,
        "max_title": 50,
        "max_tags": 0,
        "supports_list_works": True,
    },
    "csdn": {
        "key": "csdn",
        "id": 15,
        "name": "CSDN",
        "mode": "article",
        "min_title": 5,
        "max_title": 100,
        "max_tags": 6,
        "supports_list_works": True,
    },
    "weixin_gzh": {
        "key": "weixin_gzh",
        "id": 17,
        "name": "微信公众号",
        "mode": "article",
        "min_title": 1,
        "max_title": 64,
        "max_tags": 0,
        "supports_list_works": True,
    },
    "weibo": {
        "key": "weibo",
        "id": 11,
        "name": "微博",
        "mode": "image",
        "min_title": 1,
        "max_title": 32,
        "max_tags": 5,
        "supports_list_works": True,
    },
    "alipay": {
        "key": "alipay",
        "id": 12,
        "name": "支付宝",
        "mode": "image",
        "min_title": 1,
        "max_title": 30,
        "max_tags": 5,
        "supports_list_works": False,
    },
    "bilibili": {
        "key": "bilibili",
        "id": 5,
        "name": "B站",
        "mode": "article",
        "min_title": 1,
        "max_title": 30,
        "max_tags": 1,
        "supports_list_works": True,
        "fixed_daily_limit": 1,
    },
    "sohu": {
        "key": "sohu",
        "id": 22,
        "name": "搜狐号",
        "mode": "article",
        "min_title": 5,
        "max_title": 72,
        "max_tags": 0,
        "supports_list_works": True,
    },
}

_PLATFORM_ID_TO_KEY = {cfg["id"]: key for key, cfg in SUPPORTED_PLATFORMS.items()}

_state_lock = threading.Lock()
_initialized = False
_cancel_events: dict[str, threading.Event] = {}
_auto_wb_started = False
_auto_wb_paused_auth = False
_auto_wb_last_msg = ""
_auto_wb_failed_retry_after: dict[str, float] = {}

# 连续自动托管（Auto-Pilot）运行时状态：服务重启后默认 running=False，需人工点击启动
_autopilot_lock = threading.Lock()
_autopilot_wakeup = threading.Event()
_autopilot_thread_started = False
_autopilot_state: dict[str, Any] = {
    "running": False,
    "phase": "stopped",
    "workspace_user": "",
    "next_run_at": "",
    "between_owners_ready_at": "",
    "force_next_now": False,
    "last_run_id": "",
    "last_row_code": "",
    "last_owner_name": "",
    "last_finished_at": "",
    "message": "已停止（点击「开启连续自动托管」后启动）",
}


def _get_scope_key(ws_user: str | None = None) -> str:
    """返回当前设备/工作区的隔离键（用于时间槽、FIFO 队列、托管配置隔离）：
    - 显式处于工作区上下文时优先取 workspace_user（即使多台电脑主机名相同也不会冲突）
    - PG17 后台线程若未设置线程上下文，回退到本机保存的 workspace_user 或 node_id
    - SQLite 单机无工作区时返回空串，100% 兼容存量单机数据
    """
    u = (ws_user if ws_user is not None else _db.get_workspace_user()).strip()
    if u:
        return u
    if _db.is_postgres():
        saved = _db.get_saved_workspace_user()
        return saved or _db.get_node_id()
    return ""


def _get_worker_id(ws_user: str | None = None) -> str:
    """返回全局唯一执行节点标识（如 'PC1@OFFICE-WIN10'），用于多机并行任务归属与回写主节点识别。"""
    node = _db.get_node_id()
    u = (ws_user if ws_user is not None else _db.get_workspace_user()).strip()
    if not u and _db.is_postgres():
        u = _db.get_saved_workspace_user()
    if u:
        return f"{u}@{node}"
    return node if _db.is_postgres() else ""


def _scoped_setting_key(base_key: str, ws_user: str | None = None) -> str:
    scope = _get_scope_key(ws_user)
    return f"{base_key}::{scope}" if scope else base_key


def _connect():
    return _db.connect(DB_PATH, timeout=15, row_factory=sqlite3.Row)


def ensure_tables() -> None:
    """幂等创建腾讯文档批量图文发布所需的轻量账本表（兼容 SQLite 与 PG17）。"""
    with _connect() as conn:
        is_pg = getattr(conn, "is_postgres", False)
        seq_col = "seq BIGSERIAL," if is_pg else ""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_image_assets (
                url TEXT PRIMARY KEY,
                material_id TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                width INTEGER DEFAULT 0,
                height INTEGER DEFAULT 0,
                created_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_batch_runs (
                id TEXT PRIMARY KEY,
                sheet_url TEXT NOT NULL,
                sheet_title TEXT DEFAULT '',
                strategy TEXT NOT NULL DEFAULT 'broadcast',
                html_layout TEXT NOT NULL DEFAULT 'interleave',
                dry_run INTEGER NOT NULL DEFAULT 0,
                auto_writeback INTEGER NOT NULL DEFAULT 1,
                interval_seconds INTEGER NOT NULL DEFAULT 5,
                status TEXT NOT NULL DEFAULT 'queued',
                total_tasks INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                message TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                worker_id TEXT DEFAULT '',
                workspace_user TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS tencent_batch_tasks (
                {seq_col}
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                sheet_url TEXT NOT NULL,
                row_code TEXT NOT NULL,
                content_hash TEXT DEFAULT '',
                title TEXT DEFAULT '',
                content TEXT DEFAULT '',
                topics_raw TEXT DEFAULT '',
                images_json TEXT DEFAULT '[]',
                platform TEXT NOT NULL,
                account_id INTEGER NOT NULL,
                account_name TEXT NOT NULL DEFAULT '',
                account_file TEXT NOT NULL DEFAULT '',
                batch_id TEXT DEFAULT '',
                detail_id TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT DEFAULT '',
                publish_url TEXT DEFAULT '',
                writeback_status TEXT NOT NULL DEFAULT 'none',
                writeback_error TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                started_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tbt_run ON tencent_batch_tasks(run_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tbt_code_platform ON tencent_batch_tasks(row_code, platform, account_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_account_daily_quotas (
                day TEXT NOT NULL,
                account_id INTEGER NOT NULL,
                sent_days INTEGER NOT NULL DEFAULT 0,
                week_stage INTEGER NOT NULL DEFAULT 1,
                min_limit INTEGER NOT NULL DEFAULT 1,
                max_limit INTEGER NOT NULL DEFAULT 3,
                daily_limit INTEGER NOT NULL DEFAULT 2,
                created_at TEXT DEFAULT '',
                PRIMARY KEY (day, account_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_autopilot_daily_slots (
                id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                worker_id TEXT NOT NULL DEFAULT '',
                slot_index INTEGER NOT NULL DEFAULT 0,
                scheduled_at TEXT NOT NULL,
                window_type TEXT NOT NULL DEFAULT 'primary',
                window_index INTEGER NOT NULL DEFAULT 0,
                owner_id INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                run_id TEXT DEFAULT '',
                row_code TEXT DEFAULT '',
                owner_name TEXT DEFAULT '',
                note TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                executed_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_row_claims (
                sheet_url TEXT NOT NULL,
                row_code TEXT NOT NULL,
                owner_id INTEGER,
                owner_name TEXT DEFAULT '',
                worker_id TEXT NOT NULL DEFAULT '',
                workspace_user TEXT NOT NULL DEFAULT '',
                run_id TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'claimed',
                claimed_at TEXT DEFAULT '',
                lease_expires_at TEXT DEFAULT '',
                PRIMARY KEY (sheet_url, row_code)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trc_sheet_status ON tencent_row_claims(sheet_url, status)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_sheet_cache (
                sheet_url TEXT PRIMARY KEY,
                sheet_meta_json TEXT NOT NULL DEFAULT '{}',
                rows_json TEXT NOT NULL DEFAULT '[]',
                skipped_empty INTEGER NOT NULL DEFAULT 0,
                fetched_at TEXT NOT NULL DEFAULT '',
                fetched_by TEXT NOT NULL DEFAULT ''
            )
            """
        )
        # 存量库平滑迁移
        for tbl, col_name, col_def in (
            ("tencent_batch_runs", "dispatch_mode", "TEXT NOT NULL DEFAULT 'auto_fifo'"),
            ("tencent_batch_runs", "interval_jitter_seconds", "INTEGER NOT NULL DEFAULT 0"),
            ("tencent_batch_runs", "worker_id", "TEXT DEFAULT ''"),
            ("tencent_batch_runs", "workspace_user", "TEXT NOT NULL DEFAULT ''"),
            ("tencent_batch_tasks", "owner_id", "INTEGER"),
            ("tencent_batch_tasks", "owner_name", "TEXT DEFAULT ''"),
            ("tencent_batch_tasks", "owner_type", "TEXT DEFAULT ''"),
            ("tencent_batch_tasks", "content_category", "TEXT DEFAULT ''"),
            ("tencent_batch_tasks", "assign_source", "TEXT DEFAULT ''"),
            ("tencent_autopilot_daily_slots", "worker_id", "TEXT NOT NULL DEFAULT ''"),
            ("tencent_autopilot_daily_slots", "owner_id", "INTEGER"),
            ("tencent_autopilot_daily_slots", "window_index", "INTEGER NOT NULL DEFAULT 0"),
        ):
            _db.add_column_if_missing(conn, tbl, col_name, col_def)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tads_day ON tencent_autopilot_daily_slots(day, scheduled_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tads_day_worker ON tencent_autopilot_daily_slots(day, worker_id, scheduled_at)"
        )
        conn.commit()


def _recover_interrupted_runs() -> None:
    """服务重启后将本机中断的 queued/running 批次标记为 failed，并释放其行认领锁，防止锁死新批次。"""
    now = datetime.now().isoformat()
    with _connect() as conn:
        if getattr(conn, "is_postgres", False):
            node_id = _db.get_node_id()
            worker_id = _get_worker_id()
            candidates = sorted({x for x in (node_id, worker_id) if x})
            ph_w = ",".join("?" * len(candidates))
            run_ids = [
                r["id"]
                for r in conn.execute(
                    f"SELECT id FROM tencent_batch_runs"
                    f" WHERE status IN ('queued', 'running')"
                    f" AND (COALESCE(worker_id, '') = '' OR worker_id IN ({ph_w}))",
                    candidates,
                ).fetchall()
            ]
            if run_ids:
                ph = ",".join("?" * len(run_ids))
                conn.execute(
                    f"UPDATE tencent_batch_tasks"
                    f" SET status = 'failed', error_message = '服务重启导致任务中断', finished_at = ?"
                    f" WHERE run_id IN ({ph}) AND status IN ('pending', 'running')",
                    (now, *run_ids),
                )
                conn.execute(
                    f"UPDATE tencent_batch_runs"
                    f" SET status = 'failed', message = '服务重启导致批次中断', finished_at = ?"
                    f" WHERE id IN ({ph})",
                    (now, *run_ids),
                )
                conn.execute(
                    f"UPDATE tencent_autopilot_daily_slots"
                    f" SET status = 'skipped', note = '服务重启导致任务中断'"
                    f" WHERE status = 'running' AND run_id IN ({ph})",
                    run_ids,
                )
                conn.execute(
                    f"DELETE FROM tencent_row_claims WHERE status = 'claimed' AND run_id IN ({ph})",
                    run_ids,
                )
        else:
            conn.execute(
                """
                UPDATE tencent_batch_tasks
                SET status = 'failed', error_message = '服务重启导致任务中断', finished_at = ?
                WHERE status IN ('pending', 'running')
                """,
                (now,),
            )
            conn.execute(
                """
                UPDATE tencent_batch_runs
                SET status = 'failed', message = '服务重启导致批次中断', finished_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (now,),
            )
            conn.execute(
                """
                UPDATE tencent_autopilot_daily_slots
                SET status = 'skipped', note = '服务重启导致任务中断'
                WHERE status = 'running'
                """
            )
            conn.execute("DELETE FROM tencent_row_claims WHERE status = 'claimed'")
        conn.commit()


@tencent_batch_bp.before_request
def _init_once():
    global _initialized
    if _initialized:
        return
    with _state_lock:
        if not _initialized:
            ensure_tables()
            _recover_interrupted_runs()
            _start_auto_writeback_daemon()
            _initialized = True


def _ok(data: Any = None, msg: str = "ok"):
    return jsonify({"code": 200, "msg": msg, "data": data})


def _err(msg: str, status: int = 400):
    return jsonify({"code": status, "msg": msg}), status


def _get_saved_sheet_url(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (SETTING_SHEET_URL_KEY,)
    ).fetchone()
    return (row["value"] if row and row["value"] else DEFAULT_SHEET_URL)


def _save_sheet_url(conn: sqlite3.Connection, url: str) -> None:
    conn.execute(
        """
        INSERT INTO settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (SETTING_SHEET_URL_KEY, url, datetime.now().isoformat()),
    )


def _read_setting_json(conn, key: str, default: Any) -> Any:
    if not _db.table_exists(conn, "settings"):
        return default
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    except _db.OperationalError:
        return default
    if not row or not row["value"]:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return default


def _write_setting_json(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        """
        INSERT INTO settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, json.dumps(value, ensure_ascii=False), datetime.now().isoformat()),
    )


def _read_scoped_setting_json(conn, base_key: str, default: Any) -> Any:
    """按当前设备/工作区读取隔离配置，若未配置则兼容回退读取旧全局键。"""
    skey = _scoped_setting_key(base_key)
    val = _read_setting_json(conn, skey, None)
    if val is not None:
        return val
    if skey != base_key:
        fallback = _read_setting_json(conn, base_key, None)
        if fallback is not None:
            return fallback
    return default


def _write_scoped_setting_json(conn, base_key: str, value: Any) -> None:
    _write_setting_json(conn, _scoped_setting_key(base_key), value)


# ---------------------------------------------------------------------------
# 多设备 PG17 协作：行级原子认领锁 + 共享表格缓存 + 单点回写主节点
# ---------------------------------------------------------------------------

def _get_writeback_master_node(conn) -> str:
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (SETTING_WRITEBACK_MASTER_KEY,)
        ).fetchone()
    except _db.OperationalError:
        return ""
    return (row["value"] or "").strip() if row else ""


def _set_writeback_master_node(conn, worker_id: str) -> None:
    conn.execute(
        """
        INSERT INTO settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (SETTING_WRITEBACK_MASTER_KEY, (worker_id or "").strip(), datetime.now().isoformat()),
    )


def _is_this_node_writeback_master(conn, ws_user: str | None = None) -> tuple[bool, str, str]:
    """判断本机是否为负责腾讯文档回写的主节点，返回 (is_master, current_worker_id, configured_master_id)。

    - SQLite 单机模式：始终返回 True（本机即主节点）
    - PG17 多机模式：仅在 settings 中登记的唯一主节点执行后台自动回写（也可由环境变量 SAU_TENCENT_WRITEBACK=1 自动登记）
    """
    if not getattr(conn, "is_postgres", False) and not _db.is_postgres():
        return True, _get_worker_id(ws_user), ""
    cur_wid = _get_worker_id(ws_user) or _db.get_node_id()
    master = _get_writeback_master_node(conn)
    if not master:
        env_flag = (os.environ.get("SAU_TENCENT_WRITEBACK") or "").strip().lower()
        if env_flag in ("1", "true", "yes", "on"):
            _set_writeback_master_node(conn, cur_wid)
            conn.commit()
            master = cur_wid
    return bool(master and master == cur_wid), cur_wid, master


def _find_active_local_run(conn) -> Any:
    """检查当前电脑（而非其他电脑）是否已有正在执行或排队的批量图文批次。"""
    if getattr(conn, "is_postgres", False) or _db.is_postgres():
        cur_wid = _get_worker_id()
        node_id = _db.get_node_id()
        candidates = sorted({x for x in (cur_wid, node_id) if x})
        if candidates:
            ph = ",".join("?" * len(candidates))
            return conn.execute(
                f"SELECT id, status FROM tencent_batch_runs"
                f" WHERE status IN ('queued', 'running') AND worker_id IN ({ph})"
                f" ORDER BY created_at DESC LIMIT 1",
                candidates,
            ).fetchone()
    return conn.execute(
        "SELECT id, status FROM tencent_batch_runs WHERE status IN ('queued', 'running') ORDER BY created_at DESC LIMIT 1"
    ).fetchone()


def _load_active_row_claims(
    conn,
    sheet_url: str,
    now_dt: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """加载该表格当前有效的行级认领记录（自动忽略租约已过期的僵尸 claimed）。"""
    if not _db.table_exists(conn, "tencent_row_claims"):
        return {}
    now_iso = (now_dt or datetime.now()).isoformat(timespec="seconds")
    rows = conn.execute(
        """
        SELECT row_code, owner_id, owner_name, worker_id, workspace_user,
               run_id, status, claimed_at, lease_expires_at
        FROM tencent_row_claims
        WHERE sheet_url = ?
        """,
        (sheet_url,),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        item = dict(r)
        if item["status"] == "claimed":
            exp = (item.get("lease_expires_at") or "").strip()
            if exp and exp <= now_iso:
                continue
        out[item["row_code"]] = item
    return out


def _is_row_blocked_by_claim(
    claim: dict[str, Any] | None,
    own_owner_names: set[str] | None = None,
    candidate_owner_name: str = "",
) -> tuple[bool, str]:
    """判断某行文案是否被其他电脑/归属人占用：
    - 处于活跃 claimed（发帖进行中）：所有其他电脑都跳过
    - 处于 done（已有正式发布归属）：仅允许原归属人补发缺漏平台，其他归属人/电脑跳过
    """
    if not claim:
        return False, ""
    st = claim.get("status") or ""
    holder = claim.get("owner_name") or claim.get("worker_id") or "其他设备"
    if st == "claimed":
        return True, f"正由 {claim.get('worker_id') or holder}（{holder}）发布中"
    if st == "done":
        c_owner = (claim.get("owner_name") or "").strip()
        if not c_owner:
            return False, ""
        if candidate_owner_name:
            if c_owner != candidate_owner_name:
                return True, f"已由「{c_owner}」认领发布"
            return False, ""
        if own_owner_names is not None and c_owner not in own_owner_names:
            return True, f"已由「{c_owner}」（其他电脑）认领发布"
    return False, ""


def _claim_row_atomic(
    conn,
    sheet_url: str,
    row_code: str,
    owner_id: int | None,
    owner_name: str,
    worker_id: str,
    workspace_user: str,
    run_id: str,
    now_dt: datetime | None = None,
) -> bool:
    """在当前事务中原子抢占 (sheet_url, row_code)，防止多台电脑同时领到同一行文案。"""
    now = now_dt or datetime.now()
    now_iso = now.isoformat(timespec="seconds")
    lease_iso = (now + timedelta(minutes=_ROW_CLAIM_LEASE_MINUTES)).isoformat(timespec="seconds")

    existing = conn.execute(
        """
        SELECT owner_name, worker_id, status, lease_expires_at
        FROM tencent_row_claims
        WHERE sheet_url = ? AND row_code = ?
        """,
        (sheet_url, row_code),
    ).fetchone()
    if existing:
        st = existing["status"]
        exp = (existing["lease_expires_at"] or "").strip()
        if st == "claimed" and (not exp or exp > now_iso) and existing["worker_id"] != worker_id:
            return False
        if st == "done" and (existing["owner_name"] or "").strip() and existing["owner_name"].strip() != (owner_name or "").strip():
            return False

    conn.execute(
        """
        INSERT INTO tencent_row_claims
            (sheet_url, row_code, owner_id, owner_name, worker_id, workspace_user,
             run_id, status, claimed_at, lease_expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?)
        ON CONFLICT(sheet_url, row_code) DO UPDATE SET
            owner_id = excluded.owner_id,
            owner_name = excluded.owner_name,
            worker_id = excluded.worker_id,
            workspace_user = excluded.workspace_user,
            run_id = excluded.run_id,
            status = 'claimed',
            claimed_at = excluded.claimed_at,
            lease_expires_at = excluded.lease_expires_at
        """,
        (
            sheet_url,
            row_code,
            owner_id,
            owner_name or "",
            worker_id or "",
            workspace_user or "",
            run_id,
            now_iso,
            lease_iso,
        ),
    )
    return True


def _sync_autopilot_slot_for_run(
    conn,
    run_id: str,
    slot_status: str,
    note: str = "",
) -> None:
    """将批次运行/取消/恢复/完成状态同步回对应的今日定时时间槽（如存在）。"""
    if not run_id or not _db.table_exists(conn, "tencent_autopilot_daily_slots"):
        return
    conn.execute(
        "UPDATE tencent_autopilot_daily_slots SET status = ?, note = ? WHERE run_id = ?",
        (slot_status, note, run_id),
    )


def _reclaim_rows_for_retry(
    conn,
    run_row: dict[str, Any],
    task_rows: list[dict[str, Any]],
) -> tuple[bool, str]:
    """恢复/重试已失败或已取消任务前，在正式模式下重新抢占行级锁，避免多机并发重复发同一稿件。"""
    if bool(run_row.get("dry_run")) or not _db.table_exists(conn, "tencent_row_claims"):
        return True, ""
    cur_wid = _get_worker_id()
    cur_ws = _get_scope_key()
    sheet_url = run_row.get("sheet_url") or ""
    run_id = run_row.get("id") or ""
    claimed_codes: set[str] = set()
    for t in task_rows:
        code = (t.get("row_code") or "").strip()
        if not code or code in claimed_codes:
            continue
        ok = _claim_row_atomic(
            conn=conn,
            sheet_url=sheet_url or (t.get("sheet_url") or ""),
            row_code=code,
            owner_id=t.get("owner_id"),
            owner_name=t.get("owner_name") or "",
            worker_id=cur_wid,
            workspace_user=cur_ws,
            run_id=run_id,
        )
        if not ok:
            return False, f"稿件 {code} 已被其他电脑或人员认领发布，无法恢复"
        claimed_codes.add(code)
    return True, ""


def _finalize_run_claims(conn, run_id: str, dry_run: bool) -> None:
    """批次结束或取消后更新行认领状态：有成功任务则标记 done，全失败/演练则释放认领。"""
    if not _db.table_exists(conn, "tencent_row_claims"):
        return
    if dry_run:
        conn.execute("DELETE FROM tencent_row_claims WHERE run_id = ?", (run_id,))
        return
    succ_codes = {
        r["row_code"]
        for r in conn.execute(
            "SELECT DISTINCT row_code FROM tencent_batch_tasks WHERE run_id = ? AND status = 'success'",
            (run_id,),
        ).fetchall()
    }
    claimed_rows = conn.execute(
        "SELECT sheet_url, row_code FROM tencent_row_claims WHERE run_id = ?",
        (run_id,),
    ).fetchall()
    for cr in claimed_rows:
        if cr["row_code"] in succ_codes:
            conn.execute(
                """
                UPDATE tencent_row_claims
                SET status = 'done', lease_expires_at = ''
                WHERE sheet_url = ? AND row_code = ? AND run_id = ?
                """,
                (cr["sheet_url"], cr["row_code"], run_id),
            )
        else:
            conn.execute(
                """
                DELETE FROM tencent_row_claims
                WHERE sheet_url = ? AND row_code = ? AND run_id = ? AND status = 'claimed'
                """,
                (cr["sheet_url"], cr["row_code"], run_id),
            )


def _reapply_xhs_classification(
    parsed: dict[str, Any],
    xhs_keywords: list[str],
) -> dict[str, Any]:
    """用最新小红书外站屏蔽词对缓存行快速重算分类与双池汇总（纯内存，无网络请求）。"""
    kw_list = normalize_xhs_keywords(xhs_keywords)
    summary = {
        "total_ok": 0,
        "total_blocked": 0,
        "personal_ok": 0,
        "personal_blocked": 0,
        "enterprise_ok": 0,
        "enterprise_blocked": 0,
        "unknown_ok": 0,
        "unknown_blocked": 0,
    }
    rows = parsed.get("rows") or []
    for row in rows:
        allowed, matched = evaluate_xhs_eligibility(
            title=row.get("title") or "",
            content=row.get("content") or "",
            topics_raw=row.get("topics_raw") or "",
            keywords=kw_list,
        )
        bucket = "ok" if allowed else "blocked"
        cat = str(row.get("content_category") or "")
        cat_bucket = "personal" if "软广" in cat else ("enterprise" if "硬广" in cat else "unknown")
        row["xhs_allowed"] = allowed
        row["xhs_block_keywords"] = matched
        row["xhs_bucket"] = bucket
        summary[f"total_{bucket}"] += 1
        summary[f"{cat_bucket}_{bucket}"] += 1
    parsed["xhs_pool_summary"] = summary
    parsed["xhs_block_keywords"] = kw_list
    return parsed


def _load_sheet_rows_cached(
    conn,
    clean_url: str,
    xhs_keywords: list[str],
    force_refresh: bool = False,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """优先读取 PG17 共享腾讯文档缓存（3 分钟 TTL），减少多台电脑重复拉取腾讯文档；
    过期或强制刷新时拉取最新表格并回写共享缓存供所有电脑复用。
    """
    now = now_dt or datetime.now()
    if not force_refresh and _db.table_exists(conn, "tencent_sheet_cache"):
        cached = conn.execute(
            """
            SELECT sheet_meta_json, rows_json, skipped_empty, fetched_at
            FROM tencent_sheet_cache
            WHERE sheet_url = ?
            """,
            (clean_url,),
        ).fetchone()
        if cached and cached["fetched_at"]:
            try:
                fetched_dt = datetime.fromisoformat(cached["fetched_at"])
                age = (now - fetched_dt).total_seconds()
                if 0 <= age <= _SHEET_CACHE_TTL_SECONDS:
                    parsed = {
                        "sheet": json.loads(cached["sheet_meta_json"] or "{}"),
                        "rows": json.loads(cached["rows_json"] or "[]"),
                        "skipped_empty": int(cached["skipped_empty"] or 0),
                        "from_cache": True,
                        "cache_fetched_at": cached["fetched_at"],
                    }
                    return _reapply_xhs_classification(parsed, xhs_keywords)
            except Exception:
                pass

    snap = load_sheet_snapshot(clean_url)
    parsed = parse_content_rows(snap, xhs_block_keywords=xhs_keywords)
    if _db.table_exists(conn, "tencent_sheet_cache"):
        now_iso = now.isoformat(timespec="seconds")
        conn.execute(
            """
            INSERT INTO tencent_sheet_cache
                (sheet_url, sheet_meta_json, rows_json, skipped_empty, fetched_at, fetched_by)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(sheet_url) DO UPDATE SET
                sheet_meta_json = excluded.sheet_meta_json,
                rows_json = excluded.rows_json,
                skipped_empty = excluded.skipped_empty,
                fetched_at = excluded.fetched_at,
                fetched_by = excluded.fetched_by
            """,
            (
                clean_url,
                json.dumps(parsed["sheet"], ensure_ascii=False),
                json.dumps(parsed["rows"], ensure_ascii=False),
                int(parsed.get("skipped_empty") or 0),
                now_iso,
                _get_worker_id() or _db.get_node_id(),
            ),
        )
        conn.commit()
    parsed["from_cache"] = False
    return parsed


def _resolve_category_owner_type(content_category: str) -> str | None:
    """内容分类 → 归属人属性：软广→personal，硬广→enterprise。"""
    cat = (content_category or "").strip()
    if "软广" in cat:
        return "personal"
    if "硬广" in cat:
        return "enterprise"
    return None


def _load_fifo_queues(
    conn: sqlite3.Connection,
    owners: list[dict[str, Any]],
) -> dict[str, list[int]]:
    """加载个人(软广)与企业(硬广)双 FIFO 队列，并自动与当前人员列表对齐。"""
    personal_ids = [o["id"] for o in owners if (o.get("owner_type") or "personal") == "personal"]
    enterprise_ids = [o["id"] for o in owners if o.get("owner_type") == "enterprise"]

    def _align(saved_raw: Any, current_ids: list[int]) -> list[int]:
        cur_set = set(current_ids)
        aligned: list[int] = []
        if isinstance(saved_raw, list):
            for x in saved_raw:
                try:
                    oid = int(x)
                except (TypeError, ValueError):
                    continue
                if oid in cur_set and oid not in aligned:
                    aligned.append(oid)
        for oid in current_ids:
            if oid not in aligned:
                aligned.append(oid)
        return aligned

    saved_p = _read_scoped_setting_json(conn, SETTING_FIFO_PERSONAL_KEY, [])
    saved_e = _read_scoped_setting_json(conn, SETTING_FIFO_ENTERPRISE_KEY, [])
    return {
        "personal": _align(saved_p, personal_ids),
        "enterprise": _align(saved_e, enterprise_ids),
    }


def _save_fifo_queues(conn: sqlite3.Connection, queues: dict[str, list[int]]) -> None:
    _write_scoped_setting_json(conn, SETTING_FIFO_PERSONAL_KEY, queues.get("personal") or [])
    _write_scoped_setting_json(conn, SETTING_FIFO_ENTERPRISE_KEY, queues.get("enterprise") or [])


def _get_xhs_block_keywords(conn: sqlite3.Connection) -> list[str]:
    """读取小红书外站屏蔽词；未配置时返回默认词表，显式保存空列表则表示不屏蔽。"""
    raw = _read_setting_json(conn, SETTING_XHS_BLOCK_KEYWORDS_KEY, None)
    if raw is None:
        return list(DEFAULT_XHS_BLOCK_KEYWORDS)
    if isinstance(raw, list):
        return normalize_xhs_keywords(raw)
    return list(DEFAULT_XHS_BLOCK_KEYWORDS)


def _save_xhs_block_keywords(
    conn: sqlite3.Connection, keywords: list[str] | None
) -> list[str]:
    normalized = normalize_xhs_keywords(keywords)
    _write_setting_json(conn, SETTING_XHS_BLOCK_KEYWORDS_KEY, normalized)
    return normalized


def _normalize_account_id_list(raw: Any) -> list[int]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: set[int] = set()
    for item in raw:
        try:
            aid = int(item)
        except (TypeError, ValueError):
            continue
        if aid > 0:
            out.add(aid)
    return sorted(out)


def _get_excluded_account_ids(conn: sqlite3.Connection) -> set[int]:
    """读取批量图文发布（自动 FIFO / 连续托管）中设为跳过的账号 ID 集合。"""
    raw = _read_setting_json(conn, SETTING_EXCLUDED_ACCOUNTS_KEY, [])
    return set(_normalize_account_id_list(raw))


def _save_excluded_account_ids(
    conn: sqlite3.Connection, account_ids: list[int] | set[int]
) -> list[int]:
    normalized = _normalize_account_id_list(account_ids)
    _write_setting_json(conn, SETTING_EXCLUDED_ACCOUNTS_KEY, normalized)
    return normalized


def _load_owner_last_xhs_bucket(conn: sqlite3.Connection) -> dict[int, str]:
    """读取各归属人上一轮领取的内容桶（'ok' | 'blocked'），用于跨批次双池轮转。"""
    raw = _read_scoped_setting_json(conn, SETTING_OWNER_LAST_XHS_BUCKET_KEY, {})
    out: dict[int, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v not in ("ok", "blocked"):
                continue
            try:
                out[int(k)] = v
            except (TypeError, ValueError):
                continue
    return out


def _save_owner_last_xhs_bucket(
    conn: sqlite3.Connection, mapping: dict[int, str]
) -> None:
    clean = {str(int(k)): v for k, v in (mapping or {}).items() if v in ("ok", "blocked")}
    _write_scoped_setting_json(conn, SETTING_OWNER_LAST_XHS_BUCKET_KEY, clean)


def _choose_preferred_xhs_bucket(
    has_xhs_capacity: bool,
    xhs_count: int,
    other_count: int,
    last_bucket: str,
) -> tuple[str, str]:
    """为当前归属人决定双内容池优先级，返回 (首选桶, 备选桶)。

    - 无小红书可用账号或今日小红书配额已满：优先取 blocked 桶，把稀缺 ok 稿件留给能发小红书的人员
    - 小红书落后（xhs_count < other_count）或持平且上轮不是 ok：优先取 ok 桶
    - 否则优先取 blocked 桶，实现双池均衡轮转
    """
    if not has_xhs_capacity:
        return ("blocked", "ok")
    if xhs_count < other_count:
        return ("ok", "blocked")
    if xhs_count == other_count and last_bucket != "ok":
        return ("ok", "blocked")
    return ("blocked", "ok")


def _format_xhs_block_reason(matched_keywords: list[str]) -> str:
    preview = "、".join(matched_keywords[:5])
    if len(matched_keywords) > 5:
        preview += f" 等{len(matched_keywords)}词"
    return f"高风险禁止发送小红书：含外站推广词（{preview}）"


def _format_queues_view(
    queues: dict[str, list[int]],
    owner_by_id: dict[int, dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {"personal": [], "enterprise": []}
    for qtype in ("personal", "enterprise"):
        for oid in queues.get(qtype) or []:
            o = owner_by_id.get(oid)
            if o:
                out[qtype].append(
                    {
                        "id": o["id"],
                        "name": o["name"],
                        "owner_type": o.get("owner_type") or qtype,
                        "valid_count": o.get("valid_count", 0),
                        "excluded_count": o.get("excluded_count", 0),
                        "account_count": o.get("account_count", 0),
                        "color": o.get("color") or "#6366f1",
                    }
                )
    return out


def _list_platform_accounts(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """查询 4 个支持平台在 user_info 中的全部账号，按平台分组，并附带归属人员信息。"""
    grouped: dict[str, list[dict[str, Any]]] = {k: [] for k in SUPPORTED_PLATFORMS}
    pids = tuple(cfg["id"] for cfg in SUPPORTED_PLATFORMS.values())
    placeholders = ",".join("?" * len(pids))

    # 兼容尚未初始化 owners 表的场景
    ws_user = _db.get_workspace_user()
    use_ws = bool(ws_user) and _db.table_exists(conn, "account_workspaces")
    ws_join = " JOIN account_workspaces w ON w.account_id = u.id " if use_ws else ""
    ws_cond = " AND w.username = ?" if use_ws else ""
    query_params = (*pids, ws_user) if use_ws else pids

    has_owner_tables = _db.table_exists(conn, "account_owner_bindings")
    if has_owner_tables:
        owner_cols = _db.get_table_columns(conn, "account_owners")
        owner_type_expr = (
            "COALESCE(NULLIF(o.owner_type, ''), 'personal')"
            if "owner_type" in owner_cols
            else "'personal'"
        )
        rows = conn.execute(
            f"""
            SELECT u.id, u.type, u.filePath, u.userName, u.status, u.avatar,
                   b.owner_id, o.name AS owner_name, {owner_type_expr} AS owner_type,
                   o.color AS owner_color
            FROM user_info u
            {ws_join}
            LEFT JOIN account_owner_bindings b ON b.account_id = u.id
            LEFT JOIN account_owners o ON o.id = b.owner_id
            WHERE u.type IN ({placeholders}){ws_cond}
            ORDER BY u.status DESC, u.id ASC
            """,
            query_params,
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT u.id, u.type, u.filePath, u.userName, u.status, u.avatar,
                   NULL AS owner_id, NULL AS owner_name, '' AS owner_type, NULL AS owner_color
            FROM user_info u
            {ws_join}
            WHERE u.type IN ({placeholders}){ws_cond}
            ORDER BY u.status DESC, u.id ASC
            """,
            query_params,
        ).fetchall()

    excluded_ids = _get_excluded_account_ids(conn)
    for r in rows:
        pkey = _PLATFORM_ID_TO_KEY.get(int(r["type"]))
        if not pkey:
            continue
        aid = int(r["id"])
        grouped[pkey].append(
            {
                "id": aid,
                "platform": pkey,
                "platform_id": int(r["type"]),
                "platform_name": SUPPORTED_PLATFORMS[pkey]["name"],
                "name": (r["userName"] or Path(r["filePath"] or "").stem).strip(),
                "filePath": r["filePath"] or "",
                "status": int(r["status"] or 0),
                "valid": int(r["status"] or 0) == 1,
                "excluded": aid in excluded_ids,
                "avatar": r["avatar"] or "",
                "owner_id": int(r["owner_id"]) if r["owner_id"] is not None else None,
                "owner_name": r["owner_name"] or "",
                "owner_type": r["owner_type"] or "",
                "owner_color": r["owner_color"] or "",
            }
        )
    return grouped


def _list_owners_summary(conn: sqlite3.Connection, accounts_by_platform: dict[str, list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], int]:
    """返回人员列表及当前 4 平台下的账号统计，供批量图文发布页面按人筛选。"""
    has_table = _db.table_exists(conn, "account_owners")
    all_accs = [a for accs in accounts_by_platform.values() for a in accs]
    unbound_count = sum(1 for a in all_accs if a.get("owner_id") is None)
    if not has_table:
        return [], unbound_count

    owner_cols = _db.get_table_columns(conn, "account_owners")
    owner_type_expr = (
        "COALESCE(NULLIF(owner_type, ''), 'personal')"
        if "owner_type" in owner_cols
        else "'personal'"
    )
    ws_user = _db.get_workspace_user()
    if ws_user and "workspace_user" in owner_cols:
        owner_rows = conn.execute(
            f"SELECT id, name, {owner_type_expr} AS owner_type, remark, color FROM account_owners WHERE workspace_user = ? ORDER BY sort_order ASC, id ASC",
            (ws_user,),
        ).fetchall()
    else:
        owner_rows = conn.execute(
            f"SELECT id, name, {owner_type_expr} AS owner_type, remark, color FROM account_owners ORDER BY sort_order ASC, id ASC"
        ).fetchall()
    out: list[dict[str, Any]] = []
    for o in owner_rows:
        oid = int(o["id"])
        owned = [a for a in all_accs if a.get("owner_id") == oid]
        out.append(
            {
                "id": oid,
                "name": o["name"],
                "owner_type": o["owner_type"] or "personal",
                "remark": o["remark"] or "",
                "color": o["color"] or "#6366f1",
                "account_count": len(owned),
                "valid_count": sum(1 for a in owned if a.get("valid") and not a.get("excluded")),
                "excluded_count": sum(1 for a in owned if a.get("valid") and a.get("excluded")),
            }
        )
    return out, unbound_count


def _sync_publish_urls_from_details(conn: sqlite3.Connection, run_id: str | None = None) -> int:
    """将 work_stats_sync 回填到 publish_details.publish_url 的链接同步到任务账本。"""
    if run_id:
        rows = conn.execute(
            """
            SELECT t.id, d.publish_url
            FROM tencent_batch_tasks t
            JOIN publish_details d ON d.id = t.detail_id
            WHERE t.run_id = ?
              AND t.status = 'success'
              AND COALESCE(d.publish_url, '') != ''
              AND COALESCE(t.publish_url, '') != d.publish_url
            """,
            (run_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT t.id, d.publish_url
            FROM tencent_batch_tasks t
            JOIN publish_details d ON d.id = t.detail_id
            WHERE t.status = 'success'
              AND COALESCE(d.publish_url, '') != ''
              AND COALESCE(t.publish_url, '') != d.publish_url
            """
        ).fetchall()

    updated = 0
    for r in rows:
        conn.execute(
            """
            UPDATE tencent_batch_tasks
            SET publish_url = ?,
                writeback_status = CASE
                    WHEN writeback_status IN ('done', 'none') THEN writeback_status
                    ELSE 'pending_url'
                END
            WHERE id = ?
            """,
            (r["publish_url"], r["id"]),
        )
        updated += 1
    if updated:
        conn.commit()
    return updated


def _ensure_docimg_material(conn: sqlite3.Connection, url: str, row_code: str, index: int) -> dict[str, str]:
    """将腾讯文档内嵌图片下载并落库到 materials（带 URL 缓存复用）。"""
    storage = get_storage()
    cached = conn.execute(
        "SELECT material_id, stored_path FROM tencent_image_assets WHERE url = ?",
        (url,),
    ).fetchone()
    if cached:
        local = storage.get_local_path(cached["stored_path"])
        if local and Path(local).is_file():
            return {
                "material_id": cached["material_id"],
                "stored_path": cached["stored_path"],
                "local_path": local,
                "url_path": storage.get_url(cached["stored_path"]),
            }

    img_bytes, ext, width, height, mime = download_docimg(url)
    material_id = str(uuid.uuid4())
    today = datetime.now().strftime("%Y/%m/%d")
    rel_path = f"materials/tencent/{today}/{material_id}{ext}"
    stored_path = storage.save(img_bytes, rel_path)
    local_path = storage.get_local_path(stored_path) or str(BASE_DIR / stored_path)

    now = datetime.now().isoformat()
    orig_name = f"{row_code}_img{index + 1}{ext}"
    orientation = "horizontal" if width > height else ("vertical" if height > width else "square")

    conn.execute(
        """
        INSERT INTO materials
            (id, original_filename, stored_path, file_type, mime_type,
             file_size, storage_type, width, height, duration,
             thumbnail_path, orientation, upload_time)
        VALUES (?, ?, ?, 'image', ?, ?, ?, ?, ?, 0, '', ?, ?)
        """,
        (
            material_id,
            orig_name,
            stored_path,
            mime,
            len(img_bytes),
            getattr(storage, "type", "local"),
            width,
            height,
            orientation,
            now,
        ),
    )
    conn.execute(
        """
        INSERT INTO tencent_image_assets (url, material_id, stored_path, width, height, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            material_id = excluded.material_id,
            stored_path = excluded.stored_path,
            width = excluded.width,
            height = excluded.height,
            created_at = excluded.created_at
        """,
        (url, material_id, stored_path, width, height, now),
    )
    conn.commit()
    return {
        "material_id": material_id,
        "stored_path": stored_path,
        "local_path": local_path,
        "url_path": storage.get_url(stored_path),
    }


def _update_publish_detail_and_batch(detail_id: str, status: str, error_message: str = "") -> None:
    now = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            "UPDATE publish_details SET status = ?, finished_at = ?, error_message = ? WHERE id = ?",
            (status, now, error_message, detail_id),
        )
        row = conn.execute(
            "SELECT batch_id FROM publish_details WHERE id = ?", (detail_id,)
        ).fetchone()
        if not row:
            conn.commit()
            return
        batch_id = row["batch_id"]
        counts = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS succ,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail
            FROM publish_details WHERE batch_id = ?
            """,
            (batch_id,),
        ).fetchone()
        total = counts["total"] or 0
        succ = counts["succ"] or 0
        fail = counts["fail"] or 0
        if total == 0:
            bs = "pending"
        elif fail == 0:
            bs = "success"
        elif succ == 0:
            bs = "failed"
        else:
            bs = "partial"
        conn.execute(
            """
            UPDATE publish_batches
            SET status = ?, success_count = ?, failed_count = ?, account_count = ?,
                finished_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (bs, succ, fail, total, now, now, batch_id),
        )
        conn.commit()


def _execute_single_task(
    task: dict[str, Any],
    dry_run: bool,
    html_layout: str,
) -> tuple[bool, str, str, str]:
    """执行单条发布任务，返回 (success, error_msg, batch_id, detail_id)。"""
    pkey = task["platform"]
    pcfg = SUPPORTED_PLATFORMS.get(pkey)
    if not pcfg:
        return False, f"不支持的平台: {pkey}", "", ""

    platform_obj = get_platform(pcfg["id"])
    if not platform_obj:
        return False, f"平台 {pcfg['name']} 未注册", "", ""

    account_file = task["account_file"]
    if not account_file:
        return False, f"账号 {task['account_name']} 缺少 Cookie 文件配置", "", ""

    # 多机 PG17 模式下确保本机已有最新 Cookie 文件（兼容同步/HTTP/异步全部 11 平台）
    try:
        _db.ensure_cookie_file(account_file, DB_PATH)
    except Exception as exc:
        logger.warning("[tencent_batch] 同步账号 Cookie 失败 (%s): %s", account_file, exc)

    image_urls = json.loads(task["images_json"] or "[]")
    if pcfg["mode"] == "image" and not image_urls:
        return False, "该行缺少配图，无法发布图集", "", ""

    # 1) 下载并入库配图（命中缓存自动复用）
    materials: list[dict[str, str]] = []
    with _connect() as conn:
        for idx, url in enumerate(image_urls):
            materials.append(_ensure_docimg_material(conn, url, task["row_code"], idx))

    title = (task["title"] or "").strip()
    content = (task["content"] or "").strip()
    topics_raw = (task["topics_raw"] or "").strip()

    # 平台级文案审查与 AI 改写（仅针对已启用的目标平台，改写结果仅用于当前平台本次发送，不影响其他平台与原文）
    ai_rewrite_meta: dict[str, Any] = {}
    try:
        ai_res = review_and_rewrite_for_platform(
            platform_key=pkey,
            title=title,
            content=content,
            topics_raw=topics_raw,
            run_id=str(task.get("run_id") or ""),
            task_id=str(task.get("id") or ""),
            row_code=str(task.get("row_code") or ""),
            account_name=str(task.get("account_name") or ""),
            source="batch_publish",
            workspace_user=str(task.get("_run_workspace_user") or "").strip() or _db.get_workspace_user(),
            allow_cache=True,
        )
        if ai_res.get("rewritten"):
            ai_rewrite_meta = {
                "aiRewritten": True,
                "aiRewriteId": ai_res.get("history_id") or "",
                "aiTriggers": ai_res.get("triggers") or [],
                "aiModel": ai_res.get("model") or "",
                "aiCacheHit": bool(ai_res.get("cache_hit")),
                "originalTitle": title,
            }
            title = ai_res["title"]
            content = ai_res["content"]
            topics_raw = ai_res["topics_raw"]
            logger.info(
                "[tencent_batch] 平台 %s 触发 AI 改写 code=%s triggers=%s history_id=%s",
                pkey,
                task.get("row_code"),
                ai_res.get("triggers"),
                ai_res.get("history_id"),
            )
    except AIRewriteBlockedError as exc:
        logger.warning(
            "[tencent_batch] 平台 %s AI 审查改写拦截 code=%s: %s",
            pkey,
            task.get("row_code"),
            exc,
        )
        return False, str(exc), "", ""

    tags = parse_topics(topics_raw)

    batch_id = str(uuid.uuid4())
    detail_id = str(uuid.uuid4())
    now = datetime.now().isoformat()

    image_ids = [m["material_id"] for m in materials]
    local_paths = [m["local_path"] for m in materials]
    url_paths = [m["url_path"] for m in materials]

    work_type = pcfg["mode"]  # 'image' or 'article'
    min_title = int(pcfg.get("min_title") or 1)
    max_title = int(pcfg["max_title"])
    raw_title = title or (content.splitlines()[0].strip() if content else task["row_code"])
    if len(raw_title) < min_title and content:
        first_line = content.splitlines()[0].strip()
        if first_line and first_line not in raw_title:
            raw_title = f"{raw_title} {first_line}".strip()
    eff_title = raw_title[:max_title]

    account_configs: dict[str, Any] = {
        "platform": pkey,
        "account_id": task["account_id"],
        "account_name": task["account_name"],
        "title": eff_title,
        "description": content,
        "tags": tags,
        "tencentRowCode": task["row_code"],
        "tencentRunId": task["run_id"],
        "dry_run": dry_run,
        **ai_rewrite_meta,
    }

    if work_type == "article":
        article_html = build_article_html(
            content=content,
            image_srcs=url_paths,
            topics_raw=topics_raw,
            layout=html_layout,
        )
        account_configs["articleTitle"] = eff_title
        account_configs["articleHtml"] = article_html
    else:
        article_html = ""

    # 2) 写入 publish_batches + publish_details（接入发布历史和 work_stats_sync 回链，并补齐 workspace_user 供多机抓链）
    platform_label = pcfg["name"] if work_type == "image" else pkey
    run_workspace_user = str(task.get("_run_workspace_user") or "").strip()
    run_worker_id = str(task.get("_run_worker_id") or "").strip()
    with _connect() as conn:
        ws_user = run_workspace_user or _db.get_workspace_user()
        if not ws_user and _db.table_exists(conn, "account_workspaces"):
            ws_row = conn.execute(
                "SELECT username FROM account_workspaces WHERE account_id = ?",
                (task["account_id"],),
            ).fetchone()
            if ws_row and ws_row["username"]:
                ws_user = str(ws_row["username"]).strip()
        if not ws_user and (getattr(conn, "is_postgres", False) or _db.is_postgres()):
            ws_user = _db.get_saved_workspace_user()
        eff_worker_id = (run_worker_id or "").strip() or _get_worker_id(ws_user or None)

        pb_cols = _db.get_table_columns(conn, "publish_batches")
        if "workspace_user" in pb_cols:
            conn.execute(
                """
                INSERT OR IGNORE INTO publish_batches
                    (id, type, title, description, image_material_ids,
                     landscape_cover_material_id, portrait_cover_material_id,
                     account_count, status, created_at, updated_at, source, workspace_user)
                VALUES (?, ?, ?, ?, ?, '', '', 1, 'pending', ?, ?, 'tencent_batch', ?)
                """,
                (
                    batch_id,
                    work_type,
                    eff_title,
                    content[:200],
                    json.dumps(image_ids, ensure_ascii=False),
                    now,
                    now,
                    ws_user,
                ),
            )
        else:
            conn.execute(
                """
                INSERT OR IGNORE INTO publish_batches
                    (id, type, title, description, image_material_ids,
                     landscape_cover_material_id, portrait_cover_material_id,
                     account_count, status, created_at, updated_at, source)
                VALUES (?, ?, ?, ?, ?, '', '', 1, 'pending', ?, ?, 'tencent_batch')
                """,
                (
                    batch_id,
                    work_type,
                    eff_title,
                    content[:200],
                    json.dumps(image_ids, ensure_ascii=False),
                    now,
                    now,
                ),
            )

        pd_cols = _db.get_table_columns(conn, "publish_details")
        if "workspace_user" in pd_cols and "worker_id" in pd_cols:
            conn.execute(
                """
                INSERT INTO publish_details
                    (id, batch_id, account_id, account_name, platform, account_configs,
                     status, created_at, worker_id, workspace_user)
                VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (
                    detail_id,
                    batch_id,
                    task["account_id"],
                    task["account_name"],
                    platform_label,
                    json.dumps(account_configs, ensure_ascii=False),
                    now,
                    eff_worker_id,
                    ws_user,
                ),
            )
        elif "workspace_user" in pd_cols:
            conn.execute(
                """
                INSERT INTO publish_details
                    (id, batch_id, account_id, account_name, platform, account_configs,
                     status, created_at, workspace_user)
                VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    detail_id,
                    batch_id,
                    task["account_id"],
                    task["account_name"],
                    platform_label,
                    json.dumps(account_configs, ensure_ascii=False),
                    now,
                    ws_user,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO publish_details
                    (id, batch_id, account_id, account_name, platform, account_configs,
                     status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
                """,
                (
                    detail_id,
                    batch_id,
                    task["account_id"],
                    task["account_name"],
                    platform_label,
                    json.dumps(account_configs, ensure_ascii=False),
                    now,
                ),
            )
        conn.commit()

    # 3) 调用平台底层发布实现
    success = False
    dry_run_passed = False
    err_msg = ""
    try:
        if work_type == "image":
            max_tags = pcfg["max_tags"]
            publish_kwargs = {
                "title": eff_title,
                "files": local_paths,
                "tags": tags[:max_tags] if max_tags else [],
                "account_file": [account_file],
                "desc": content[:1000],
                "dry_run": dry_run,
            }
            fn = platform_obj.publish_image
            if asyncio.iscoroutinefunction(fn):
                result = asyncio.run(fn(**publish_kwargs))
            else:
                result = fn(**publish_kwargs)
            success = bool(result)
            if success and dry_run:
                dry_run_passed = True
                err_msg = f"演练通过（{pcfg['name']} 演练模式跳过实际提交）"
        else:
            cover_local = ""
            # 知乎仅 1 张配图时不重复设置文章封面；B 站/搜狐号批量图文默认不传封面（由平台自动处理）
            if local_paths and not (pkey == "zhihu" and len(local_paths) <= 1) and pkey not in ("bilibili", "sohu"):
                cover_local = prepare_article_cover(resolve_material_path(local_paths[0]), pkey)
            publish_kwargs = {
                "title": eff_title,
                "html": article_html,
                "account_file": [account_file],
                "cover_path": cover_local,
                "is_draft": bool(dry_run),
                "dry_run": bool(dry_run),
            }
            if pkey == "zhihu" and tags:
                publish_kwargs["topics"] = tags[:3]
            if pkey == "bilibili" and tags:
                publish_kwargs["topics"] = tags
            if pkey == "baijiahao":
                publish_kwargs["cover_mode"] = "single"
            if pkey == "csdn":
                # CSDN 发表模式要求至少 1 个、最多 6 个标签
                publish_kwargs["tags"] = tags[:6] if tags else ["经验分享"]
            fn = platform_obj.publish_article
            if asyncio.iscoroutinefunction(fn):
                result = asyncio.run(fn(**publish_kwargs))
            else:
                result = fn(**publish_kwargs)
            success = bool(result)
            if success and dry_run:
                dry_run_passed = True
                err_msg = "演练通过（已自动存入平台草稿箱，未正式发布）"
        if not success and not err_msg:
            err_msg = f"{pcfg['name']} 发布返回失败"
    except (Exception, asyncio.CancelledError) as exc:
        raw_err = str(exc)
        if dry_run and _DRY_RUN_SENTINEL in raw_err:
            # 抖音/小红书在 dry_run=True 下已完整上传图片并填完表单、保存 before_submit 截图，
            # 仅因演练保护跳过点击「发布」按钮，批量演练视图记为通过；publish_details 仍保留原保护状态避免触发回链同步。
            logger.info(
                "[tencent_batch] 演练通过(未提交) run=%s code=%s platform=%s account=%s",
                task["run_id"],
                task["row_code"],
                pkey,
                task["account_name"],
            )
            success = True
            dry_run_passed = True
            err_msg = f"演练通过（已填完表单并截图，未点击发布；截图见 data/logs/{pkey}_image_before_submit.png）"
        else:
            logger.error(
                "[tencent_batch] 任务失败 run=%s code=%s platform=%s account=%s: %s",
                task["run_id"],
                task["row_code"],
                pkey,
                task["account_name"],
                exc,
                exc_info=True,
            )
            err_msg = raw_err
            success = False

    # 演练模式（无论图集还是文章草稿）均未正式公开发布，publish_details 统一记为 failed，
    # 防止 work_stats_sync 把后续正式发表的作品链接误绑到演练草稿上。
    detail_status = "failed" if dry_run_passed else ("success" if success else "failed")
    _update_publish_detail_and_batch(
        detail_id,
        detail_status,
        error_message=err_msg if detail_status == "failed" else "",
    )
    return success, err_msg, batch_id, detail_id


def _refresh_run_counters(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS succ,
               SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail,
               SUM(CASE WHEN status IN ('skipped', 'cancelled') THEN 1 ELSE 0 END) AS skip
        FROM tencent_batch_tasks WHERE run_id = ?
        """,
        (run_id,),
    ).fetchone()
    counts = {
        "total": row["total"] or 0,
        "success": row["succ"] or 0,
        "failed": row["fail"] or 0,
        "skipped": row["skip"] or 0,
    }
    conn.execute(
        """
        UPDATE tencent_batch_runs
        SET total_tasks = ?, success_count = ?, failed_count = ?, skipped_count = ?
        WHERE id = ?
        """,
        (counts["total"], counts["success"], counts["failed"], counts["skipped"], run_id),
    )
    return counts


def _perform_writeback(sheet_url: str, run_id: str | None = None) -> dict[str, Any]:
    """将对接销售、发布日期、各平台发布账号与发布链接批量回写到腾讯文档。

    对高风险（命中外站屏蔽词、禁止发送小红书）的图文行，自动在「小红书发布账号」回填对应小红书账号，
    在「小红书发布链接」写明高风险禁发原因（均启用 preserve_if_exists 避免覆盖已有记录）。
    """
    global _auto_wb_paused_auth, _auto_wb_last_msg

    with _connect() as conn:
        _sync_publish_urls_from_details(conn, run_id=run_id)
        if run_id:
            rows = conn.execute(
                """
                SELECT id, row_code, platform, account_id, account_name,
                       owner_id, owner_name, title, content, topics_raw,
                       publish_url, writeback_status, finished_at
                FROM tencent_batch_tasks
                WHERE run_id = ?
                  AND status = 'success'
                  AND writeback_status IN ('pending_account', 'pending_url', 'failed')
                ORDER BY created_at ASC
                """,
                (run_id,),
            ).fetchall()
            xhs_succeeded_codes = {
                r["row_code"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT row_code
                    FROM tencent_batch_tasks
                    WHERE run_id = ? AND platform = 'xiaohongshu' AND status = 'success'
                    """,
                    (run_id,),
                ).fetchall()
            }
        else:
            rows = conn.execute(
                """
                SELECT t.id, t.row_code, t.platform, t.account_id, t.account_name,
                       t.owner_id, t.owner_name, t.title, t.content, t.topics_raw,
                       t.publish_url, t.writeback_status, t.finished_at
                FROM tencent_batch_tasks t
                JOIN tencent_batch_runs r ON r.id = t.run_id
                WHERE t.sheet_url = ?
                  AND t.status = 'success'
                  AND r.dry_run = 0
                  AND t.writeback_status IN ('pending_account', 'pending_url', 'failed')
                ORDER BY t.created_at ASC
                """,
                (sheet_url,),
            ).fetchall()
            xhs_succeeded_codes = {
                r["row_code"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT t.row_code
                    FROM tencent_batch_tasks t
                    JOIN tencent_batch_runs r ON r.id = t.run_id
                    WHERE t.sheet_url = ?
                      AND t.platform = 'xiaohongshu'
                      AND t.status = 'success'
                      AND r.dry_run = 0
                    """,
                    (sheet_url,),
                ).fetchall()
            }

        xhs_keywords = _get_xhs_block_keywords(conn)
        excluded_ids = _get_excluded_account_ids(conn)

        # 兜底：若存量旧任务 owner_id / owner_name 为空，实时从 account_owner_bindings 补齐
        acc_owner_map: dict[int, str] = {}
        acc_owner_id_map: dict[int, int] = {}
        owner_name_to_id: dict[str, int] = {}
        has_owner_tbl = _db.table_exists(conn, "account_owner_bindings") and _db.table_exists(conn, "account_owners")
        if has_owner_tbl:
            for br in conn.execute(
                """
                SELECT b.account_id, b.owner_id, o.name AS owner_name
                FROM account_owner_bindings b
                JOIN account_owners o ON o.id = b.owner_id
                """
            ).fetchall():
                aid = int(br["account_id"])
                oid = int(br["owner_id"])
                oname = (br["owner_name"] or "").strip()
                acc_owner_map[aid] = oname
                acc_owner_id_map[aid] = oid
                if oname:
                    owner_name_to_id[oname] = oid

        # 为高风险禁发小红书的行查找归属人名下对应的小红书账号（优先有效未跳过 > 有效 > 任意已绑定）
        owner_xhs_acc_map: dict[int, str] = {}
        single_valid_xhs_acc = ""
        if _db.table_exists(conn, "user_info"):
            xhs_pid = SUPPORTED_PLATFORMS["xiaohongshu"]["id"]
            if has_owner_tbl:
                owner_xhs_candidates: dict[int, list[tuple[int, int, str]]] = {}
                for xr in conn.execute(
                    """
                    SELECT u.id, u.userName, u.filePath, u.status, b.owner_id
                    FROM user_info u
                    JOIN account_owner_bindings b ON b.account_id = u.id
                    WHERE u.type = ?
                    ORDER BY u.status DESC, u.id ASC
                    """,
                    (xhs_pid,),
                ).fetchall():
                    aid = int(xr["id"])
                    oid = int(xr["owner_id"])
                    acc_name = (xr["userName"] or Path(xr["filePath"] or "").stem).strip()
                    if not acc_name:
                        continue
                    is_valid = int(xr["status"] or 0) == 1
                    is_excl = aid in excluded_ids
                    rank = 0 if (is_valid and not is_excl) else (1 if is_valid else 2)
                    owner_xhs_candidates.setdefault(oid, []).append((rank, aid, acc_name))
                for oid, cands in owner_xhs_candidates.items():
                    cands.sort(key=lambda x: (x[0], x[1]))
                    owner_xhs_acc_map[oid] = cands[0][2]

            valid_xhs_rows = conn.execute(
                "SELECT id, userName, filePath FROM user_info WHERE type = ? AND status = 1 ORDER BY id ASC",
                (xhs_pid,),
            ).fetchall()
            if len(valid_xhs_rows) == 1:
                xr = valid_xhs_rows[0]
                single_valid_xhs_acc = (xr["userName"] or Path(xr["filePath"] or "").stem).strip()

    if not rows:
        return {"written": 0, "tasks": 0, "message": "暂无需要回写的任务"}

    today_str = datetime.now().strftime("%Y-%m-%d")
    updates: list[dict[str, Any]] = []
    task_map: dict[str, sqlite3.Row] = {}
    xhs_blocked_emitted: set[str] = set()
    xhs_col_pair = PLATFORM_SHEET_COLUMNS.get("xiaohongshu")
    for r in rows:
        task_map[r["id"]] = r
        acc_id = int(r["account_id"])
        owner_name = (r["owner_name"] or acc_owner_map.get(acc_id, "")).strip()
        raw_owner_id = r["owner_id"]
        eff_owner_id: int | None = (
            int(raw_owner_id)
            if raw_owner_id is not None
            else acc_owner_id_map.get(acc_id) or owner_name_to_id.get(owner_name)
        )
        pub_date = (str(r["finished_at"] or "")[:10] or today_str)
        if len(pub_date) != 10 or pub_date[4] != "-":
            pub_date = today_str

        # 1) 对接销售（归属人姓名；已有同名自动去重）
        if owner_name:
            updates.append(
                {
                    "task_id": r["id"],
                    "field": "sales_owner",
                    "row_code": r["row_code"],
                    "col_header": "对接销售",
                    "value": owner_name,
                    "append_newline": True,
                }
            )

        # 2) 发布日期（YYYY-MM-DD；该行已有日期保留不覆盖）
        updates.append(
            {
                "task_id": r["id"],
                "field": "publish_date",
                "row_code": r["row_code"],
                "col_header": "发布日期",
                "value": pub_date,
                "append_newline": False,
                "preserve_if_exists": True,
            }
        )

        # 3) 平台发布账号 & 发布链接（支持表头别名，表格尚未建新平台列时 optional_col=True 温和跳过不报错）
        col_pair = PLATFORM_SHEET_COLUMNS.get(r["platform"])
        if col_pair:
            acc_aliases, url_aliases = col_pair
            if r["account_name"]:
                updates.append(
                    {
                        "task_id": r["id"],
                        "field": "account",
                        "row_code": r["row_code"],
                        "col_header": acc_aliases[0],
                        "col_aliases": acc_aliases,
                        "value": r["account_name"],
                        "append_newline": True,
                        "optional_col": True,
                    }
                )
            if r["publish_url"]:
                updates.append(
                    {
                        "task_id": r["id"],
                        "field": "url",
                        "row_code": r["row_code"],
                        "col_header": url_aliases[0],
                        "col_aliases": url_aliases,
                        "value": r["publish_url"],
                        "append_newline": True,
                        "optional_col": True,
                    }
                )

        # 4) 高风险禁止发送小红书：同步在「小红书发布账号」回填账号，在「小红书发布链接」写明禁发原因
        row_code = r["row_code"]
        if xhs_col_pair and row_code not in xhs_succeeded_codes and row_code not in xhs_blocked_emitted:
            xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
                title=r["title"] or "",
                content=r["content"] or "",
                topics_raw=r["topics_raw"] or "",
                keywords=xhs_keywords,
            )
            if not xhs_allowed:
                xhs_blocked_emitted.add(row_code)
                xhs_acc_aliases, xhs_url_aliases = xhs_col_pair
                xhs_acc_name = ""
                if eff_owner_id is not None and eff_owner_id in owner_xhs_acc_map:
                    xhs_acc_name = owner_xhs_acc_map[eff_owner_id]
                elif eff_owner_id is None and single_valid_xhs_acc:
                    xhs_acc_name = single_valid_xhs_acc
                elif owner_name:
                    xhs_acc_name = f"{owner_name}（未绑定小红书账号）"
                else:
                    xhs_acc_name = "未绑定小红书账号"

                xhs_reason = _format_xhs_block_reason(xhs_matched)
                updates.append(
                    {
                        "task_id": r["id"],
                        "field": "xhs_blocked_account",
                        "row_code": row_code,
                        "col_header": xhs_acc_aliases[0],
                        "col_aliases": xhs_acc_aliases,
                        "value": xhs_acc_name,
                        "append_newline": False,
                        "preserve_if_exists": True,
                        "optional_col": True,
                    }
                )
                updates.append(
                    {
                        "task_id": r["id"],
                        "field": "xhs_blocked_url",
                        "row_code": row_code,
                        "col_header": xhs_url_aliases[0],
                        "col_aliases": xhs_url_aliases,
                        "value": xhs_reason,
                        "append_newline": False,
                        "preserve_if_exists": True,
                        "optional_col": True,
                    }
                )

    if not updates:
        return {"written": 0, "tasks": len(rows), "message": "无可写入的字段"}

    try:
        res = write_cells_by_code(sheet_url, updates)
        _auto_wb_paused_auth = False
    except TencentSheetError as exc:
        msg = str(exc)
        if "登录" in msg or "TOK" in msg:
            _auto_wb_paused_auth = True
            _auto_wb_last_msg = msg
        raise

    # 聚合每个 task 的回写结果
    by_task: dict[str, list[dict[str, Any]]] = {}
    for item in res.get("results") or []:
        tid = item.get("task_id")
        if tid:
            by_task.setdefault(tid, []).append(item)

    failed_tasks = 0
    with _connect() as conn:
        for tid, items in by_task.items():
            row = task_map[tid]
            errs = [it["error"] for it in items if not it.get("ok") and it.get("error")]
            if errs:
                failed_tasks += 1
                conn.execute(
                    "UPDATE tencent_batch_tasks SET writeback_status = 'failed', writeback_error = ? WHERE id = ?",
                    ("; ".join(errs), tid),
                )
            else:
                # 账号、对接销售、发布日期、链接都写了 -> done；
                # 若平台不支持 list_works（如支付宝）或表格暂未建该平台列，也直接 done 不空等链接；
                # 否则仅写了前三项还没拿到链接 -> pending_url
                has_url = bool((row["publish_url"] or "").strip())
                pcfg = SUPPORTED_PLATFORMS.get(row["platform"], {})
                supports_url_sync = bool(pcfg.get("supports_list_works", True))
                url_col_missing = any(
                    it.get("field") == "account" and it.get("skipped_missing_col")
                    for it in items
                )
                new_status = (
                    "done"
                    if (has_url or not supports_url_sync or url_col_missing)
                    else "pending_url"
                )
                conn.execute(
                    "UPDATE tencent_batch_tasks SET writeback_status = ?, writeback_error = '' WHERE id = ?",
                    (new_status, tid),
                )
        conn.commit()

    if failed_tasks > 0:
        _auto_wb_failed_retry_after[sheet_url] = time.time() + _AUTO_WRITEBACK_FAILED_RETRY_SECONDS
    else:
        _auto_wb_failed_retry_after.pop(sheet_url, None)

    msg = f"已完成回写确认 {res.get('written', 0)} 个单元格"
    _auto_wb_last_msg = f"{datetime.now().strftime('%H:%M:%S')} {msg}"
    return {
        "written": res.get("written", 0),
        "tasks": len(by_task),
        "failed_tasks": failed_tasks,
        "results": res.get("results", []),
        "message": msg,
    }


def _auto_writeback_tick() -> None:
    """单次自动补写巡检：仅在指定的回写主节点上运行，将全部电脑成功发布的任务统一补写进腾讯文档。"""
    global _auto_wb_paused_auth, _auto_wb_last_msg
    if _auto_wb_paused_auth:
        return
    with _connect() as conn:
        is_master, _, _ = _is_this_node_writeback_master(conn)
        if not is_master:
            return
    with _db.advisory_lock("tencent_writeback") as acquired:
        if not acquired:
            return
        now_ts = time.time()
        with _connect() as conn:
            _sync_publish_urls_from_details(conn)
            # 找出需要立刻回写的 sheet_url（覆盖全部电脑的正式成功任务）：
            # 1) writeback_status='pending_account'（首次账号/日期/销售还没写）
            # 2) writeback_status='pending_url' 且 publish_url 已由 work_stats_sync 抓回
            immediate_sheets = [
                r["sheet_url"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT t.sheet_url
                    FROM tencent_batch_tasks t
                    JOIN tencent_batch_runs r ON r.id = t.run_id
                    WHERE r.dry_run = 0
                      AND r.auto_writeback = 1
                      AND t.status = 'success'
                      AND (
                          t.writeback_status = 'pending_account'
                          OR (t.writeback_status = 'pending_url' AND COALESCE(t.publish_url, '') != '')
                      )
                    """
                ).fetchall()
            ]
            # 3) 仅剩瞬时回写失败（排除表中未找到编号/列等结构性错误）的表格，按冷却间隔自动补试
            failed_candidates = [
                r["sheet_url"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT t.sheet_url
                    FROM tencent_batch_tasks t
                    JOIN tencent_batch_runs r ON r.id = t.run_id
                    WHERE r.dry_run = 0
                      AND r.auto_writeback = 1
                      AND t.status = 'success'
                      AND t.writeback_status = 'failed'
                      AND COALESCE(t.writeback_error, '') NOT LIKE '表中未找到%'
                    """
                ).fetchall()
            ]
        immediate_set = set(immediate_sheets)
        retry_failed_sheets = [
            url
            for url in failed_candidates
            if url not in immediate_set and now_ts >= _auto_wb_failed_retry_after.get(url, 0.0)
        ]
        pending_sheets = immediate_sheets + retry_failed_sheets
        for sheet_url in pending_sheets:
            try:
                res = _perform_writeback(sheet_url)
                logger.info("[tencent_batch] 后台自动补写完成 sheet=%s res=%s", sheet_url, res.get("message"))
            except TencentSheetError as exc:
                logger.warning("[tencent_batch] 后台自动补写中止: %s", exc)
                if "登录" in str(exc) or "TOK" in str(exc):
                    _auto_wb_paused_auth = True
                    _auto_wb_last_msg = str(exc)
                    break
                _auto_wb_failed_retry_after[sheet_url] = time.time() + _AUTO_WRITEBACK_FAILED_RETRY_SECONDS
            except Exception as exc:
                logger.warning("[tencent_batch] 后台自动补写异常: %s", exc)
                _auto_wb_failed_retry_after[sheet_url] = time.time() + _AUTO_WRITEBACK_FAILED_RETRY_SECONDS


def _start_auto_writeback_daemon() -> None:
    global _auto_wb_started
    if _auto_wb_started:
        return
    _auto_wb_started = True

    def _loop():
        time.sleep(15)
        while True:
            try:
                _auto_writeback_tick()
            except Exception as exc:
                logger.warning("[tencent_batch] 自动补写巡检异常: %s", exc)
            time.sleep(_AUTO_WRITEBACK_POLL_SECONDS)

    threading.Thread(target=_loop, daemon=True, name="tencent-auto-writeback").start()


def start_tencent_auto_writeback() -> None:
    """供 app.py 启动时调用：确保表存在并立即拉起后台自动补写线程（不等首次页面请求）。"""
    with _state_lock:
        ensure_tables()
        _recover_interrupted_runs()
        _start_auto_writeback_daemon()


# ---------------------------------------------------------------------------
# 连续自动托管调度器（Auto-Pilot：6天阶梯随机配额 + 主/备用时间段随机定时 + 三层防风控间隔）
# ---------------------------------------------------------------------------

def _parse_hhmm_to_sec(text: str) -> int:
    s = str(text or "").strip()
    m = _TIME_HHMM_RE.match(s)
    if not m:
        raise ValueError(f"时间格式不正确：{s}（应为 HH:MM，如 06:00）")
    hh = int(m.group(1))
    mm = int(m.group(2))
    if hh == 24 and mm == 0:
        return 24 * 3600
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"时间超出范围：{s}")
    return hh * 3600 + mm * 60


def _fmt_sec_to_hhmm(sec: int) -> str:
    sec = max(0, min(24 * 3600, int(sec)))
    if sec == 24 * 3600:
        return "24:00"
    hh = sec // 3600
    mm = (sec % 3600) // 60
    return f"{hh:02d}:{mm:02d}"


def _normalize_time_windows(
    raw: Any,
    allow_empty: bool = False,
    label: str = "时间段",
) -> list[dict[str, str]]:
    """校验并按开始时间排序时间段列表（允许首尾相接作为独立时段，禁止时段重叠）。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{label}必须为数组")
    intervals: list[tuple[int, int]] = []
    for item in raw:
        if isinstance(item, str) and "-" in item:
            s_str, e_str = item.split("-", 1)
        elif isinstance(item, dict):
            s_str = item.get("start", "")
            e_str = item.get("end", "")
        else:
            raise ValueError(f"{label}条目格式不正确")
        s_sec = _parse_hhmm_to_sec(s_str)
        e_sec = _parse_hhmm_to_sec(e_str)
        if e_sec <= s_sec:
            raise ValueError(f"{label}结束时间必须晚于开始时间（{s_str} - {e_str}）")
        intervals.append((s_sec, e_sec))

    if not intervals:
        if allow_empty:
            return []
        raise ValueError(f"请至少配置一个有效的{label}")

    intervals.sort(key=lambda x: (x[0], x[1]))
    for idx in range(1, len(intervals)):
        ps, pe = intervals[idx - 1]
        s, e = intervals[idx]
        if s < pe:
            raise ValueError(
                f"{label}存在重叠（{_fmt_sec_to_hhmm(ps)}-{_fmt_sec_to_hhmm(pe)} 与 "
                f"{_fmt_sec_to_hhmm(s)}-{_fmt_sec_to_hhmm(e)}），请调整为互不重叠的时间段"
            )
    return [{"start": _fmt_sec_to_hhmm(s), "end": _fmt_sec_to_hhmm(e)} for s, e in intervals]


def _collect_all_windows(
    cfg: dict[str, Any],
    *,
    strict_overlap: bool = True,
) -> list[dict[str, Any]]:
    """合并主时间段与备用时间段为按时间顺序排列的统一时段列表。"""
    combined: list[dict[str, Any]] = []
    for w in cfg.get("time_windows") or []:
        s_sec = _parse_hhmm_to_sec(w["start"])
        e_sec = _parse_hhmm_to_sec(w["end"])
        if e_sec > s_sec:
            combined.append(
                {
                    "start": _fmt_sec_to_hhmm(s_sec),
                    "end": _fmt_sec_to_hhmm(e_sec),
                    "start_sec": s_sec,
                    "end_sec": e_sec,
                    "window_type": "primary",
                }
            )
    for w in cfg.get("fallback_windows") or []:
        s_sec = _parse_hhmm_to_sec(w["start"])
        e_sec = _parse_hhmm_to_sec(w["end"])
        if e_sec > s_sec:
            combined.append(
                {
                    "start": _fmt_sec_to_hhmm(s_sec),
                    "end": _fmt_sec_to_hhmm(e_sec),
                    "start_sec": s_sec,
                    "end_sec": e_sec,
                    "window_type": "fallback",
                }
            )
    combined.sort(key=lambda x: (x["start_sec"], x["end_sec"], 0 if x["window_type"] == "primary" else 1))
    if strict_overlap:
        for idx in range(1, len(combined)):
            prev = combined[idx - 1]
            cur = combined[idx]
            if cur["start_sec"] < prev["end_sec"]:
                raise ValueError(
                    f"主发送时间段与备用时间段存在重叠（{prev['start']}-{prev['end']} 与 "
                    f"{cur['start']}-{cur['end']}），请调整为互不重叠的时间段"
                )
    for idx, item in enumerate(combined):
        item["idx"] = idx
    return combined


def _default_autopilot_config(sheet_url: str = "") -> dict[str, Any]:
    return {
        "sheet_url": sheet_url or DEFAULT_SHEET_URL,
        "platforms": list(SUPPORTED_PLATFORMS.keys()),
        "schedule_mode": "time_windows",
        "time_windows": [
            {"start": "06:00", "end": "10:00"},
            {"start": "14:00", "end": "16:00"},
        ],
        "fallback_windows": [
            {"start": "10:00", "end": "12:00"},
        ],
        "min_slot_gap_min": 3,
        "quota_mode": "ramp",
        "daily_limit": 2,
        "same_owner_interval_min": 1,
        "same_owner_jitter_min": 1,
        "between_owners_interval_min": 5,
        "between_owners_jitter_min": 3,
        "same_account_min_interval_min": 60,
        "idle_poll_interval_min": 10,
        "html_layout": "interleave",
        "dry_run": False,
        "auto_writeback": True,
        "only_unpublished_rows": True,
    }


def _normalize_autopilot_config(raw: dict[str, Any] | None, fallback_url: str = "") -> dict[str, Any]:
    base = _default_autopilot_config(fallback_url)
    if not isinstance(raw, dict):
        return base
    sheet_url = str(raw.get("sheet_url") or base["sheet_url"]).strip()
    plats = [p for p in (raw.get("platforms") or base["platforms"]) if p in SUPPORTED_PLATFORMS]
    if not plats:
        plats = list(SUPPORTED_PLATFORMS.keys())

    # 兼容旧版未保存 schedule_mode 的存量配置：平滑升级到新版默认值
    is_legacy_saved = "schedule_mode" not in raw and "time_windows" not in raw
    schedule_mode = raw.get("schedule_mode") if raw.get("schedule_mode") in ("time_windows", "fixed_interval") else base["schedule_mode"]
    quota_mode = raw.get("quota_mode") if raw.get("quota_mode") in ("ramp", "fixed") else base["quota_mode"]

    raw_tw = raw.get("time_windows") if "time_windows" in raw else base["time_windows"]
    time_windows = _normalize_time_windows(
        raw_tw,
        allow_empty=(schedule_mode != "time_windows"),
        label="主发送时间段",
    )
    raw_fw = raw.get("fallback_windows") if "fallback_windows" in raw else base["fallback_windows"]
    fallback_windows = _normalize_time_windows(
        raw_fw,
        allow_empty=True,
        label="备用（其他）时间段",
    )
    if schedule_mode == "time_windows":
        _collect_all_windows({"time_windows": time_windows, "fallback_windows": fallback_windows}, strict_overlap=True)

    min_slot_gap_min = max(3, min(120, int(raw.get("min_slot_gap_min", base["min_slot_gap_min"]))))
    daily_limit = max(1, min(50, int(raw.get("daily_limit", base["daily_limit"]))))
    same_min = max(0, min(120, int(raw.get("same_owner_interval_min", base["same_owner_interval_min"]))))
    same_jitter = max(0, min(30, int(raw.get("same_owner_jitter_min", base["same_owner_jitter_min"]))))
    default_between = base["between_owners_interval_min"]
    between_min_raw = default_between if is_legacy_saved else raw.get("between_owners_interval_min", default_between)
    between_min = max(1, min(1440, int(between_min_raw)))
    between_jitter = max(0, min(60, int(raw.get("between_owners_jitter_min", base["between_owners_jitter_min"]))))
    same_acc_min = max(0, min(1440, int(raw.get("same_account_min_interval_min", base["same_account_min_interval_min"]))))
    idle_min = max(1, min(240, int(raw.get("idle_poll_interval_min", base["idle_poll_interval_min"]))))
    html_layout = raw.get("html_layout") if raw.get("html_layout") in ("interleave", "bottom") else "interleave"
    return {
        "sheet_url": sheet_url,
        "platforms": plats,
        "schedule_mode": schedule_mode,
        "time_windows": time_windows,
        "fallback_windows": fallback_windows,
        "min_slot_gap_min": min_slot_gap_min,
        "quota_mode": quota_mode,
        "daily_limit": daily_limit,
        "same_owner_interval_min": same_min,
        "same_owner_jitter_min": same_jitter,
        "between_owners_interval_min": between_min,
        "between_owners_jitter_min": between_jitter,
        "same_account_min_interval_min": same_acc_min,
        "idle_poll_interval_min": idle_min,
        "html_layout": html_layout,
        "dry_run": bool(raw.get("dry_run", False)),
        "auto_writeback": bool(raw.get("auto_writeback", True)),
        "only_unpublished_rows": bool(raw.get("only_unpublished_rows", True)),
    }


def _load_autopilot_config(conn: sqlite3.Connection) -> dict[str, Any]:
    fallback_url = _get_saved_sheet_url(conn)
    saved = _read_scoped_setting_json(conn, SETTING_AUTOPILOT_CFG_KEY, None)
    return _normalize_autopilot_config(saved, fallback_url=fallback_url)


def _save_autopilot_config(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    norm = _normalize_autopilot_config(cfg, fallback_url=_get_saved_sheet_url(conn))
    _write_scoped_setting_json(conn, SETTING_AUTOPILOT_CFG_KEY, norm)
    return norm


def _compute_ramp_stage(sent_days: int) -> tuple[int, int, int]:
    """按 6 个活跃发送天为 1 周计算账号阶段与每日随机篇数区间 (week_stage, min_limit, max_limit)。"""
    days = max(0, int(sent_days))
    week_stage = (days // _RAMP_DAYS_PER_WEEK) + 1
    if week_stage == 1:
        return 1, 1, 3
    if week_stage == 2:
        return 2, 3, 4
    return week_stage, 4, 5


def _get_account_owner_map(
    conn: sqlite3.Connection,
    account_ids: list[int],
) -> tuple[dict[int, int], dict[int, list[int]]]:
    """查询账号与归属人的映射，返回 (acc_to_owner, owner_to_all_accs)。
    owner_to_all_accs 包含这些归属人名下的全部已绑定账号，便于同人多平台统一当日配额。
    """
    if not account_ids or not _db.table_exists(conn, "account_owner_bindings"):
        return {}, {}
    uniq_ids = sorted({int(aid) for aid in account_ids})
    ph = ",".join("?" * len(uniq_ids))
    acc_to_owner: dict[int, int] = {}
    owner_ids: set[int] = set()
    for r in conn.execute(
        f"SELECT account_id, owner_id FROM account_owner_bindings WHERE account_id IN ({ph})",
        tuple(uniq_ids),
    ).fetchall():
        if r["owner_id"] is None:
            continue
        aid = int(r["account_id"])
        oid = int(r["owner_id"])
        acc_to_owner[aid] = oid
        owner_ids.add(oid)
    owner_to_all_accs: dict[int, list[int]] = {}
    if owner_ids:
        oph = ",".join("?" * len(owner_ids))
        for r in conn.execute(
            f"SELECT account_id, owner_id FROM account_owner_bindings WHERE owner_id IN ({oph}) ORDER BY account_id ASC",
            tuple(sorted(owner_ids)),
        ).fetchall():
            aid = int(r["account_id"])
            oid = int(r["owner_id"])
            acc_to_owner[aid] = oid
            owner_to_all_accs.setdefault(oid, []).append(aid)
    return acc_to_owner, owner_to_all_accs


def _get_owner_sent_days_before(
    conn: sqlite3.Connection,
    today_str: str,
) -> dict[int, int]:
    """统计每个归属人（合并其名下所有平台账号）在 today_str 之前实际有正式发布成功记录的不同自然日天数。"""
    if not _db.table_exists(conn, "account_owner_bindings"):
        return {}
    days_by_owner: dict[int, int] = {}
    for r in conn.execute(
        """
        SELECT b.owner_id,
               COUNT(DISTINCT substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10)) AS days_cnt
        FROM tencent_batch_tasks t
        JOIN tencent_batch_runs r ON r.id = t.run_id
        JOIN account_owner_bindings b ON b.account_id = t.account_id
        WHERE r.dry_run = 0
          AND t.status = 'success'
          AND length(substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10)) = 10
          AND substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10) < ?
        GROUP BY b.owner_id
        """,
        (today_str,),
    ).fetchall():
        if r["owner_id"] is not None:
            days_by_owner[int(r["owner_id"])] = int(r["days_cnt"] or 0)
    return days_by_owner


def _get_account_sent_days_before(
    conn: sqlite3.Connection,
    today_str: str,
) -> dict[int, int]:
    """统计每个账号在 today_str 之前实际有正式发布成功记录的不同自然日天数（未绑定归属人时兜底使用）。"""
    days_by_acc: dict[int, int] = {}
    for r in conn.execute(
        """
        SELECT t.account_id,
               COUNT(DISTINCT substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10)) AS days_cnt
        FROM tencent_batch_tasks t
        JOIN tencent_batch_runs r ON r.id = t.run_id
        WHERE r.dry_run = 0
          AND t.status = 'success'
          AND length(substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10)) = 10
          AND substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10) < ?
        GROUP BY t.account_id
        """,
        (today_str,),
    ).fetchall():
        days_by_acc[int(r["account_id"])] = int(r["days_cnt"] or 0)
    return days_by_acc


def _get_platform_fixed_daily_limit_by_acc(
    conn: sqlite3.Connection,
    account_ids: list[int],
) -> dict[int, int]:
    """查询账号所属平台是否声明了固定每日发送上限（如 B 站固定为 1，不参与随机抽签）。"""
    if not account_ids:
        return {}
    pid_to_fixed = {
        int(cfg["id"]): int(cfg["fixed_daily_limit"])
        for cfg in SUPPORTED_PLATFORMS.values()
        if cfg.get("fixed_daily_limit") is not None
    }
    if not pid_to_fixed or not _db.table_exists(conn, "user_info"):
        return {}
    uniq_ids = sorted({int(aid) for aid in account_ids})
    ph = ",".join("?" * len(uniq_ids))
    out: dict[int, int] = {}
    for r in conn.execute(
        f"SELECT id, type FROM user_info WHERE id IN ({ph})",
        uniq_ids,
    ).fetchall():
        lim = pid_to_fixed.get(int(r["type"]))
        if lim is not None:
            out[int(r["id"])] = max(1, lim)
    return out


def _get_or_create_daily_account_quotas(
    conn: sqlite3.Connection,
    account_ids: list[int],
    today_str: str,
    rng: random.Random | None = None,
) -> dict[int, dict[str, Any]]:
    """读取或首次随机生成并锁定今日各账号的阶梯养号每日配额。

    同一归属人名下的非固定配额平台账号统一共享同一套当日配额（同一已发天数、周阶段与当日随机篇数），
    避免同一人在同一天内各平台每日发送数量不一致；配置了 fixed_daily_limit 的平台（如 B 站固定为 1）
    按固定上限独立锁定，不参与随机抽签，也不影响同人其他平台的随机配额；未绑定归属人的账号按单账号独立计算。
    """
    if not account_ids:
        return {}
    uniq_ids = sorted({int(aid) for aid in account_ids})
    acc_to_owner, owner_to_all_accs = _get_account_owner_map(conn, uniq_ids)

    query_ids = sorted(set(uniq_ids) | {aid for accs in owner_to_all_accs.values() for aid in accs})
    fixed_limit_by_acc = _get_platform_fixed_daily_limit_by_acc(conn, query_ids)

    existing: dict[int, dict[str, Any]] = {}
    placeholders = ",".join("?" * len(query_ids))
    for r in conn.execute(
        f"""
        SELECT account_id, sent_days, week_stage, min_limit, max_limit, daily_limit
        FROM tencent_account_daily_quotas
        WHERE day = ? AND account_id IN ({placeholders})
        """,
        (today_str, *query_ids),
    ).fetchall():
        existing[int(r["account_id"])] = {
            "sent_days": int(r["sent_days"]),
            "week_stage": int(r["week_stage"]),
            "min_limit": int(r["min_limit"]),
            "max_limit": int(r["max_limit"]),
            "daily_limit": int(r["daily_limit"]),
        }

    # 按归属人分组：同人名下「非固定配额」账号共享随机抽签，「固定配额」账号（如 B 站=1）单独锁定
    groups: list[tuple[int | None, list[int]]] = []
    fixed_acc_ids: list[int] = []
    seen_owners: set[int] = set()
    seen_fixed: set[int] = set()
    for aid in uniq_ids:
        oid = acc_to_owner.get(aid)
        if oid is not None:
            if oid not in seen_owners:
                seen_owners.add(oid)
                all_members = sorted(set(owner_to_all_accs.get(oid, [])) | {aid})
                normal_members = [m for m in all_members if m not in fixed_limit_by_acc]
                if normal_members:
                    groups.append((oid, normal_members))
                for m in all_members:
                    if m in fixed_limit_by_acc and m not in seen_fixed:
                        seen_fixed.add(m)
                        fixed_acc_ids.append(m)
        else:
            if aid in fixed_limit_by_acc:
                if aid not in seen_fixed:
                    seen_fixed.add(aid)
                    fixed_acc_ids.append(aid)
            else:
                groups.append((None, [aid]))

    need_write = False
    for oid, members in groups:
        if any(m not in existing for m in members):
            need_write = True
            break
        if oid is not None and len(members) > 1:
            first = existing[members[0]]
            if any(existing[m] != first for m in members[1:]):
                need_write = True
                break
    if not need_write:
        for aid in fixed_acc_ids:
            flim = fixed_limit_by_acc[aid]
            ex = existing.get(aid)
            if not ex or ex["daily_limit"] != flim or ex["min_limit"] != flim or ex["max_limit"] != flim:
                need_write = True
                break

    if need_write:
        owner_sent_days_map = _get_owner_sent_days_before(conn, today_str) if (seen_owners or fixed_acc_ids) else {}
        acc_sent_days_map = (
            _get_account_sent_days_before(conn, today_str)
            if (any(oid is None for oid, _ in groups) or fixed_acc_ids)
            else {}
        )
        rand = rng or random
        now_iso = datetime.now().isoformat()

        def _upsert_quota(aid: int, canonical: dict[str, Any]) -> None:
            if aid not in existing:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tencent_account_daily_quotas
                        (day, account_id, sent_days, week_stage, min_limit, max_limit, daily_limit, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        today_str,
                        aid,
                        canonical["sent_days"],
                        canonical["week_stage"],
                        canonical["min_limit"],
                        canonical["max_limit"],
                        canonical["daily_limit"],
                        now_iso,
                    ),
                )
            elif existing[aid] != canonical:
                conn.execute(
                    """
                    UPDATE tencent_account_daily_quotas
                    SET sent_days = ?, week_stage = ?, min_limit = ?, max_limit = ?, daily_limit = ?
                    WHERE day = ? AND account_id = ?
                    """,
                    (
                        canonical["sent_days"],
                        canonical["week_stage"],
                        canonical["min_limit"],
                        canonical["max_limit"],
                        canonical["daily_limit"],
                        today_str,
                        aid,
                    ),
                )

        for oid, members in groups:
            present = [existing[m] for m in members if m in existing]
            if present and all(p == present[0] for p in present):
                # 同人已有统一锁定的当日配额，新增兄弟账号直接继承
                canonical = present[0]
            elif present:
                # 兼容升级：若同人名下存量当日配额不一致，按该人真实阶段对齐统一
                sent_days = (
                    owner_sent_days_map.get(oid, 0)
                    if oid is not None
                    else acc_sent_days_map.get(members[0], 0)
                )
                week_stage, min_lim, max_lim = _compute_ramp_stage(sent_days)
                max_prev = max(p["daily_limit"] for p in present)
                aligned_limit = min(max_lim, max(min_lim, max_prev))
                canonical = {
                    "sent_days": sent_days,
                    "week_stage": week_stage,
                    "min_limit": min_lim,
                    "max_limit": max_lim,
                    "daily_limit": aligned_limit,
                }
            else:
                # 今日首次为该归属人抽签：同一人只抽一次，名下非固定配额平台共享
                sent_days = (
                    owner_sent_days_map.get(oid, 0)
                    if oid is not None
                    else acc_sent_days_map.get(members[0], 0)
                )
                week_stage, min_lim, max_lim = _compute_ramp_stage(sent_days)
                drawn = rand.randint(min_lim, max_lim)
                canonical = {
                    "sent_days": sent_days,
                    "week_stage": week_stage,
                    "min_limit": min_lim,
                    "max_limit": max_lim,
                    "daily_limit": drawn,
                }

            for aid in members:
                _upsert_quota(aid, canonical)

        for aid in fixed_acc_ids:
            flim = fixed_limit_by_acc[aid]
            oid = acc_to_owner.get(aid)
            sent_days = owner_sent_days_map.get(oid, 0) if oid is not None else acc_sent_days_map.get(aid, 0)
            week_stage, _, _ = _compute_ramp_stage(sent_days)
            canonical = {
                "sent_days": sent_days,
                "week_stage": week_stage,
                "min_limit": flim,
                "max_limit": flim,
                "daily_limit": flim,
            }
            _upsert_quota(aid, canonical)

        conn.commit()
        req_ph = ",".join("?" * len(uniq_ids))
        existing = {}
        for r in conn.execute(
            f"""
            SELECT account_id, sent_days, week_stage, min_limit, max_limit, daily_limit
            FROM tencent_account_daily_quotas
            WHERE day = ? AND account_id IN ({req_ph})
            """,
            (today_str, *uniq_ids),
        ).fetchall():
            existing[int(r["account_id"])] = {
                "sent_days": int(r["sent_days"]),
                "week_stage": int(r["week_stage"]),
                "min_limit": int(r["min_limit"]),
                "max_limit": int(r["max_limit"]),
                "daily_limit": int(r["daily_limit"]),
            }

    return {aid: existing[aid] for aid in uniq_ids if aid in existing}


def _uses_ramp_quota(cfg: dict[str, Any]) -> bool:
    if "quota_mode" in cfg:
        return cfg.get("quota_mode") == "ramp"
    # 兼容旧测试/旧调用：未显式传 quota_mode 但传了 daily_limit 时走固定上限
    return "daily_limit" not in cfg


def _resolve_account_quotas(
    conn: sqlite3.Connection,
    account_ids: list[int],
    cfg: dict[str, Any],
    today_str: str,
    rng: random.Random | None = None,
) -> dict[int, dict[str, Any]]:
    if _uses_ramp_quota(cfg):
        return _get_or_create_daily_account_quotas(conn, account_ids, today_str, rng=rng)
    fixed_limit = max(1, int(cfg.get("daily_limit") or 2))
    fixed_limit_by_acc = _get_platform_fixed_daily_limit_by_acc(conn, account_ids)
    acc_to_owner, _ = _get_account_owner_map(conn, account_ids)
    owner_sent_days_map = _get_owner_sent_days_before(conn, today_str) if acc_to_owner else {}
    acc_sent_days_map = _get_account_sent_days_before(conn, today_str)
    out: dict[int, dict[str, Any]] = {}
    for aid in account_ids:
        int_aid = int(aid)
        oid = acc_to_owner.get(int_aid)
        sent_days = owner_sent_days_map.get(oid, 0) if oid is not None else acc_sent_days_map.get(int_aid, 0)
        week_stage, _, _ = _compute_ramp_stage(sent_days)
        eff_limit = fixed_limit_by_acc.get(int_aid, fixed_limit)
        out[int_aid] = {
            "sent_days": sent_days,
            "week_stage": week_stage,
            "min_limit": eff_limit,
            "max_limit": eff_limit,
            "daily_limit": eff_limit,
        }
    return out


def _get_today_account_usage(
    conn: sqlite3.Connection,
    today_str: str | None = None,
) -> tuple[dict[int, int], dict[tuple[str, str, int], int]]:
    """统计今日各账号正式发布成功数，以及今日每条任务失败次数（用于防死循环）。"""
    day = today_str or datetime.now().strftime("%Y-%m-%d")
    succ_by_acc: dict[int, int] = {}
    for r in conn.execute(
        """
        SELECT t.account_id, COUNT(*) AS cnt
        FROM tencent_batch_tasks t
        JOIN tencent_batch_runs r ON r.id = t.run_id
        WHERE r.dry_run = 0
          AND t.status = 'success'
          AND substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10) = ?
        GROUP BY t.account_id
        """,
        (day,),
    ).fetchall():
        succ_by_acc[int(r["account_id"])] = int(r["cnt"] or 0)

    fails_by_triple: dict[tuple[str, str, int], int] = {}
    for r in conn.execute(
        """
        SELECT t.row_code, t.platform, t.account_id, COUNT(*) AS cnt
        FROM tencent_batch_tasks t
        WHERE t.status = 'failed'
          AND substr(COALESCE(NULLIF(t.finished_at, ''), t.created_at), 1, 10) = ?
        GROUP BY t.row_code, t.platform, t.account_id
        """,
        (day,),
    ).fetchall():
        fails_by_triple[(r["row_code"], r["platform"], int(r["account_id"]))] = int(r["cnt"] or 0)

    return succ_by_acc, fails_by_triple


def _get_account_last_finished_map(
    conn: sqlite3.Connection,
    today_str: str,
) -> dict[int, datetime]:
    """获取每个账号截至 today_str 最近一次正式发布成功时的发完时间（finished_at）。"""
    out: dict[int, datetime] = {}
    for r in conn.execute(
        """
        SELECT t.account_id, MAX(t.finished_at) AS last_finished
        FROM tencent_batch_tasks t
        JOIN tencent_batch_runs r ON r.id = t.run_id
        WHERE r.dry_run = 0
          AND t.status = 'success'
          AND COALESCE(t.finished_at, '') != ''
          AND substr(t.finished_at, 1, 10) <= ?
        GROUP BY t.account_id
        """,
        (today_str,),
    ).fetchall():
        raw = str(r["last_finished"] or "").strip()
        if not raw:
            continue
        try:
            out[int(r["account_id"])] = datetime.fromisoformat(raw)
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------------------
# 多时间段加权随机排程器（支持最小间距 ≥3 分钟 + 主时段不足溢出至备用时段）
# ---------------------------------------------------------------------------

def _clip_windows_to_segments(
    windows: list[dict[str, str]],
    day_str: str,
    now_dt: datetime,
) -> list[tuple[int, int]]:
    """把 HH:MM 时间段按当前时刻裁剪为当日剩余的秒级区间列表 [(start_sec, end_sec), ...]。"""
    now_day = now_dt.strftime("%Y-%m-%d")
    if day_str < now_day:
        return []
    cur_sec = (
        now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
        if day_str == now_day
        else 0
    )
    segs: list[tuple[int, int]] = []
    for w in windows or []:
        s_sec = _parse_hhmm_to_sec(w["start"])
        e_sec = _parse_hhmm_to_sec(w["end"])
        eff_s = max(s_sec, cur_sec)
        if e_sec > eff_s:
            segs.append((eff_s, e_sec))
    segs.sort()
    return segs


def _subtract_intervals(
    segs: list[tuple[int, int]],
    forbidden: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """从区间列表 segs 中减去若干禁止区间 forbidden。"""
    if not segs or not forbidden:
        return list(segs)
    cur = list(segs)
    for fs, fe in forbidden:
        if fe <= fs:
            continue
        nxt: list[tuple[int, int]] = []
        for s, e in cur:
            if fe <= s or fs >= e:
                nxt.append((s, e))
            else:
                if fs > s:
                    nxt.append((s, fs))
                if fe < e:
                    nxt.append((fe, e))
        cur = nxt
        if not cur:
            break
    return cur


def _max_slots_in_segs(segs: list[tuple[int, int]], min_gap_sec: int) -> int:
    total = sum(e - s for s, e in segs)
    if total <= 0:
        return 0
    g = max(1, int(min_gap_sec))
    return int((total - 1) // g) + 1


def _offset_to_sec(segs: list[tuple[int, int]], offset: int) -> int:
    rem = offset
    for s, e in segs:
        dur = e - s
        if rem < dur:
            return s + rem
        rem -= dur
    return segs[-1][1] - 1


def _sample_spaced_times_in_segs(
    segs: list[tuple[int, int]],
    count: int,
    min_gap_sec: int,
    rng: random.Random | None = None,
) -> list[int]:
    """在多段可用区间内按时长比例无偏均匀随机抽取 count 个秒级时间点，严格保证相邻间隔 >= min_gap_sec。"""
    if count <= 0 or not segs:
        return []
    total = sum(e - s for s, e in segs)
    if total <= 0:
        return []
    g = max(1, int(min_gap_sec))
    max_k = _max_slots_in_segs(segs, g)
    k = min(count, max_k)
    if k <= 0:
        return []
    rand = rng or random
    free_span = (total - 1) - (k - 1) * g
    if free_span <= 0:
        offsets = [i * g for i in range(k)]
    else:
        picks = sorted(rand.randint(0, free_span) for _ in range(k))
        offsets = [picks[i] + i * g for i in range(k)]
    return [_offset_to_sec(segs, off) for off in offsets]


def _sec_to_day_iso(day_str: str, sec: int) -> str:
    base = datetime.strptime(day_str, "%Y-%m-%d")
    dt = base + timedelta(seconds=max(0, min(24 * 3600 - 1, int(sec))))
    return dt.isoformat(timespec="seconds")


def _plan_daily_time_slots(
    day_str: str,
    now_dt: datetime,
    owner_plans: list[dict[str, Any]] | list[int],
    cfg: dict[str, Any],
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """按「每人每时段最多 1 次、首个可用时段全员必发、其余任务随机分配到剩余时段」生成当日时间槽。

    - 主时间段与备用时间段合并为统一按时间排序的时段列表
    - 每个时间槽绑定具体的 (owner_id, owner_name, window_index)
    - 若当日首个配置时段已过，自动把当前尚未结束的最早时段作为今日第 1 时段；剩余时段不足时多余任务计入 unscheduled_count
    """
    norm_plans: list[dict[str, Any]] = []
    for i, entry in enumerate(owner_plans or []):
        if isinstance(entry, dict):
            rem = max(0, int(entry.get("remaining") or 0))
            if rem <= 0:
                continue
            norm_plans.append(
                {
                    "owner_id": entry.get("owner_id"),
                    "owner_name": str(entry.get("owner_name") or ""),
                    "remaining": rem,
                    "used_window_indices": {int(x) for x in (entry.get("used_window_indices") or ())},
                }
            )
        else:
            rem = max(0, int(entry or 0))
            if rem <= 0:
                continue
            norm_plans.append(
                {
                    "owner_id": i + 1,
                    "owner_name": f"人员{i + 1}",
                    "remaining": rem,
                    "used_window_indices": set(),
                }
            )

    total_needed = sum(p["remaining"] for p in norm_plans)
    if total_needed <= 0:
        return {
            "slots": [],
            "total_needed": 0,
            "primary_count": 0,
            "fallback_count": 0,
            "unscheduled_count": 0,
        }

    all_windows = _collect_all_windows(cfg, strict_overlap=False)
    now_day = now_dt.strftime("%Y-%m-%d")
    if day_str < now_day:
        avail_windows: list[dict[str, Any]] = []
    else:
        cur_sec = (
            now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
            if day_str == now_day
            else 0
        )
        avail_windows = []
        for w in all_windows:
            eff_s = max(w["start_sec"], cur_sec)
            if w["end_sec"] > eff_s:
                avail_windows.append({**w, "eff_start": eff_s})

    if not avail_windows:
        return {
            "slots": [],
            "total_needed": total_needed,
            "primary_count": 0,
            "fallback_count": 0,
            "unscheduled_count": total_needed,
        }

    rand = rng or random
    min_gap_sec = max(180, int(cfg.get("min_slot_gap_min", 3)) * 60)
    pref_gap_sec = max(min_gap_sec, int(cfg.get("between_owners_interval_min", 5)) * 60)

    first_w = avail_windows[0]
    other_ws = avail_windows[1:]
    window_buckets: dict[int, list[tuple[int | None, str]]] = {}
    unscheduled = 0

    for op in norm_plans:
        rem = op["remaining"]
        used_w = op["used_window_indices"]
        chosen: list[dict[str, Any]] = []

        if first_w["idx"] not in used_w:
            # 第 1 个可用时间段内，每个人员必安排 1 次发送
            chosen.append(first_w)
            extra_need = rem - 1
        else:
            extra_need = rem

        if extra_need > 0:
            cand_others = [w for w in other_ws if w["idx"] not in used_w]
            if cand_others:
                take = min(extra_need, len(cand_others))
                chosen.extend(rand.sample(cand_others, take))

        unscheduled += max(0, rem - len(chosen))
        for w in chosen:
            window_buckets.setdefault(w["idx"], []).append((op["owner_id"], op["owner_name"]))

    slots: list[dict[str, Any]] = []
    for w in avail_windows:
        assigned = window_buckets.get(w["idx"]) or []
        if not assigned:
            continue
        rand.shuffle(assigned)
        seg = [(w["eff_start"], w["end_sec"])]
        n_need = len(assigned)
        cap_min = _max_slots_in_segs(seg, min_gap_sec)
        n_fit = min(n_need, cap_min)
        if n_fit < n_need:
            unscheduled += n_need - n_fit
        if n_fit <= 0:
            continue
        gap = pref_gap_sec if n_fit <= _max_slots_in_segs(seg, pref_gap_sec) else min_gap_sec
        secs = _sample_spaced_times_in_segs(seg, n_fit, gap, rng=rand)
        for sec, (oid, oname) in zip(secs, assigned[:n_fit]):
            slots.append(
                {
                    "scheduled_at": _sec_to_day_iso(day_str, sec),
                    "window_type": w["window_type"],
                    "window_index": w["idx"],
                    "owner_id": oid,
                    "owner_name": oname,
                }
            )

    slots.sort(key=lambda s: (s["scheduled_at"], s["window_index"]))
    return {
        "slots": slots,
        "total_needed": total_needed,
        "primary_count": sum(1 for s in slots if s["window_type"] == "primary"),
        "fallback_count": sum(1 for s in slots if s["window_type"] == "fallback"),
        "unscheduled_count": unscheduled,
    }


def _is_time_in_allowed_windows(dt: datetime, cfg: dict[str, Any]) -> tuple[bool, str]:
    """判断给定时刻是否落在主时段或备用时段内，返回 (in_window, 'primary'|'fallback'|'')。"""
    sec = dt.hour * 3600 + dt.minute * 60 + dt.second
    for w in cfg.get("time_windows") or []:
        if _parse_hhmm_to_sec(w["start"]) <= sec < _parse_hhmm_to_sec(w["end"]):
            return True, "primary"
    for w in cfg.get("fallback_windows") or []:
        if _parse_hhmm_to_sec(w["start"]) <= sec < _parse_hhmm_to_sec(w["end"]):
            return True, "fallback"
    return False, ""


def _next_window_start_after(now_dt: datetime, cfg: dict[str, Any]) -> datetime | None:
    """查找 now_dt 之后最近一个主时段或备用时段的开始时间（今天剩余或明天首个）。"""
    all_w = list(cfg.get("time_windows") or []) + list(cfg.get("fallback_windows") or [])
    if not all_w:
        return None
    cur_sec = now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second
    today_base = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    today_starts = sorted(
        _parse_hhmm_to_sec(w["start"])
        for w in all_w
        if _parse_hhmm_to_sec(w["start"]) > cur_sec
    )
    if today_starts:
        return today_base + timedelta(seconds=today_starts[0])
    # 明天取最早一个时段的开始时间
    earliest_starts = sorted(_parse_hhmm_to_sec(w["start"]) for w in all_w)
    return today_base + timedelta(days=1, seconds=earliest_starts[0])


def _compute_owner_remaining_plans(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    today_str: str,
    rng: random.Random | None = None,
) -> list[dict[str, Any]]:
    """计算当前所有有剩余配额的归属人今日还需发送的计划列表（含 owner_id、owner_name、remaining）。"""
    valid_platforms = set(p for p in (cfg.get("platforms") or []) if p in SUPPORTED_PLATFORMS)
    accounts_by_plat = _list_platform_accounts(conn)
    owners, _ = _list_owners_summary(conn, accounts_by_plat)
    all_accs = [
        a
        for pkey, accs in accounts_by_plat.items()
        if pkey in valid_platforms
        for a in accs
        if a.get("valid") and not a.get("excluded") and a.get("owner_id") is not None
    ]
    if not all_accs:
        return []
    quotas = _resolve_account_quotas(conn, [a["id"] for a in all_accs], cfg, today_str, rng=rng)
    succ_by_acc, _ = _get_today_account_usage(conn, today_str=today_str)

    by_owner: dict[int, list[dict[str, Any]]] = {}
    for a in all_accs:
        by_owner.setdefault(int(a["owner_id"]), []).append(a)

    plans: list[dict[str, Any]] = []
    for o in owners:
        owned = by_owner.get(o["id"]) or []
        if not owned:
            continue
        rem = max(
            (max(0, quotas[a["id"]]["daily_limit"] - succ_by_acc.get(a["id"], 0)) for a in owned),
            default=0,
        )
        if rem > 0:
            plans.append(
                {
                    "owner_id": int(o["id"]),
                    "owner_name": str(o["name"] or ""),
                    "remaining": rem,
                    "used_window_indices": set(),
                }
            )
    return plans


def _compute_owner_remaining_rounds(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    today_str: str,
    rng: random.Random | None = None,
) -> list[int]:
    """计算当前所有有剩余配额的归属人今日分别还需发送的轮数列表。"""
    return [p["remaining"] for p in _compute_owner_remaining_plans(conn, cfg, today_str, rng=rng)]


def _load_today_slots(conn: sqlite3.Connection, today_str: str, scope_key: str | None = None) -> list[dict[str, Any]]:
    wkey = _get_scope_key() if scope_key is None else scope_key
    rows = conn.execute(
        """
        SELECT id, day, worker_id, slot_index, scheduled_at, window_type, window_index,
               owner_id, status, run_id, row_code, owner_name, note, created_at, executed_at
        FROM tencent_autopilot_daily_slots
        WHERE day = ? AND worker_id = ?
        ORDER BY scheduled_at ASC, slot_index ASC
        """,
        (today_str, wkey),
    ).fetchall()
    return [dict(r) for r in rows]


def _ensure_today_schedule(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    now_dt: datetime | None = None,
    force_regenerate: bool = False,
    rebalance_stale: bool = False,
    rng: random.Random | None = None,
    scope_key: str | None = None,
) -> dict[str, Any]:
    """确保本机今日定时时间槽表已生成（按 worker_id 隔离，多台电脑各自独立排表）。"""
    now = now_dt or datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    wkey = _get_scope_key() if scope_key is None else scope_key
    existing = _load_today_slots(conn, today_str, scope_key=wkey)

    stale_pending = False
    if rebalance_stale and existing:
        cutoff = (now - timedelta(minutes=2)).isoformat(timespec="seconds")
        stale_pending = any(
            s["status"] == "pending" and s["scheduled_at"] < cutoff
            for s in existing
        )
    # 兼容升级：若存在旧版未绑定 owner_id 的待发槽，自动重排为按人按时段绑定的时间槽
    legacy_unbound_pending = any(
        s["status"] == "pending" and s.get("owner_id") is None
        for s in existing
    )

    unscheduled_count = 0
    if cfg.get("schedule_mode", "time_windows") == "time_windows" and (
        force_regenerate or stale_pending or legacy_unbound_pending or not existing
    ):
        owner_plans = _compute_owner_remaining_plans(conn, cfg, today_str, rng=rng)
        # 统计每人今日已占用（已完成/运行中）的时间段，并扣除正在运行中的轮次
        running_by_owner: dict[int, int] = {}
        used_win_by_owner: dict[int, set[int]] = {}
        for s in existing:
            oid = s.get("owner_id")
            if oid is None:
                continue
            oid_int = int(oid)
            if s["status"] in ("done", "running"):
                used_win_by_owner.setdefault(oid_int, set()).add(int(s.get("window_index") or 0))
            if s["status"] == "running":
                running_by_owner[oid_int] = running_by_owner.get(oid_int, 0) + 1

        adj_plans: list[dict[str, Any]] = []
        for op in owner_plans:
            oid_int = int(op["owner_id"])
            rem = max(0, int(op["remaining"]) - running_by_owner.get(oid_int, 0))
            if rem <= 0:
                continue
            adj_plans.append(
                {
                    "owner_id": oid_int,
                    "owner_name": op["owner_name"],
                    "remaining": rem,
                    "used_window_indices": set(used_win_by_owner.get(oid_int, ())),
                }
            )

        plan = _plan_daily_time_slots(today_str, now, adj_plans, cfg, rng=rng)
        unscheduled_count = plan["unscheduled_count"]

        conn.execute(
            "DELETE FROM tencent_autopilot_daily_slots WHERE day = ? AND worker_id = ? AND status = 'pending'",
            (today_str, wkey),
        )
        max_idx_row = conn.execute(
            "SELECT COALESCE(MAX(slot_index), 0) AS mx FROM tencent_autopilot_daily_slots WHERE day = ? AND worker_id = ?",
            (today_str, wkey),
        ).fetchone()
        base_idx = int(max_idx_row["mx"] or 0)
        now_iso = now.isoformat(timespec="seconds")
        for i, sl in enumerate(plan["slots"], start=1):
            conn.execute(
                """
                INSERT INTO tencent_autopilot_daily_slots
                    (id, day, worker_id, slot_index, scheduled_at, window_type, window_index,
                     owner_id, owner_name, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    str(uuid.uuid4()),
                    today_str,
                    wkey,
                    base_idx + i,
                    sl["scheduled_at"],
                    sl["window_type"],
                    int(sl.get("window_index") or 0),
                    sl.get("owner_id"),
                    sl.get("owner_name") or "",
                    now_iso,
                ),
            )
        conn.commit()
        existing = _load_today_slots(conn, today_str, scope_key=wkey)

    summary = {
        "total": len(existing),
        "pending": sum(1 for s in existing if s["status"] == "pending"),
        "running": sum(1 for s in existing if s["status"] == "running"),
        "done": sum(1 for s in existing if s["status"] == "done"),
        "skipped": sum(1 for s in existing if s["status"] == "skipped"),
        "primary_count": sum(1 for s in existing if s["window_type"] == "primary"),
        "fallback_count": sum(1 for s in existing if s["window_type"] == "fallback"),
        "unscheduled_count": unscheduled_count,
    }
    return {"day": today_str, "slots": existing, "summary": summary}


def _build_today_quota_view(
    conn: sqlite3.Connection,
    cfg_or_limit: dict[str, Any] | int,
    today_str: str | None = None,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """生成前端配额看板：按归属人展示各账号的已发天数、周阶段、今日随机上限、已发数及 60 分钟冷却状态。"""
    now = now_dt or datetime.now()
    day = today_str or now.strftime("%Y-%m-%d")
    cfg = cfg_or_limit if isinstance(cfg_or_limit, dict) else {"quota_mode": "fixed", "daily_limit": int(cfg_or_limit)}
    same_acc_min = max(0, int(cfg.get("same_account_min_interval_min", 60)))

    accounts_by_plat = _list_platform_accounts(conn)
    owners, _ = _list_owners_summary(conn, accounts_by_plat)
    all_accs = [a for accs in accounts_by_plat.values() for a in accs]
    quotas = _resolve_account_quotas(conn, [a["id"] for a in all_accs], cfg, day)
    succ_by_acc, _ = _get_today_account_usage(conn, today_str=day)
    last_fin_map = _get_account_last_finished_map(conn, day)

    out: list[dict[str, Any]] = []
    for o in owners:
        oid = o["id"]
        owned = [a for a in all_accs if a.get("owner_id") == oid]
        acc_views = []
        for a in owned:
            aid = a["id"]
            qinfo = quotas[aid]
            used = succ_by_acc.get(aid, 0)
            limit = qinfo["daily_limit"]
            cooldown_until = ""
            last_dt = last_fin_map.get(aid)
            if last_dt and same_acc_min > 0 and last_dt <= now:
                ready_dt = last_dt + timedelta(minutes=same_acc_min)
                if ready_dt > now:
                    cooldown_until = ready_dt.isoformat(timespec="seconds")
            acc_views.append(
                {
                    "account_id": aid,
                    "platform": a["platform"],
                    "platform_name": a["platform_name"],
                    "account_name": a["name"],
                    "valid": a["valid"],
                    "excluded": bool(a.get("excluded")),
                    "used": used,
                    "limit": limit,
                    "remaining": max(0, limit - used),
                    "sent_days": qinfo["sent_days"],
                    "week_stage": qinfo["week_stage"],
                    "min_limit": qinfo["min_limit"],
                    "max_limit": qinfo["max_limit"],
                    "cooldown_until": cooldown_until,
                }
            )
        out.append(
            {
                "owner_id": oid,
                "owner_name": o["name"],
                "owner_type": o.get("owner_type") or "personal",
                "color": o.get("color") or "#6366f1",
                "accounts": acc_views,
            }
        )
    return out


def _pick_next_autopilot_round(
    conn: sqlite3.Connection,
    sheet_url: str,
    rows: list[dict[str, Any]],
    cfg: dict[str, Any],
    today_str: str | None = None,
    now_dt: datetime | None = None,
    target_owner_id: int | None = None,
) -> dict[str, Any]:
    """按账号阶梯随机上限 + 发完后 60 分钟防连发冷却 + 软广/硬广双 FIFO 队列，选出下一轮 1 条内容与 1 位归属人。

    返回:
        {
            "found": bool,
            "reason": "ok" | "account_cooldown" | "quota_full" | "no_content",
            "ready_at": str,  # reason == "account_cooldown" 时返回最早解禁时间
            "message": str,
            "row_code": str,
            "owner_name": str,
            "items": [...],
            "next_queue_ids": {"personal": [...], "enterprise": [...]},
        }
    """
    valid_platforms = [p for p in (cfg.get("platforms") or []) if p in SUPPORTED_PLATFORMS]
    if not valid_platforms:
        return {"found": False, "reason": "no_content", "message": "未配置任何目标平台", "items": []}

    eff_now = now_dt or datetime.now()
    day = today_str or eff_now.strftime("%Y-%m-%d")
    same_acc_min = max(0, int(cfg.get("same_account_min_interval_min", 60)))
    # 仅在传入显式 now_dt 或真实处于当天时启用发完后冷却校验，避免旧测试模拟历史日期被系统时钟误拦
    enforce_cooldown = same_acc_min > 0 and (
        now_dt is not None or day == eff_now.strftime("%Y-%m-%d")
    )

    all_accounts_by_plat = _list_platform_accounts(conn)
    owners, _ = _list_owners_summary(conn, all_accounts_by_plat)
    owner_by_id = {o["id"]: o for o in owners}
    owner_by_name = {o["name"].strip(): o for o in owners if o.get("name")}
    succ_by_acc, fails_by_triple = _get_today_account_usage(conn, today_str=day)
    last_fin_map = _get_account_last_finished_map(conn, day) if enforce_cooldown else {}

    # 索引：owner_id -> platform -> [valid & non-excluded accounts]
    owner_plat_accs: dict[int, dict[str, list[dict[str, Any]]]] = {}
    all_valid_acc_ids: list[int] = []
    for pkey in valid_platforms:
        for acc in all_accounts_by_plat.get(pkey, []):
            oid = acc.get("owner_id")
            if oid is not None and acc.get("valid") and not acc.get("excluded"):
                owner_plat_accs.setdefault(int(oid), {}).setdefault(pkey, []).append(acc)
                all_valid_acc_ids.append(int(acc["id"]))

    quotas_by_acc = _resolve_account_quotas(conn, all_valid_acc_ids, cfg, day)
    queues = _load_fifo_queues(conn, owners)
    work_queues = {
        "personal": list(queues["personal"]),
        "enterprise": list(queues["enterprise"]),
    }
    xhs_keywords = _get_xhs_block_keywords(conn)
    owner_last_bucket = _load_owner_last_xhs_bucket(conn)

    # 全网正式发布已成功或正在执行中的记录（防多台电脑重复发布同一行同平台）
    done_code_plat: set[tuple[str, str]] = set()
    published_any_codes: set[str] = set()
    for r in conn.execute(
        """
        SELECT t.row_code, t.platform
        FROM tencent_batch_tasks t
        JOIN tencent_batch_runs r ON r.id = t.run_id
        WHERE t.sheet_url = ?
          AND t.status IN ('pending', 'running', 'success')
          AND r.dry_run = 0
        """,
        (sheet_url,),
    ).fetchall():
        done_code_plat.add((r["row_code"], r["platform"]))
        published_any_codes.add(r["row_code"])

    only_unpublished = bool(cfg.get("only_unpublished_rows", True))

    # 多设备行级认领表：跳过已被其他电脑正在发或已归属其他电脑归属人的行
    active_claims = _load_active_row_claims(conn, sheet_url, now_dt=eff_now)
    own_owner_names = set(owner_by_name.keys())

    def _acc_limit(acc_id: int) -> int:
        info = quotas_by_acc.get(int(acc_id))
        return info["daily_limit"] if info else max(1, int(cfg.get("daily_limit") or 2))

    def _eligible_accounts(
        oid: int,
        code: str,
        needed_plats: list[str],
    ) -> tuple[list[tuple[str, dict[str, Any]]], bool, datetime | None]:
        """返回 (可用(platform, account)列表, 是否因今日配额已满被拦截, 本人全部冷却解禁时间)。

        若该归属人在待发平台中有剩余配额的账号仍处于发完后 60 分钟冷却内，
        整体等待本人全部冷却解禁（让同条文案各平台保持同步上线，并允许 FIFO 先调度下一位就绪人员）。
        """
        plat_map = owner_plat_accs.get(oid, {})
        candidates: list[tuple[str, dict[str, Any]]] = []
        blocked_by_quota = False
        owner_cooldown_until: datetime | None = None

        for pkey in needed_plats:
            for acc in plat_map.get(pkey, []):
                aid = int(acc["id"])
                used = succ_by_acc.get(aid, 0)
                if used >= _acc_limit(aid):
                    blocked_by_quota = True
                    continue
                if fails_by_triple.get((code, pkey, aid), 0) >= _AUTOPILOT_MAX_FAILS_PER_DAY:
                    continue
                if enforce_cooldown:
                    last_dt = last_fin_map.get(aid)
                    if last_dt and last_dt <= eff_now:
                        ready_dt = last_dt + timedelta(minutes=same_acc_min)
                        if ready_dt > eff_now:
                            if owner_cooldown_until is None or ready_dt > owner_cooldown_until:
                                owner_cooldown_until = ready_dt
                candidates.append((pkey, acc))

        if owner_cooldown_until is not None:
            return [], blocked_by_quota, owner_cooldown_until
        return candidates, blocked_by_quota, None

    def _promote_then_tail(qtype: str, oid: int) -> None:
        q = work_queues.setdefault(qtype, [])
        if oid in q:
            q.remove(oid)
        q.append(oid)

    def _build_round_result(
        cand: dict[str, Any],
        chosen_owner: dict[str, Any],
        picked_pairs: list[tuple[str, dict[str, Any]]],
        assign_source: str,
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for pkey, acc in picked_pairs:
            pcfg = SUPPORTED_PLATFORMS[pkey]
            items.append(
                {
                    "row_code": cand["code"],
                    "content_hash": cand["content_hash"],
                    "title": cand["title"],
                    "content": cand["content"],
                    "topics_raw": cand["topics_raw"],
                    "content_category": cand["content_category"],
                    "tags": parse_topics(cand["topics_raw"]),
                    "images": cand["img_urls"],
                    "image_count": len(cand["img_urls"]),
                    "platform": pkey,
                    "platform_name": pcfg["name"],
                    "publish_mode": pcfg["mode"],
                    "account_id": acc["id"],
                    "account_name": acc["name"],
                    "account_file": acc["filePath"],
                    "owner_id": chosen_owner["id"],
                    "owner_name": chosen_owner["name"],
                    "owner_type": chosen_owner.get("owner_type") or "personal",
                    "assign_source": assign_source,
                    "xhs_allowed": cand["xhs_allowed"],
                    "xhs_block_keywords": cand["xhs_matched"],
                    "xhs_bucket": cand["xhs_bucket"],
                }
            )
        bucket_tag = "小红书可发池" if cand["xhs_allowed"] else "禁小红书池"
        return {
            "found": True,
            "reason": "ok",
            "message": f"已领取 {cand['code']}（{bucket_tag}）→ {chosen_owner['name']}（{len(items)} 个平台任务）",
            "row_code": cand["code"],
            "owner_name": chosen_owner["name"],
            "xhs_bucket": cand["xhs_bucket"],
            "items": items,
            "next_queue_ids": work_queues,
            "next_owner_last_bucket": owner_last_bucket,
        }

    # 预处理全部待发内容：统一做小红书外站屏蔽护栏，并拆分为「表格指定」与「2×2 双池」
    designated_cands: list[dict[str, Any]] = []
    pools: dict[str, dict[str, list[dict[str, Any]]]] = {
        "personal": {"ok": [], "blocked": []},
        "enterprise": {"ok": [], "blocked": []},
    }
    category_order: list[str] = []

    for row in rows:
        code = str(row.get("code") or "").strip()
        title = str(row.get("title") or "").strip()
        content = str(row.get("content") or "").strip()
        topics_raw = str(row.get("topics_raw") or "").strip()
        content_category = str(row.get("content_category") or "").strip()
        sales_owner = str(row.get("sales_owner") or "").strip()
        images = row.get("images") or []
        img_urls = [
            (img["url"] if isinstance(img, dict) else str(img))
            for img in images
            if (img.get("url") if isinstance(img, dict) else img)
        ]
        if not content and not img_urls:
            continue

        # 若该行正由其他设备发布中，或已被其他电脑上的归属人认领完成，本机直接跳过
        claim = active_claims.get(code)
        claim_blocked, _ = _is_row_blocked_by_claim(claim, own_owner_names=own_owner_names)
        if claim_blocked:
            continue
        # 若该行已归属本机某位特定归属人（用于补发缺漏平台），自动限定回该归属人避免串人
        if not sales_owner and claim and claim.get("status") == "done" and (claim.get("owner_name") or "").strip():
            sales_owner = claim["owner_name"].strip()

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=xhs_keywords,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"

        sheet_pub = row.get("sheet_published") or {}
        if only_unpublished and _row_has_any_published(code, sheet_pub, published_any_codes):
            continue
        needed_platforms: list[str] = []
        for pkey in valid_platforms:
            if pkey == "xiaohongshu" and not xhs_allowed:
                continue
            pcfg = SUPPORTED_PLATFORMS[pkey]
            if pcfg["mode"] == "image" and not img_urls:
                continue
            if (code, pkey) in done_code_plat or bool((sheet_pub.get(pkey) or {}).get("url")):
                continue
            needed_platforms.append(pkey)
        if not needed_platforms:
            continue

        req_type = _resolve_category_owner_type(content_category)
        cand = {
            "code": code,
            "content_hash": row.get("content_hash") or "",
            "title": title,
            "content": content,
            "topics_raw": topics_raw,
            "content_category": content_category,
            "sales_owner": sales_owner,
            "img_urls": img_urls,
            "needed_platforms": needed_platforms,
            "req_type": req_type,
            "xhs_allowed": xhs_allowed,
            "xhs_matched": xhs_matched,
            "xhs_bucket": xhs_bucket,
        }
        if sales_owner:
            designated_cands.append(cand)
        elif req_type in pools:
            pools[req_type][xhs_bucket].append(cand)
            if req_type not in category_order:
                category_order.append(req_type)

    any_blocked_by_quota = False
    earliest_cooldown_ready: datetime | None = None

    def _record_cooldown(dt: datetime | None) -> None:
        nonlocal earliest_cooldown_ready
        if dt is not None and (earliest_cooldown_ready is None or dt < earliest_cooldown_ready):
            earliest_cooldown_ready = dt

    # 1) 优先处理表格已明确指定「对接销售」的待发内容（强行提队首，完成后移队尾）
    for cand in designated_cands:
        matched = owner_by_name.get(cand["sales_owner"])
        if not matched:
            continue
        if target_owner_id is not None and int(matched["id"]) != int(target_owner_id):
            continue
        matched_type = matched.get("owner_type") or "personal"
        if cand["req_type"] and matched_type != cand["req_type"]:
            continue
        pairs, q_blocked, cd_until = _eligible_accounts(matched["id"], cand["code"], cand["needed_platforms"])
        if q_blocked and not pairs and cd_until is None:
            any_blocked_by_quota = True
        _record_cooldown(cd_until)
        if not pairs:
            continue
        _promote_then_tail(matched_type, matched["id"])
        owner_last_bucket[matched["id"]] = cand["xhs_bucket"]
        return _build_round_result(cand, matched, pairs, "sheet_owner")

    # 2) 未指定销售的待发内容：按 FIFO 人员顺序 + 双内容池（小红书可发 / 禁小红书）均衡取稿
    for req_type in category_order:
        for oid in list(work_queues.get(req_type) or []):
            if target_owner_id is not None and int(oid) != int(target_owner_id):
                continue
            owner_obj = owner_by_id.get(oid)
            if not owner_obj:
                continue
            plat_map = owner_plat_accs.get(oid, {})
            xhs_accs = plat_map.get("xiaohongshu") or []
            has_xhs_cap = ("xiaohongshu" in valid_platforms) and any(
                succ_by_acc.get(a["id"], 0) < _acc_limit(a["id"]) for a in xhs_accs
            )
            xhs_used = max((succ_by_acc.get(a["id"], 0) for a in xhs_accs), default=0)
            other_used = max(
                (
                    succ_by_acc.get(a["id"], 0)
                    for pk, accs in plat_map.items()
                    if pk != "xiaohongshu"
                    for a in accs
                ),
                default=0,
            )
            pref_bucket, alt_bucket = _choose_preferred_xhs_bucket(
                has_xhs_capacity=has_xhs_cap,
                xhs_count=xhs_used,
                other_count=other_used,
                last_bucket=owner_last_bucket.get(oid, ""),
            )

            for bucket in (pref_bucket, alt_bucket):
                for cand in pools[req_type][bucket]:
                    pairs, q_blocked, cd_until = _eligible_accounts(oid, cand["code"], cand["needed_platforms"])
                    if q_blocked and not pairs and cd_until is None:
                        any_blocked_by_quota = True
                    _record_cooldown(cd_until)
                    if pairs:
                        _promote_then_tail(req_type, oid)
                        owner_last_bucket[oid] = cand["xhs_bucket"]
                        return _build_round_result(cand, owner_obj, pairs, f"fifo_{req_type}")

    if earliest_cooldown_ready is not None:
        return {
            "found": False,
            "reason": "account_cooldown",
            "ready_at": earliest_cooldown_ready.isoformat(timespec="seconds"),
            "message": f"当前有配额账号均处于发完后 {same_acc_min} 分钟防连发冷却中，最早解禁时间 {earliest_cooldown_ready.strftime('%H:%M:%S')}",
            "items": [],
        }
    if any_blocked_by_quota:
        return {
            "found": False,
            "reason": "quota_full",
            "message": "所有待发内容对应的可用账号今日均已达上限，等待次日配额刷新",
            "items": [],
        }
    return {
        "found": False,
        "reason": "no_content",
        "message": "腾讯文档中暂无新的可发布图文（或对应分类暂无可用账号），稍后自动巡检",
        "items": [],
    }


def _autopilot_wait_run_finish(run_id: str) -> str:
    """阻塞等待某一轮自动批次执行完毕，返回终态。"""
    while True:
        with _connect() as conn:
            row = conn.execute(
                "SELECT status FROM tencent_batch_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not row or row["status"] not in ("queued", "running"):
                return row["status"] if row else "done"
        time.sleep(3)


def _sample_between_owners_cooldown_sec(cfg: dict[str, Any], rng: random.Random | None = None) -> float:
    base_min = max(1, int(cfg.get("between_owners_interval_min", 5)))
    jitter_min = max(0, int(cfg.get("between_owners_jitter_min", 3)))
    rand = rng or random
    return base_min * 60.0 + (rand.uniform(0.0, jitter_min * 60.0) if jitter_min > 0 else 0.0)


def _autopilot_loop() -> None:
    """连续自动托管主循环：支持多设备 PG17 并行 + 共享表格缓存 + 原子行级认领 + 主/备用时间段随机定时。"""
    while True:
        with _autopilot_lock:
            is_running = bool(_autopilot_state["running"])
            next_at_str = _autopilot_state["next_run_at"]
            between_ready_str = _autopilot_state.get("between_owners_ready_at") or ""
            force_now = bool(_autopilot_state.get("force_next_now"))
            ws_u = (_autopilot_state.get("workspace_user") or "").strip()

        if not is_running:
            _autopilot_wakeup.wait(timeout=30)
            _autopilot_wakeup.clear()
            continue

        # 注入本机工作区上下文，确保在 PG17 多设备模式下只调度本机登录用户对应的归属人与账号
        eff_ws = ws_u or _db.get_saved_workspace_user()
        if eff_ws:
            _db.set_workspace_user(eff_ws)

        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        scope_key = _get_scope_key(eff_ws)
        cur_worker_id = _get_worker_id(eff_ws)

        # 1) 仅检查「本机」是否已有手动/自动批次在运行（不同电脑互不阻塞，真正多机并行）
        with _connect() as conn:
            busy = _find_active_local_run(conn)
            cfg = _load_autopilot_config(conn)

        if busy:
            with _autopilot_lock:
                _autopilot_state["phase"] = "waiting_manual"
                _autopilot_state["message"] = "检测到本机有其他批量任务正在执行，等待其完成后继续..."
            _autopilot_wakeup.wait(timeout=10)
            _autopilot_wakeup.clear()
            continue

        active_slot: dict[str, Any] | None = None
        slot_win_end_dt: datetime | None = None
        if cfg.get("schedule_mode", "time_windows") == "time_windows":
            # 确保本机今日时间槽已生成（按 worker_id 隔离，跨天自动生成新一天计划）
            with _connect() as conn:
                sched = _ensure_today_schedule(conn, cfg, now_dt=now, scope_key=scope_key)
                pending_slots = [s for s in sched["slots"] if s["status"] == "pending"]
                rem_rounds = _compute_owner_remaining_rounds(conn, cfg, today)

            if not pending_slots:
                if not rem_rounds:
                    nxt_dt = _next_window_start_after(
                        now.replace(hour=23, minute=59, second=59, microsecond=0), cfg
                    )
                    nxt_iso = nxt_dt.isoformat(timespec="seconds") if nxt_dt else ""
                    with _autopilot_lock:
                        if _autopilot_state["running"]:
                            _autopilot_state["phase"] = "quota_full"
                            _autopilot_state["next_run_at"] = nxt_iso
                            _autopilot_state["message"] = "本机今日所有账号配额已发完，等待次日首个时间段自动重新规划"
                else:
                    in_win, _ = _is_time_in_allowed_windows(now, cfg)
                    has_more_today = bool(
                        _clip_windows_to_segments(cfg.get("time_windows") or [], today, now)
                        or _clip_windows_to_segments(cfg.get("fallback_windows") or [], today, now)
                    )
                    if in_win or has_more_today:
                        with _connect() as conn:
                            regen = _ensure_today_schedule(conn, cfg, now_dt=now, force_regenerate=True, scope_key=scope_key)
                        if any(s["status"] == "pending" for s in regen["slots"]):
                            continue
                    nxt_dt = _next_window_start_after(now, cfg)
                    nxt_iso = nxt_dt.isoformat(timespec="seconds") if nxt_dt else ""
                    with _autopilot_lock:
                        if _autopilot_state["running"]:
                            _autopilot_state["phase"] = "waiting_tomorrow"
                            _autopilot_state["next_run_at"] = nxt_iso
                            _autopilot_state["message"] = "今日可用时间段已全部安排或结束，等待次日自动生成新计划"
                _autopilot_wakeup.wait(timeout=30)
                _autopilot_wakeup.clear()
                continue

            active_slot = pending_slots[0]
            all_wins = _collect_all_windows(cfg, strict_overlap=False)
            w_idx = int(active_slot.get("window_index") or 0)
            if 0 <= w_idx < len(all_wins):
                slot_win_end_dt = datetime.strptime(today, "%Y-%m-%d") + timedelta(
                    seconds=all_wins[w_idx]["end_sec"]
                )
            slot_dt = datetime.fromisoformat(active_slot["scheduled_at"])
            target_dt = slot_dt
            if between_ready_str:
                try:
                    br_dt = datetime.fromisoformat(between_ready_str)
                    if br_dt > target_dt:
                        target_dt = br_dt
                except ValueError:
                    pass

            if not force_now:
                if slot_win_end_dt is not None and target_dt >= slot_win_end_dt:
                    with _connect() as conn:
                        conn.execute(
                            """
                            UPDATE tencent_autopilot_daily_slots
                            SET status = 'skipped', note = '已超出该发送时间段，跳过本槽'
                            WHERE id = ?
                            """,
                            (active_slot["id"],),
                        )
                        conn.commit()
                    continue

                in_win, _ = _is_time_in_allowed_windows(target_dt, cfg)
                if not in_win and target_dt.strftime("%Y-%m-%d") == today:
                    rem_any = (
                        _clip_windows_to_segments(cfg.get("time_windows") or [], today, target_dt)
                        or _clip_windows_to_segments(cfg.get("fallback_windows") or [], today, target_dt)
                    )
                    if not rem_any:
                        with _connect() as conn:
                            conn.execute(
                                """
                                UPDATE tencent_autopilot_daily_slots
                                SET status = 'skipped', note = '已超出今日主/备用发送时间段，留待次日'
                                WHERE day = ? AND worker_id = ? AND status = 'pending'
                                """,
                                (today, scope_key),
                            )
                            conn.commit()
                        continue

                wait_sec = (target_dt - now).total_seconds()
                if wait_sec > 0.5:
                    win_label = "备用时段" if active_slot["window_type"] == "fallback" else "主时段"
                    slot_owner_part = f" · {active_slot['owner_name']}" if active_slot.get("owner_name") else ""
                    with _autopilot_lock:
                        if _autopilot_state["running"]:
                            _autopilot_state["phase"] = "waiting_slot"
                            _autopilot_state["next_run_at"] = target_dt.isoformat(timespec="seconds")
                            _autopilot_state["message"] = (
                                f"等待下一发送槽（时段{w_idx + 1}/{win_label}{slot_owner_part} · {target_dt.strftime('%H:%M:%S')}），"
                                f"本机今日剩余 {len(pending_slots)} 轮"
                            )
                    _autopilot_wakeup.wait(timeout=min(wait_sec, 15))
                    _autopilot_wakeup.clear()
                    continue
        else:
            if not force_now and next_at_str:
                try:
                    wait_sec = (datetime.fromisoformat(next_at_str) - now).total_seconds()
                except ValueError:
                    wait_sec = 0
                if wait_sec > 0.5:
                    _autopilot_wakeup.wait(timeout=min(wait_sec, 15))
                    _autopilot_wakeup.clear()
                    continue

        with _autopilot_lock:
            _autopilot_state["force_next_now"] = False

        # 2) 读取共享腾讯文档缓存（3 分钟 TTL，过期自动拉新并共享给所有电脑）
        try:
            clean_url, _, _ = normalize_sheet_url(cfg["sheet_url"])
            with _connect() as conn:
                xhs_keywords = _get_xhs_block_keywords(conn)
                parsed = _load_sheet_rows_cached(
                    conn, clean_url, xhs_keywords, force_refresh=False
                )
        except Exception as exc:
            logger.warning("[tencent_batch][autopilot] 拉表异常: %s", exc)
            idle_min = max(1, int(cfg.get("idle_poll_interval_min") or 10))
            retry_dt = datetime.now() + timedelta(minutes=idle_min)
            if active_slot:
                with _connect() as conn:
                    conn.execute(
                        "UPDATE tencent_autopilot_daily_slots SET scheduled_at = ?, note = ? WHERE id = ?",
                        (retry_dt.isoformat(timespec="seconds"), f"拉表异常推迟重试: {exc}", active_slot["id"]),
                    )
                    conn.commit()
            with _autopilot_lock:
                if _autopilot_state["running"]:
                    _autopilot_state["phase"] = "error"
                    _autopilot_state["next_run_at"] = retry_dt.isoformat(timespec="seconds")
                    _autopilot_state["message"] = f"拉表异常：{exc}（{idle_min} 分钟后自动重试）"
            _autopilot_wakeup.wait(timeout=15)
            _autopilot_wakeup.clear()
            continue

        # 3) 在 PG17 事务级分布锁保护下：原子选稿 + 抢占 row_claim + 创建本机单轮批次（毫秒级完成立刻释放锁）
        run_id = str(uuid.uuid4())
        now_dt_pick = datetime.now()
        now_iso = now_dt_pick.isoformat()
        dry_run = bool(cfg.get("dry_run", False))
        auto_wb = bool(cfg.get("auto_writeback", True))
        same_owner_sec = max(0, int(cfg.get("same_owner_interval_min", 1)) * 60)
        same_owner_jitter_sec = max(0, int(cfg.get("same_owner_jitter_min", 1)) * 60)
        picked: dict[str, Any] = {"found": False, "reason": "no_content", "items": []}
        created_run = False

        try:
            with _state_lock:
                with _connect() as conn:
                    _db.advisory_xact_lock(conn, f"tencent_claim:{clean_url}")
                    if _find_active_local_run(conn):
                        continue
                    picked = _pick_next_autopilot_round(
                        conn=conn,
                        sheet_url=clean_url,
                        rows=parsed["rows"],
                        cfg=cfg,
                        today_str=today,
                        now_dt=now_dt_pick,
                        target_owner_id=active_slot.get("owner_id") if active_slot else None,
                    )
                    if picked.get("found"):
                        claim_ok = True
                        if not dry_run:
                            claim_ok = _claim_row_atomic(
                                conn=conn,
                                sheet_url=clean_url,
                                row_code=picked["row_code"],
                                owner_id=picked["items"][0].get("owner_id") if picked["items"] else None,
                                owner_name=picked["owner_name"],
                                worker_id=cur_worker_id,
                                workspace_user=eff_ws,
                                run_id=run_id,
                                now_dt=now_dt_pick,
                            )
                        if claim_ok:
                            conn.execute(
                                """
                                INSERT INTO tencent_batch_runs
                                    (id, sheet_url, sheet_title, dispatch_mode, strategy, html_layout, dry_run,
                                     auto_writeback, interval_seconds, interval_jitter_seconds, status, total_tasks,
                                     skipped_count, message, created_at, worker_id, workspace_user)
                                VALUES (?, ?, ?, 'auto_fifo', 'autopilot', ?, ?, ?, ?, ?, 'queued', ?, 0, ?, ?, ?, ?)
                                """,
                                (
                                    run_id,
                                    clean_url,
                                    parsed["sheet"].get("title") or "",
                                    cfg.get("html_layout") or "interleave",
                                    1 if dry_run else 0,
                                    1 if auto_wb else 0,
                                    same_owner_sec,
                                    same_owner_jitter_sec,
                                    len(picked["items"]),
                                    f"自动托管：{picked['row_code']} → {picked['owner_name']}",
                                    now_iso,
                                    cur_worker_id,
                                    eff_ws,
                                ),
                            )
                            for item in picked["items"]:
                                conn.execute(
                                    """
                                    INSERT INTO tencent_batch_tasks
                                        (id, run_id, sheet_url, row_code, content_hash, title, content,
                                         topics_raw, images_json, platform, account_id, account_name,
                                         account_file, owner_id, owner_name, owner_type,
                                         content_category, assign_source, status, writeback_status, created_at)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'none', ?)
                                    """,
                                    (
                                        str(uuid.uuid4()),
                                        run_id,
                                        clean_url,
                                        item["row_code"],
                                        item["content_hash"],
                                        item["title"],
                                        item["content"],
                                        item["topics_raw"],
                                        json.dumps(item["images"], ensure_ascii=False),
                                        item["platform"],
                                        item["account_id"],
                                        item["account_name"],
                                        item["account_file"],
                                        item.get("owner_id"),
                                        item.get("owner_name") or "",
                                        item.get("owner_type") or "",
                                        item.get("content_category") or "",
                                        item.get("assign_source") or "",
                                        now_iso,
                                    ),
                                )
                            if active_slot:
                                conn.execute(
                                    """
                                    UPDATE tencent_autopilot_daily_slots
                                    SET status = 'running', run_id = ?, row_code = ?, owner_name = ?, executed_at = ?, note = ''
                                    WHERE id = ?
                                    """,
                                    (run_id, picked["row_code"], picked["owner_name"], now_iso, active_slot["id"]),
                                )
                            if not dry_run and picked.get("next_queue_ids"):
                                _save_fifo_queues(conn, picked["next_queue_ids"])
                            if not dry_run and picked.get("next_owner_last_bucket"):
                                _save_owner_last_xhs_bucket(conn, picked["next_owner_last_bucket"])
                            _save_sheet_url(conn, clean_url)
                            conn.commit()
                            created_run = True
        except Exception as exc:
            logger.warning("[tencent_batch][autopilot] 领稿入队异常: %s", exc)
            idle_min = max(1, int(cfg.get("idle_poll_interval_min") or 10))
            retry_dt = datetime.now() + timedelta(minutes=idle_min)
            with _autopilot_lock:
                if _autopilot_state["running"]:
                    _autopilot_state["phase"] = "error"
                    _autopilot_state["next_run_at"] = retry_dt.isoformat(timespec="seconds")
                    _autopilot_state["message"] = f"领稿异常：{exc}（{idle_min} 分钟后自动重试）"
            _autopilot_wakeup.wait(timeout=15)
            _autopilot_wakeup.clear()
            continue

        if not created_run:
            if picked.get("found"):
                # 极少数并发抢占失败，立即进入下一次循环重新挑选下一篇
                time.sleep(0.3)
                continue
            reason = picked.get("reason") or "no_content"
            if reason == "account_cooldown" and picked.get("ready_at"):
                ready_iso = picked["ready_at"]
                if active_slot:
                    try:
                        ready_dt_obj = datetime.fromisoformat(ready_iso)
                    except ValueError:
                        ready_dt_obj = None
                    with _connect() as conn:
                        if slot_win_end_dt is not None and ready_dt_obj is not None and ready_dt_obj >= slot_win_end_dt:
                            conn.execute(
                                "UPDATE tencent_autopilot_daily_slots SET status = 'skipped', note = ? WHERE id = ?",
                                ("同账号冷却超出当前发送时间段，跳过本槽", active_slot["id"]),
                            )
                        else:
                            conn.execute(
                                "UPDATE tencent_autopilot_daily_slots SET scheduled_at = ?, note = ? WHERE id = ?",
                                (ready_iso, picked.get("message", "同账号 60 分钟冷却顺延"), active_slot["id"]),
                            )
                        conn.commit()
                with _autopilot_lock:
                    if _autopilot_state["running"]:
                        _autopilot_state["phase"] = "account_cooldown"
                        _autopilot_state["next_run_at"] = ready_iso
                        _autopilot_state["message"] = picked.get("message") or "同账号冷却中"
                _autopilot_wakeup.wait(timeout=15)
                _autopilot_wakeup.clear()
                continue

            if reason == "quota_full":
                if active_slot and active_slot.get("owner_id") is not None:
                    with _connect() as conn:
                        conn.execute(
                            "UPDATE tencent_autopilot_daily_slots SET status = 'skipped', note = '该人员今日配额已发完' WHERE day = ? AND worker_id = ? AND owner_id = ? AND status = 'pending'",
                            (today, scope_key, active_slot["owner_id"]),
                        )
                        conn.commit()
                    continue
                if active_slot:
                    with _connect() as conn:
                        conn.execute(
                            "UPDATE tencent_autopilot_daily_slots SET status = 'skipped', note = '本机今日配额已全部发完' WHERE day = ? AND worker_id = ? AND status = 'pending'",
                            (today, scope_key),
                        )
                        conn.commit()
                nxt_dt = _next_window_start_after(
                    now.replace(hour=23, minute=59, second=59, microsecond=0), cfg
                )
                with _autopilot_lock:
                    if _autopilot_state["running"]:
                        _autopilot_state["phase"] = "quota_full"
                        _autopilot_state["next_run_at"] = nxt_dt.isoformat(timespec="seconds") if nxt_dt else ""
                        _autopilot_state["message"] = picked.get("message") or "今日配额已满"
                _autopilot_wakeup.wait(timeout=30)
                _autopilot_wakeup.clear()
                continue

            idle_min = max(1, int(cfg.get("idle_poll_interval_min") or 10))
            next_dt = datetime.now() + timedelta(minutes=idle_min)
            if active_slot:
                with _connect() as conn:
                    if slot_win_end_dt is not None and next_dt >= slot_win_end_dt:
                        conn.execute(
                            "UPDATE tencent_autopilot_daily_slots SET status = 'skipped', note = ? WHERE id = ?",
                            ("当前时间段内该人员暂无可发图文，跳过本槽", active_slot["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE tencent_autopilot_daily_slots SET scheduled_at = ?, note = ? WHERE id = ?",
                            (next_dt.isoformat(timespec="seconds"), "暂无可发新稿，稍后自动巡检", active_slot["id"]),
                        )
                    conn.commit()
            with _autopilot_lock:
                if _autopilot_state["running"]:
                    _autopilot_state["phase"] = reason
                    _autopilot_state["next_run_at"] = next_dt.isoformat(timespec="seconds")
                    _autopilot_state["message"] = picked.get("message") or "暂无待发任务"
            _autopilot_wakeup.wait(timeout=15)
            _autopilot_wakeup.clear()
            continue

        with _autopilot_lock:
            _autopilot_state["phase"] = "running_round"
            _autopilot_state["last_run_id"] = run_id
            _autopilot_state["last_row_code"] = picked["row_code"]
            _autopilot_state["last_owner_name"] = picked["owner_name"]
            _autopilot_state["next_run_at"] = ""
            jitter_txt = f"+0~{cfg['same_owner_jitter_min']}分浮动" if cfg.get("same_owner_jitter_min") else ""
            _autopilot_state["message"] = (
                f"正在自动发布 {picked['row_code']}（{picked['owner_name']}，"
                f"{len(picked['items'])} 个平台，平台间隔 {cfg['same_owner_interval_min']}分{jitter_txt}）"
            )

        _enqueue_run(run_id)
        run_final_status = _autopilot_wait_run_finish(run_id)

        if active_slot:
            with _connect() as conn:
                conn.execute(
                    "UPDATE tencent_autopilot_daily_slots SET status = ?, note = ? WHERE id = ?",
                    (
                        "done" if run_final_status == "done" else "skipped",
                        "" if run_final_status == "done" else f"批次状态: {run_final_status}",
                        active_slot["id"],
                    ),
                )
                conn.commit()

        # 4) 本轮执行完毕 -> 计算不同人员之间冷却（默认 5 分钟 + 0~3 分钟随机浮动）
        cooldown_sec = _sample_between_owners_cooldown_sec(cfg)
        finished_dt = datetime.now()
        finished_iso = finished_dt.isoformat(timespec="seconds")
        ready_dt = finished_dt + timedelta(seconds=cooldown_sec)
        ready_iso = ready_dt.isoformat(timespec="seconds")
        with _autopilot_lock:
            _autopilot_state["last_finished_at"] = finished_iso
            _autopilot_state["between_owners_ready_at"] = ready_iso
            if _autopilot_state["running"]:
                _autopilot_state["phase"] = "cooling"
                _autopilot_state["next_run_at"] = ready_iso
                _autopilot_state["message"] = (
                    f"已完成 {picked['row_code']}（{picked['owner_name']}），"
                    f"不同人冷却约 {round(cooldown_sec / 60, 1)} 分钟后等待下一槽"
                )


def _ensure_autopilot_thread() -> None:
    global _autopilot_thread_started
    if _autopilot_thread_started:
        return
    with _autopilot_lock:
        if not _autopilot_thread_started:
            threading.Thread(
                target=_autopilot_loop, daemon=True, name="tencent-autopilot"
            ).start()
            _autopilot_thread_started = True


def _run_batch_worker(run_id: str, cancel_event: threading.Event) -> None:
    """在全局 publish_executor 单工作线程里串行执行整批任务。"""
    logger.info("[tencent_batch] 开始执行批次 run_id=%s", run_id)
    with _connect() as conn:
        run_row = conn.execute(
            "SELECT * FROM tencent_batch_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if not run_row:
            return
        run_cfg = dict(run_row)
        conn.execute(
            "UPDATE tencent_batch_runs SET status = 'running', message = '执行中' WHERE id = ?",
            (run_id,),
        )
        order_col = "seq" if getattr(conn, "is_postgres", False) else "rowid"
        tasks = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM tencent_batch_tasks WHERE run_id = ? AND status = 'pending' ORDER BY {order_col} ASC",
                (run_id,),
            ).fetchall()
        ]
        conn.commit()

    dry_run = bool(run_cfg["dry_run"])
    html_layout = run_cfg["html_layout"] or "interleave"
    interval_sec = max(0, int(run_cfg.get("interval_seconds") or 0))
    jitter_sec = max(0, int(run_cfg.get("interval_jitter_seconds") or 0))
    auto_writeback = bool(run_cfg.get("auto_writeback", 1))
    run_ws_user = (run_cfg.get("workspace_user") or "").strip()
    run_worker_id = (run_cfg.get("worker_id") or "").strip()

    for idx, task in enumerate(tasks):
        if cancel_event.is_set():
            with _connect() as conn:
                conn.execute(
                    """
                    UPDATE tencent_batch_tasks
                    SET status = 'cancelled', error_message = '用户取消', finished_at = ?
                    WHERE run_id = ? AND status = 'pending'
                    """,
                    (datetime.now().isoformat(), run_id),
                )
                _refresh_run_counters(conn, run_id)
                _finalize_run_claims(conn, run_id, dry_run)
                conn.execute(
                    "UPDATE tencent_batch_runs SET status = 'cancelled', message = '已取消', finished_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), run_id),
                )
                _sync_autopilot_slot_for_run(conn, run_id, "skipped", "批次状态: cancelled")
                conn.commit()
            return

        start_ts = datetime.now().isoformat()
        with _connect() as conn:
            conn.execute(
                "UPDATE tencent_batch_tasks SET status = 'running', started_at = ?, error_message = '' WHERE id = ?",
                (start_ts, task["id"]),
            )
            conn.commit()

        task_payload = dict(task)
        if run_ws_user:
            task_payload["_run_workspace_user"] = run_ws_user
        if run_worker_id:
            task_payload["_run_worker_id"] = run_worker_id
        ok, err_msg, batch_id, detail_id = _execute_single_task(
            task=task_payload,
            dry_run=dry_run,
            html_layout=html_layout,
        )

        end_ts = datetime.now().isoformat()
        wb_status = ("pending_account" if (ok and not dry_run) else "none")
        with _connect() as conn:
            conn.execute(
                """
                UPDATE tencent_batch_tasks
                SET status = ?, error_message = ?, batch_id = ?, detail_id = ?,
                    writeback_status = ?, finished_at = ?
                WHERE id = ?
                """,
                (
                    "success" if ok else "failed",
                    err_msg,
                    batch_id,
                    detail_id,
                    wb_status,
                    end_ts,
                    task["id"],
                ),
            )
            _refresh_run_counters(conn, run_id)
            conn.commit()

        if idx < len(tasks) - 1 and (interval_sec > 0 or jitter_sec > 0):
            sleep_sec = float(interval_sec) + (random.uniform(0.0, float(jitter_sec)) if jitter_sec > 0 else 0.0)
            if sleep_sec > 0:
                cancel_event.wait(timeout=sleep_sec)

    # 批次收尾：先落盘行认领终态；如本机是回写主节点且非演练模式，尝试把已成功的发布账号写回腾讯文档
    with _connect() as conn:
        _finalize_run_claims(conn, run_id, dry_run)
        is_wb_master, _, wb_master_id = _is_this_node_writeback_master(conn, ws_user=run_ws_user or None)
        conn.commit()

    final_msg = "批次执行完成"
    if auto_writeback and not dry_run:
        if is_wb_master:
            try:
                with _db.advisory_lock("tencent_writeback") as acquired:
                    if acquired:
                        wb_res = _perform_writeback(run_cfg["sheet_url"], run_id=run_id)
                        final_msg = f"批次执行完成；{wb_res.get('message', '')}"
                    else:
                        final_msg = "批次执行完成（回写通道正忙，将由后台巡检自动补写）"
            except Exception as exc:
                logger.warning("[tencent_batch] 批次结束自动回写未完成（可稍后手动重试）: %s", exc)
                final_msg = f"批次执行完成（回写待处理：{exc}）"
        else:
            master_tip = f"主节点 {wb_master_id}" if wb_master_id else "指定的回写主节点"
            final_msg = f"批次执行完成（已入库，等待{master_tip}统一自动回写）"

    with _connect() as conn:
        counts = _refresh_run_counters(conn, run_id)
        final_status = "done" if counts["failed"] < counts["total"] or counts["total"] == 0 else "failed"
        conn.execute(
            "UPDATE tencent_batch_runs SET status = ?, message = ?, finished_at = ? WHERE id = ?",
            (final_status, final_msg, datetime.now().isoformat(), run_id),
        )
        _sync_autopilot_slot_for_run(
            conn,
            run_id,
            "done" if final_status == "done" else "skipped",
            "" if final_status == "done" else f"批次状态: {final_status}",
        )
        conn.commit()
    logger.info("[tencent_batch] 批次结束 run_id=%s status=%s", run_id, final_status)


def _enqueue_run(run_id: str) -> None:
    cancel = threading.Event()
    with _state_lock:
        _cancel_events[run_id] = cancel

    def job(_task_id: str):
        try:
            _run_batch_worker(run_id, cancel)
        finally:
            with _state_lock:
                _cancel_events.pop(run_id, None)

    publish_executor.submit(job)


def _row_has_any_published(
    row_code: str,
    sheet_pub: dict[str, Any] | None,
    published_any_codes: set[str],
) -> bool:
    """判断该行是否已在任意平台发布过（全部已发或部分已发均返回 True）。"""
    if row_code in published_any_codes:
        return True
    if isinstance(sheet_pub, dict):
        for info in sheet_pub.values():
            if isinstance(info, dict) and str(info.get("url") or "").strip():
                return True
    return False


def _build_auto_fifo_plan(
    conn: sqlite3.Connection,
    sheet_url: str,
    rows: list[dict[str, Any]],
    valid_platforms: list[str],
    all_accounts_by_plat: dict[str, list[dict[str, Any]]],
    skip_published: bool = True,
    max_rows: int = 0,
    allowed_owner_ids: list[int] | None = None,
    only_unpublished_rows: bool = False,
    excluded_account_ids: list[int] | set[int] | None = None,
) -> dict[str, Any]:
    """按表格规则 + 双 FIFO 队列生成发布计划：

    - 软广 → 仅分配给「个人(personal)」人员 FIFO 队列
    - 硬广 → 仅分配给「企业(enterprise)」人员 FIFO 队列
    - 表格已填「对接销售」→ 按姓名匹配系统人员（校验软广/硬广匹配），
      将其从队列强行提到队首执行，完成后移到队尾
    - 表格未填「对接销售」→ 从对应类型队列队首依次轮流取出首个在待发平台有有效账号的人员，
      完成后移到队尾
    - 支持只补发未发布平台（跳过腾讯文档已有链接或本地已正式成功的平台）
    """
    owners, _ = _list_owners_summary(conn, all_accounts_by_plat)
    owner_by_id: dict[int, dict[str, Any]] = {o["id"]: o for o in owners}
    owner_by_name: dict[str, dict[str, Any]] = {o["name"].strip(): o for o in owners if o.get("name")}
    explicit_excluded = (
        set(_normalize_account_id_list(excluded_account_ids))
        if excluded_account_ids is not None
        else None
    )

    # 按 owner_id -> platform -> [valid & non-excluded accounts] 建索引
    owner_plat_accs: dict[int, dict[str, list[dict[str, Any]]]] = {}
    owner_plat_excluded: set[tuple[int, str]] = set()
    for pkey in valid_platforms:
        for acc in all_accounts_by_plat.get(pkey, []):
            oid = acc.get("owner_id")
            if oid is None or not acc.get("valid"):
                continue
            is_excl = (
                int(acc["id"]) in explicit_excluded
                if explicit_excluded is not None
                else bool(acc.get("excluded"))
            )
            if is_excl:
                owner_plat_excluded.add((int(oid), pkey))
                continue
            owner_plat_accs.setdefault(int(oid), {}).setdefault(pkey, []).append(acc)

    initial_queues = _load_fifo_queues(conn, owners)
    work_queues: dict[str, list[int]] = {
        "personal": list(initial_queues["personal"]),
        "enterprise": list(initial_queues["enterprise"]),
    }
    allowed_set = {int(x) for x in allowed_owner_ids} if allowed_owner_ids else None
    xhs_keywords = _get_xhs_block_keywords(conn)
    owner_last_bucket = _load_owner_last_xhs_bucket(conn)
    owner_bucket_counts: dict[int, dict[str, int]] = {}

    # 全网正式发布已成功或进行中的记录（排除 dry_run=1 演练记录）
    done_code_plat: set[tuple[str, str]] = set()
    published_any_codes: set[str] = set()
    if skip_published or only_unpublished_rows:
        for r in conn.execute(
            """
            SELECT t.row_code, t.platform
            FROM tencent_batch_tasks t
            JOIN tencent_batch_runs r ON r.id = t.run_id
            WHERE t.sheet_url = ?
              AND t.status IN ('pending', 'running', 'success')
              AND r.dry_run = 0
            """,
            (sheet_url,),
        ).fetchall():
            done_code_plat.add((r["row_code"], r["platform"]))
            published_any_codes.add(r["row_code"])

    active_claims = _load_active_row_claims(conn, sheet_url)
    own_owner_names = set(owner_by_name.keys())

    target_rows = list(rows)
    if max_rows and max_rows > 0:
        target_rows = target_rows[: int(max_rows)]

    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    xhs_pool_summary: dict[str, int] = {
        "total_ok": 0,
        "total_blocked": 0,
        "personal_ok": 0,
        "personal_blocked": 0,
        "enterprise_ok": 0,
        "enterprise_blocked": 0,
    }

    def _promote_then_move_to_tail(qtype: str, oid: int) -> None:
        q = work_queues.setdefault(qtype, [])
        if oid in q:
            q.remove(oid)
        # 语义：先提到队首执行，执行完成后移动到队尾 -> 最终落位于队尾
        q.append(oid)

    today_succ_by_acc, _ = _get_today_account_usage(conn)
    planned_count_by_acc: dict[int, int] = {}

    def _emit_row_tasks(
        cand: dict[str, Any],
        chosen_owner: dict[str, Any],
        assign_source: str,
    ) -> None:
        plat_map = owner_plat_accs.get(chosen_owner["id"], {})
        for pkey in cand["needed_platforms"]:
            pcfg = SUPPORTED_PLATFORMS[pkey]
            accs = plat_map.get(pkey) or []
            if not accs:
                reason = (
                    f"「{chosen_owner['name']}」的{pcfg['name']}账号已设为跳过"
                    if (chosen_owner["id"], pkey) in owner_plat_excluded
                    else f"「{chosen_owner['name']}」暂无可用的{pcfg['name']}有效账号"
                )
                skipped.append(
                    {
                        "row_code": cand["code"],
                        "platform": pkey,
                        "reason": reason,
                    }
                )
                continue
            fixed_lim = pcfg.get("fixed_daily_limit")
            for acc in accs:
                aid = int(acc["id"])
                if fixed_lim is not None:
                    used_total = today_succ_by_acc.get(aid, 0) + planned_count_by_acc.get(aid, 0)
                    if used_total >= int(fixed_lim):
                        skipped.append(
                            {
                                "row_code": cand["code"],
                                "platform": pkey,
                                "account_name": acc["name"],
                                "reason": f"{pcfg['name']}每个账号每天最多发送 {int(fixed_lim)} 条，今日已达上限",
                            }
                        )
                        continue
                    planned_count_by_acc[aid] = planned_count_by_acc.get(aid, 0) + 1
                items.append(
                    {
                        "row_code": cand["code"],
                        "content_hash": cand["content_hash"],
                        "title": cand["title"],
                        "content": cand["content"],
                        "topics_raw": cand["topics_raw"],
                        "content_category": cand["content_category"],
                        "tags": parse_topics(cand["topics_raw"]),
                        "images": cand["img_urls"],
                        "image_count": len(cand["img_urls"]),
                        "platform": pkey,
                        "platform_name": pcfg["name"],
                        "publish_mode": pcfg["mode"],
                        "account_id": acc["id"],
                        "account_name": acc["name"],
                        "account_file": acc["filePath"],
                        "owner_id": chosen_owner["id"],
                        "owner_name": chosen_owner["name"],
                        "owner_type": chosen_owner.get("owner_type") or "personal",
                        "assign_source": assign_source,
                        "xhs_allowed": cand["xhs_allowed"],
                        "xhs_block_keywords": cand["xhs_matched"],
                        "xhs_bucket": cand["xhs_bucket"],
                    }
                )

    def _record_owner_bucket(oid: int, bucket: str) -> None:
        cnt = owner_bucket_counts.setdefault(oid, {"ok": 0, "blocked": 0})
        cnt[bucket] = cnt.get(bucket, 0) + 1
        owner_last_bucket[oid] = bucket

    # 阶段 1：预处理各行（执行小红书外站屏蔽词硬护栏、筛选待发平台、拆入双池）
    designated_cands: list[dict[str, Any]] = []
    pools: dict[str, dict[str, list[dict[str, Any]]]] = {
        "personal": {"ok": [], "blocked": []},
        "enterprise": {"ok": [], "blocked": []},
    }
    dispatch_slots: list[str] = []

    for row in target_rows:
        code = str(row.get("code") or "").strip()
        title = str(row.get("title") or "").strip()
        content = str(row.get("content") or "").strip()
        topics_raw = str(row.get("topics_raw") or "").strip()
        content_category = str(row.get("content_category") or "").strip()
        sales_owner = str(row.get("sales_owner") or "").strip()
        images = row.get("images") or []
        img_urls = [
            (img["url"] if isinstance(img, dict) else str(img))
            for img in images
            if (img.get("url") if isinstance(img, dict) else img)
        ]

        if not content and not img_urls:
            skipped.append({"row_code": code, "reason": "文案和配图均为空"})
            continue

        claim = active_claims.get(code)
        claim_blocked, claim_reason = _is_row_blocked_by_claim(claim, own_owner_names=own_owner_names)
        if claim_blocked:
            skipped.append({"row_code": code, "reason": claim_reason})
            continue
        if not sales_owner and claim and claim.get("status") == "done" and (claim.get("owner_name") or "").strip():
            sales_owner = claim["owner_name"].strip()

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=xhs_keywords,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"
        sheet_pub = row.get("sheet_published") or {}

        if only_unpublished_rows and _row_has_any_published(code, sheet_pub, published_any_codes):
            skipped.append(
                {
                    "row_code": code,
                    "reason": "已开启「仅发布完全未发布行」，该行已有发布记录，跳过",
                }
            )
            continue

        # 过滤出本行真正需要补发的平台（含小红书外站屏蔽护栏 + 只补未发布平台）
        needed_platforms: list[str] = []
        for pkey in valid_platforms:
            pcfg = SUPPORTED_PLATFORMS[pkey]
            if pkey == "xiaohongshu" and not xhs_allowed:
                skipped.append(
                    {
                        "row_code": code,
                        "platform": pkey,
                        "reason": _format_xhs_block_reason(xhs_matched),
                    }
                )
                continue
            if pcfg["mode"] == "image" and not img_urls:
                skipped.append(
                    {"row_code": code, "platform": pkey, "reason": f"{pcfg['name']} 图集发布缺少配图"}
                )
                continue
            if skip_published and (
                (code, pkey) in done_code_plat
                or bool((sheet_pub.get(pkey) or {}).get("url"))
            ):
                skipped.append(
                    {"row_code": code, "platform": pkey, "reason": f"{pcfg['name']} 已发布，仅补未发布平台"}
                )
                continue
            needed_platforms.append(pkey)

        if not needed_platforms:
            # 全部选中平台均已发布、被小红书屏蔽且无其他平台、或无图可发 -> 不推进 FIFO 队列
            continue

        req_type = _resolve_category_owner_type(content_category)
        cand = {
            "code": code,
            "content_hash": row.get("content_hash") or "",
            "title": title,
            "content": content,
            "topics_raw": topics_raw,
            "content_category": content_category,
            "sales_owner": sales_owner,
            "img_urls": img_urls,
            "needed_platforms": needed_platforms,
            "req_type": req_type,
            "xhs_allowed": xhs_allowed,
            "xhs_matched": xhs_matched,
            "xhs_bucket": xhs_bucket,
        }

        if sales_owner:
            designated_cands.append(cand)
        else:
            if not req_type:
                skipped.append(
                    {
                        "row_code": code,
                        "reason": f"未填写对接销售，且内容分类「{content_category or '空'}」不是软广或硬广，无法选择人员队列",
                    }
                )
                continue
            pools[req_type][xhs_bucket].append(cand)
            dispatch_slots.append(req_type)
            xhs_pool_summary[f"total_{xhs_bucket}"] += 1
            xhs_pool_summary[f"{req_type}_{xhs_bucket}"] += 1

    # 阶段 2：先处理表格已指定「对接销售」的行（强行提队首执行，完成后移队尾）
    for cand in designated_cands:
        code = cand["code"]
        sales_owner = cand["sales_owner"]
        req_type = cand["req_type"]
        matched = owner_by_name.get(sales_owner)
        if not matched:
            skipped.append(
                {
                    "row_code": code,
                    "reason": f"表格指定的对接销售「{sales_owner}」未在系统中找到，请先在账号管理创建并绑定账号",
                }
            )
            continue
        matched_type = matched.get("owner_type") or "personal"
        if req_type and matched_type != req_type:
            expect_label = "个人" if req_type == "personal" else "企业"
            actual_label = "个人" if matched_type == "personal" else "企业"
            skipped.append(
                {
                    "row_code": code,
                    "reason": f"内容分类为「{cand['content_category']}」（仅限{expect_label}人员），但对接销售「{sales_owner}」为{actual_label}属性，已跳过",
                }
            )
            continue
        plat_map = owner_plat_accs.get(matched["id"], {})
        if not any(plat_map.get(pk) for pk in cand["needed_platforms"]):
            skipped.append(
                {
                    "row_code": code,
                    "reason": f"对接销售「{sales_owner}」在待发平台无已登录有效账号",
                }
            )
            continue
        _promote_then_move_to_tail(matched_type, matched["id"])
        _record_owner_bucket(matched["id"], cand["xhs_bucket"])
        _emit_row_tasks(cand, matched, "sheet_owner")

    # 阶段 3：未填销售的行按「个人/企业 FIFO × 小红书可发/禁小红书双池」均衡轮转分配
    exhausted_types: set[str] = set()
    for req_type in dispatch_slots:
        if req_type in exhausted_types:
            continue
        if not pools[req_type]["ok"] and not pools[req_type]["blocked"]:
            continue

        matched_pair: tuple[dict[str, Any], dict[str, Any]] | None = None
        for oid in list(work_queues.get(req_type) or []):
            if allowed_set is not None and oid not in allowed_set:
                continue
            owner_obj = owner_by_id.get(oid)
            if not owner_obj:
                continue
            plat_map = owner_plat_accs.get(oid, {})
            has_xhs_cap = ("xiaohongshu" in valid_platforms) and bool(plat_map.get("xiaohongshu"))
            cnt = owner_bucket_counts.get(oid) or {"ok": 0, "blocked": 0}
            pref_bucket, alt_bucket = _choose_preferred_xhs_bucket(
                has_xhs_capacity=has_xhs_cap,
                xhs_count=cnt.get("ok", 0),
                other_count=cnt.get("blocked", 0),
                last_bucket=owner_last_bucket.get(oid, ""),
            )
            for bucket in (pref_bucket, alt_bucket):
                bucket_list = pools[req_type][bucket]
                for idx, cand in enumerate(bucket_list):
                    if any(plat_map.get(pk) for pk in cand["needed_platforms"]):
                        picked_cand = bucket_list.pop(idx)
                        matched_pair = (owner_obj, picked_cand)
                        break
                if matched_pair:
                    break
            if matched_pair:
                break

        if not matched_pair:
            exhausted_types.add(req_type)
            type_label = "个人" if req_type == "personal" else "企业"
            cat_label = "软广" if req_type == "personal" else "硬广"
            for bucket in ("ok", "blocked"):
                while pools[req_type][bucket]:
                    rem = pools[req_type][bucket].pop(0)
                    skipped.append(
                        {
                            "row_code": rem["code"],
                            "reason": f"{cat_label}对应的「{type_label}」人员队列在待发平台暂无可用有效账号",
                        }
                    )
            continue

        chosen_owner, picked_cand = matched_pair
        _promote_then_move_to_tail(req_type, chosen_owner["id"])
        _record_owner_bucket(chosen_owner["id"], picked_cand["xhs_bucket"])
        _emit_row_tasks(picked_cand, chosen_owner, f"fifo_{req_type}")

    account_counts: dict[str, int] = {}
    seen_acc_per_plat: dict[str, set[int]] = {}
    for it in items:
        seen_acc_per_plat.setdefault(it["platform"], set()).add(it["account_id"])
    for pkey in valid_platforms:
        account_counts[pkey] = len(seen_acc_per_plat.get(pkey, set()))

    return {
        "dispatch_mode": "auto_fifo",
        "strategy": "auto_fifo",
        "selected_platforms": valid_platforms,
        "account_counts": account_counts,
        "row_count": len(target_rows),
        "task_count": len(items),
        "skipped_count": len(skipped),
        "items": items,
        "skipped": skipped,
        "xhs_pool_summary": xhs_pool_summary,
        "current_queues": _format_queues_view(initial_queues, owner_by_id),
        "next_queues": _format_queues_view(work_queues, owner_by_id),
        "_next_queue_ids": work_queues,
        "_next_owner_last_bucket": owner_last_bucket,
    }


def _build_plan_items(
    conn: sqlite3.Connection,
    sheet_url: str,
    rows: list[dict[str, Any]],
    selected_platforms: list[str],
    selected_account_ids: list[int],
    strategy: str = "broadcast",
    skip_published: bool = False,
    max_rows: int = 0,
    dispatch_mode: str = "manual",
    allowed_owner_ids: list[int] | None = None,
    only_unpublished_rows: bool = False,
    excluded_account_ids: list[int] | set[int] | None = None,
) -> dict[str, Any]:
    """生成待发布任务矩阵：
    - dispatch_mode='auto_fifo': 软广个人队列 / 硬广企业队列 + 指定对接销售提队首后移队尾 + 只补未发布平台
    - dispatch_mode='manual': 手动勾选账号（策略 B 全量广播 / 策略 A 轮询均分）
    """
    valid_platforms = [p for p in selected_platforms if p in SUPPORTED_PLATFORMS]
    if not valid_platforms:
        raise ValueError("请至少选择一个目标平台")

    all_accounts_by_plat = _list_platform_accounts(conn)

    if dispatch_mode == "auto_fifo":
        return _build_auto_fifo_plan(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            valid_platforms=valid_platforms,
            all_accounts_by_plat=all_accounts_by_plat,
            skip_published=skip_published,
            max_rows=max_rows,
            allowed_owner_ids=allowed_owner_ids,
            only_unpublished_rows=only_unpublished_rows,
            excluded_account_ids=excluded_account_ids,
        )

    selected_id_set = {int(aid) for aid in (selected_account_ids or [])}

    platform_accounts: dict[str, list[dict[str, Any]]] = {}
    for pkey in valid_platforms:
        accs = all_accounts_by_plat.get(pkey, [])
        if selected_id_set:
            chosen = [a for a in accs if a["id"] in selected_id_set]
        else:
            # 未显式传账号时，自动选中所选平台下所有未设为跳过的已登录有效账号
            chosen = [a for a in accs if a["valid"] and not a.get("excluded")]
        if chosen:
            platform_accounts[pkey] = chosen

    if not platform_accounts:
        raise ValueError("所选平台没有可用的已登录账号，请先在账号管理中登录")

    # 读取本地已「正式发布」成功/进行中记录用于防重（排除 dry_run=1 演练记录）
    done_pairs: set[tuple[str, str, int]] = set()
    done_code_plat: set[tuple[str, str]] = set()
    published_any_codes: set[str] = set()
    if skip_published or only_unpublished_rows:
        for r in conn.execute(
            """
            SELECT t.row_code, t.platform, t.account_id
            FROM tencent_batch_tasks t
            JOIN tencent_batch_runs r ON r.id = t.run_id
            WHERE t.sheet_url = ?
              AND t.status IN ('pending', 'running', 'success')
              AND r.dry_run = 0
            """,
            (sheet_url,),
        ).fetchall():
            done_pairs.add((r["row_code"], r["platform"], int(r["account_id"])))
            done_code_plat.add((r["row_code"], r["platform"]))
            published_any_codes.add(r["row_code"])

    target_rows = list(rows)
    if max_rows and max_rows > 0:
        target_rows = target_rows[: int(max_rows)]

    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rr_cursor: dict[str, int] = {p: 0 for p in platform_accounts}
    xhs_keywords = _get_xhs_block_keywords(conn)
    active_claims = _load_active_row_claims(conn, sheet_url)
    today_succ_by_acc, _ = _get_today_account_usage(conn)
    planned_count_by_acc: dict[int, int] = {}

    for row in target_rows:
        code = str(row.get("code") or "").strip()
        title = str(row.get("title") or "").strip()
        content = str(row.get("content") or "").strip()
        topics_raw = str(row.get("topics_raw") or "").strip()
        content_category = str(row.get("content_category") or "").strip()
        images = row.get("images") or []
        img_urls = [
            (img["url"] if isinstance(img, dict) else str(img))
            for img in images
            if (img.get("url") if isinstance(img, dict) else img)
        ]

        if not content and not img_urls:
            skipped.append({"row_code": code, "reason": "文案和配图均为空"})
            continue

        claim = active_claims.get(code)
        if claim and claim.get("status") == "claimed":
            holder = claim.get("worker_id") or claim.get("owner_name") or "其他设备"
            skipped.append({"row_code": code, "reason": f"正由 {holder} 发布中"})
            continue

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=xhs_keywords,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"
        sheet_pub = row.get("sheet_published") or {}

        if only_unpublished_rows and _row_has_any_published(code, sheet_pub, published_any_codes):
            skipped.append(
                {
                    "row_code": code,
                    "reason": "已开启「仅发布完全未发布行」，该行已有发布记录，跳过",
                }
            )
            continue

        for pkey, accs in platform_accounts.items():
            pcfg = SUPPORTED_PLATFORMS[pkey]
            if pkey == "xiaohongshu" and not xhs_allowed:
                skipped.append(
                    {
                        "row_code": code,
                        "platform": pkey,
                        "reason": _format_xhs_block_reason(xhs_matched),
                    }
                )
                continue
            if pcfg["mode"] == "image" and not img_urls:
                skipped.append(
                    {"row_code": code, "platform": pkey, "reason": f"{pcfg['name']} 图集发布缺少配图"}
                )
                continue

            if strategy == "round_robin":
                # 策略 A：同平台只分给 1 个账号（轮询均分）
                if skip_published and (
                    (code, pkey) in done_code_plat
                    or bool((sheet_pub.get(pkey) or {}).get("url"))
                ):
                    skipped.append(
                        {"row_code": code, "platform": pkey, "reason": "该平台已发布，自动跳过"}
                    )
                    continue
                acc = accs[rr_cursor[pkey] % len(accs)]
                rr_cursor[pkey] += 1
                chosen_accs = [acc]
            else:
                # 策略 B（默认）：全量广播给该平台选中的所有账号
                chosen_accs = accs

            fixed_lim = pcfg.get("fixed_daily_limit")
            for acc in chosen_accs:
                if skip_published and (
                    (code, pkey, acc["id"]) in done_pairs
                    or bool((sheet_pub.get(pkey) or {}).get("url"))
                ):
                    skipped.append(
                        {
                            "row_code": code,
                            "platform": pkey,
                            "account_name": acc["name"],
                            "reason": "该平台/账号已发布过此条内容",
                        }
                    )
                    continue
                aid = int(acc["id"])
                if fixed_lim is not None:
                    used_total = today_succ_by_acc.get(aid, 0) + planned_count_by_acc.get(aid, 0)
                    if used_total >= int(fixed_lim):
                        skipped.append(
                            {
                                "row_code": code,
                                "platform": pkey,
                                "account_name": acc["name"],
                                "reason": f"{pcfg['name']}每个账号每天最多发送 {int(fixed_lim)} 条，今日已达上限",
                            }
                        )
                        continue
                    planned_count_by_acc[aid] = planned_count_by_acc.get(aid, 0) + 1
                items.append(
                    {
                        "row_code": code,
                        "content_hash": row.get("content_hash") or "",
                        "title": title,
                        "content": content,
                        "topics_raw": topics_raw,
                        "content_category": content_category,
                        "tags": parse_topics(topics_raw),
                        "images": img_urls,
                        "image_count": len(img_urls),
                        "platform": pkey,
                        "platform_name": pcfg["name"],
                        "publish_mode": pcfg["mode"],
                        "account_id": acc["id"],
                        "account_name": acc["name"],
                        "account_file": acc["filePath"],
                        "owner_id": acc.get("owner_id"),
                        "owner_name": acc.get("owner_name") or "",
                        "owner_type": acc.get("owner_type") or "",
                        "assign_source": "manual",
                        "xhs_allowed": xhs_allowed,
                        "xhs_block_keywords": xhs_matched,
                        "xhs_bucket": xhs_bucket,
                    }
                )

    return {
        "dispatch_mode": "manual",
        "strategy": strategy,
        "selected_platforms": list(platform_accounts.keys()),
        "account_counts": {k: len(v) for k, v in platform_accounts.items()},
        "row_count": len(target_rows),
        "task_count": len(items),
        "skipped_count": len(skipped),
        "items": items,
        "skipped": skipped,
    }


# ---------------------------------------------------------------------------
# HTTP 路由
# ---------------------------------------------------------------------------

@tencent_batch_bp.get("/config")
def get_config():
    with _connect() as conn:
        sheet_url = _get_saved_sheet_url(conn)
        accounts_by_platform = _list_platform_accounts(conn)
        owners, unbound_count = _list_owners_summary(conn, accounts_by_platform)
        owner_by_id = {o["id"]: o for o in owners}
        fifo_queues = _format_queues_view(_load_fifo_queues(conn, owners), owner_by_id)
        xhs_block_keywords = _get_xhs_block_keywords(conn)
        excluded_account_ids = sorted(_get_excluded_account_ids(conn))
        active = _find_active_local_run(conn)
        is_wb_master, cur_wid, wb_master = _is_this_node_writeback_master(conn)
    return _ok(
        {
            "sheet_url": sheet_url,
            "platforms": list(SUPPORTED_PLATFORMS.values()),
            "accounts_by_platform": accounts_by_platform,
            "owners": owners,
            "unbound_count": unbound_count,
            "fifo_queues": fifo_queues,
            "xhs_block_keywords": xhs_block_keywords,
            "default_xhs_block_keywords": list(DEFAULT_XHS_BLOCK_KEYWORDS),
            "excluded_account_ids": excluded_account_ids,
            "node_info": {
                "db_mode": _db.get_db_mode(),
                "node_id": _db.get_node_id(),
                "workspace_user": _get_scope_key(),
                "worker_id": cur_wid,
                "is_writeback_master": is_wb_master,
                "writeback_master_node": wb_master,
            },
            "auto_writeback_daemon": {
                "enabled": is_wb_master,
                "is_writeback_master": is_wb_master,
                "writeback_master_node": wb_master,
                "interval_seconds": _AUTO_WRITEBACK_POLL_SECONDS,
                "paused_auth": _auto_wb_paused_auth if is_wb_master else False,
                "last_message": _auto_wb_last_msg,
            },
            "active_run_id": active["id"] if active else None,
        }
    )


@tencent_batch_bp.put("/writeback/master")
def set_writeback_master():
    """指定或取消当前电脑为全网唯一的腾讯文档回写主节点（仅 PG17 多设备场景需要）。"""
    global _auto_wb_paused_auth
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", True))
    with _connect() as conn:
        cur_wid = _get_worker_id() or _db.get_node_id()
        if enabled:
            _set_writeback_master_node(conn, cur_wid)
            _auto_wb_paused_auth = False
            msg = f"已将本机（{cur_wid}）设为腾讯文档回写主节点，将自动汇总回写所有电脑的发布记录"
        else:
            cur_master = _get_writeback_master_node(conn)
            if cur_master == cur_wid:
                _set_writeback_master_node(conn, "")
            msg = "已取消本机的腾讯文档回写主节点身份"
        conn.commit()
        is_wb_master, _, wb_master = _is_this_node_writeback_master(conn)
    return _ok(
        {
            "db_mode": _db.get_db_mode(),
            "node_id": _db.get_node_id(),
            "workspace_user": _get_scope_key(),
            "worker_id": cur_wid,
            "is_writeback_master": is_wb_master,
            "writeback_master_node": wb_master,
        },
        msg=msg,
    )


@tencent_batch_bp.put("/xhs-keywords")
def update_xhs_keywords():
    data = request.get_json(silent=True) or {}
    reset = bool(data.get("reset", False))
    raw_keywords = None if reset else data.get("keywords")
    if not reset and not isinstance(raw_keywords, list):
        return _err("keywords 参数必须为字符串数组", 400)
    with _connect() as conn:
        saved = _save_xhs_block_keywords(conn, raw_keywords)
        conn.commit()
    return _ok(
        {
            "xhs_block_keywords": saved,
            "default_xhs_block_keywords": list(DEFAULT_XHS_BLOCK_KEYWORDS),
        },
        msg="已恢复默认小红书屏蔽词" if reset else f"已保存 {len(saved)} 个小红书外站屏蔽词",
    )


@tencent_batch_bp.put("/excluded-accounts")
def update_excluded_accounts():
    """设置批量图文发布（自动 FIFO / 连续托管）中跳过或恢复的账号 ID 列表。"""
    data = request.get_json(silent=True) or {}
    now = datetime.now()
    with _connect() as conn:
        current = _get_excluded_account_ids(conn)
        if "excluded_account_ids" in data:
            next_set = set(_normalize_account_id_list(data.get("excluded_account_ids")))
            msg = f"已更新跳过账号列表（共 {len(next_set)} 个账号暂不参与自动发布）"
        else:
            excluded_flag = bool(data.get("excluded", True))
            target_ids = _normalize_account_id_list(
                data.get("account_ids")
                if isinstance(data.get("account_ids"), list)
                else ([data.get("account_id")] if data.get("account_id") is not None else [])
            )
            if not target_ids:
                return _err("请提供 account_id、account_ids 或 excluded_account_ids", 400)
            next_set = set(current)
            if excluded_flag:
                next_set.update(target_ids)
                msg = f"已将 {len(target_ids)} 个账号设为跳过（自动 FIFO 与连续托管均跳过）"
            else:
                next_set.difference_update(target_ids)
                msg = f"已恢复 {len(target_ids)} 个账号参与自动发布"

        saved = _save_excluded_account_ids(conn, next_set)
        conn.commit()

        cfg = _load_autopilot_config(conn)
        accounts_by_platform = _list_platform_accounts(conn)
        owners, unbound_count = _list_owners_summary(conn, accounts_by_platform)
        owner_by_id = {o["id"]: o for o in owners}
        fifo_queues = _format_queues_view(_load_fifo_queues(conn, owners), owner_by_id)
        today_quota = _build_today_quota_view(conn, cfg, now_dt=now)
        daily_schedule = _ensure_today_schedule(
            conn,
            cfg,
            now_dt=now,
            force_regenerate=(cfg.get("schedule_mode") == "time_windows"),
        )
    _autopilot_wakeup.set()
    return _ok(
        {
            "excluded_account_ids": saved,
            "accounts_by_platform": accounts_by_platform,
            "owners": owners,
            "unbound_count": unbound_count,
            "fifo_queues": fifo_queues,
            "today_quota": today_quota,
            "daily_schedule": daily_schedule,
        },
        msg=msg,
    )


@tencent_batch_bp.post("/sheet/load")
def load_sheet():
    data = request.get_json(silent=True) or {}
    raw_url = data.get("sheet_url") or ""
    force_refresh = bool(data.get("force_refresh", True))
    try:
        clean_url, _, _ = normalize_sheet_url(raw_url)
    except TencentSheetError as exc:
        return _err(str(exc), 400)

    try:
        with _connect() as conn:
            xhs_keywords = _get_xhs_block_keywords(conn)
            parsed = _load_sheet_rows_cached(
                conn, clean_url, xhs_keywords, force_refresh=force_refresh
            )
            _save_sheet_url(conn, clean_url)
            _sync_publish_urls_from_details(conn)
            active_claims = _load_active_row_claims(conn, clean_url)
            # 附加全网历史「正式发布」成功状态（排除 dry_run=1 演练记录）
            hist_rows = conn.execute(
                """
                SELECT t.row_code, t.platform, t.account_name, t.publish_url,
                       t.writeback_status, t.finished_at
                FROM tencent_batch_tasks t
                JOIN tencent_batch_runs r ON r.id = t.run_id
                WHERE t.sheet_url = ? AND t.status = 'success' AND r.dry_run = 0
                ORDER BY t.finished_at DESC
                """,
                (clean_url,),
            ).fetchall()
            conn.commit()
    except TencentSheetError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 拉取腾讯文档异常: %s", exc, exc_info=True)
        return _err(f"拉取腾讯文档失败: {exc}", 500)

    local_history: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for hr in hist_rows:
        local_history.setdefault(hr["row_code"], {}).setdefault(hr["platform"], []).append(
            {
                "account_name": hr["account_name"],
                "publish_url": hr["publish_url"],
                "writeback_status": hr["writeback_status"],
                "finished_at": hr["finished_at"],
            }
        )

    for row in parsed["rows"]:
        row["local_published"] = local_history.get(row["code"], {})
        row["claim_info"] = active_claims.get(row["code"])

    return _ok(parsed)


@tencent_batch_bp.get("/image-proxy")
def proxy_docimg():
    """代理加载腾讯文档内嵌缩略图（docimg 强制要求 Referer: https://docs.qq.com/）。"""
    img_url = (request.args.get("url") or "").strip()
    try:
        img_bytes, _, _, _, mime = download_docimg(img_url, timeout=15)
        resp = Response(img_bytes, mimetype=mime)
        resp.headers["Cache-Control"] = "private, max-age=3600"
        return resp
    except TencentSheetError as exc:
        return _err(str(exc), 400)


@tencent_batch_bp.post("/preview")
def preview_plan():
    data = request.get_json(silent=True) or {}
    try:
        clean_url, _, _ = normalize_sheet_url(data.get("sheet_url") or "")
        rows = data.get("rows")
        dispatch_mode = data.get("dispatch_mode") or "auto_fifo"
        if dispatch_mode not in ("auto_fifo", "manual"):
            dispatch_mode = "auto_fifo"
        default_skip = dispatch_mode == "auto_fifo"
        with _connect() as conn:
            if not isinstance(rows, list) or not rows:
                snap = load_sheet_snapshot(clean_url)
                rows = parse_content_rows(snap, xhs_block_keywords=_get_xhs_block_keywords(conn))["rows"]
            plan = _build_plan_items(
                conn=conn,
                sheet_url=clean_url,
                rows=rows,
                selected_platforms=data.get("platforms") or [],
                selected_account_ids=data.get("account_ids") or [],
                strategy=data.get("strategy") or "broadcast",
                skip_published=bool(data.get("skip_published", default_skip)),
                max_rows=int(data.get("max_rows") or 0),
                dispatch_mode=dispatch_mode,
                allowed_owner_ids=data.get("allowed_owner_ids") or None,
                only_unpublished_rows=bool(data.get("only_unpublished_rows", True)),
                excluded_account_ids=data.get("excluded_account_ids") if "excluded_account_ids" in data else None,
            )
        plan.pop("_next_queue_ids", None)
        plan.pop("_next_owner_last_bucket", None)
        return _ok(plan)
    except (TencentSheetError, ValueError) as exc:
        return _err(str(exc), 400)


@tencent_batch_bp.post("/runs")
def start_run():
    data = request.get_json(silent=True) or {}
    try:
        clean_url, _, _ = normalize_sheet_url(data.get("sheet_url") or "")
        rows = data.get("rows")
        sheet_title = str(data.get("sheet_title") or "")
        if not isinstance(rows, list) or not rows:
            snap = load_sheet_snapshot(clean_url)
            with _connect() as conn:
                kw = _get_xhs_block_keywords(conn)
            parsed = parse_content_rows(snap, xhs_block_keywords=kw)
            rows = parsed["rows"]
            sheet_title = parsed["sheet"]["title"]

        dispatch_mode = data.get("dispatch_mode") or "auto_fifo"
        if dispatch_mode not in ("auto_fifo", "manual"):
            dispatch_mode = "auto_fifo"
        strategy = data.get("strategy") or "broadcast"
        if strategy not in ("broadcast", "round_robin"):
            strategy = "broadcast"
        html_layout = data.get("html_layout") or "interleave"
        if html_layout not in ("interleave", "bottom"):
            html_layout = "interleave"
        dry_run = bool(data.get("dry_run", False))
        auto_writeback = bool(data.get("auto_writeback", True))
        interval_seconds = max(0, min(600, int(data.get("interval_seconds", 5))))
        default_skip = dispatch_mode == "auto_fifo"

        with _state_lock:
            with _connect() as conn:
                _db.advisory_xact_lock(conn, f"tencent_claim:{clean_url}")
                running = _find_active_local_run(conn)
                if running:
                    return _err("本机已有批量图文任务正在执行，请等待完成或先取消", 409)

                plan = _build_plan_items(
                    conn=conn,
                    sheet_url=clean_url,
                    rows=rows,
                    selected_platforms=data.get("platforms") or [],
                    selected_account_ids=data.get("account_ids") or [],
                    strategy=strategy,
                    skip_published=bool(data.get("skip_published", default_skip)),
                    max_rows=int(data.get("max_rows") or 0),
                    dispatch_mode=dispatch_mode,
                    allowed_owner_ids=data.get("allowed_owner_ids") or None,
                    only_unpublished_rows=bool(data.get("only_unpublished_rows", True)),
                    excluded_account_ids=data.get("excluded_account_ids") if "excluded_account_ids" in data else None,
                )
                if not plan["items"]:
                    reason_hint = ""
                    if plan.get("skipped"):
                        reason_hint = f"（例如：{plan['skipped'][0].get('reason', '')}）"
                    return _err(f"没有可执行的发布任务{reason_hint}", 400)

                run_id = str(uuid.uuid4())
                now = datetime.now().isoformat()
                cur_wid = _get_worker_id()
                cur_ws = _get_scope_key()
                conn.execute(
                    """
                    INSERT INTO tencent_batch_runs
                        (id, sheet_url, sheet_title, dispatch_mode, strategy, html_layout, dry_run,
                         auto_writeback, interval_seconds, status, total_tasks,
                         skipped_count, message, created_at, worker_id, workspace_user)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, '已入队等待执行', ?, ?, ?)
                    """,
                    (
                        run_id,
                        clean_url,
                        sheet_title,
                        dispatch_mode,
                        "auto_fifo" if dispatch_mode == "auto_fifo" else strategy,
                        html_layout,
                        1 if dry_run else 0,
                        1 if auto_writeback else 0,
                        interval_seconds,
                        len(plan["items"]),
                        plan["skipped_count"],
                        now,
                        cur_wid,
                        cur_ws,
                    ),
                )
                claimed_codes: set[str] = set()
                for item in plan["items"]:
                    if not dry_run and item["row_code"] not in claimed_codes:
                        _claim_row_atomic(
                            conn=conn,
                            sheet_url=clean_url,
                            row_code=item["row_code"],
                            owner_id=item.get("owner_id"),
                            owner_name=item.get("owner_name") or "",
                            worker_id=cur_wid,
                            workspace_user=cur_ws,
                            run_id=run_id,
                        )
                        claimed_codes.add(item["row_code"])
                    conn.execute(
                        """
                        INSERT INTO tencent_batch_tasks
                            (id, run_id, sheet_url, row_code, content_hash, title, content,
                             topics_raw, images_json, platform, account_id, account_name,
                             account_file, owner_id, owner_name, owner_type,
                             content_category, assign_source, status, writeback_status, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'none', ?)
                        """,
                        (
                            str(uuid.uuid4()),
                            run_id,
                            clean_url,
                            item["row_code"],
                            item["content_hash"],
                            item["title"],
                            item["content"],
                            item["topics_raw"],
                            json.dumps(item["images"], ensure_ascii=False),
                            item["platform"],
                            item["account_id"],
                            item["account_name"],
                            item["account_file"],
                            item.get("owner_id"),
                            item.get("owner_name") or "",
                            item.get("owner_type") or "",
                            item.get("content_category") or "",
                            item.get("assign_source") or "",
                            now,
                        ),
                    )
                # 仅正式发布模式下持久化推进 FIFO 队列顺序与双池轮转状态（演练模式不消耗位置）
                if dispatch_mode == "auto_fifo" and not dry_run and plan.get("_next_queue_ids"):
                    _save_fifo_queues(conn, plan["_next_queue_ids"])
                if dispatch_mode == "auto_fifo" and not dry_run and plan.get("_next_owner_last_bucket"):
                    _save_owner_last_xhs_bucket(conn, plan["_next_owner_last_bucket"])
                _save_sheet_url(conn, clean_url)
                conn.commit()

        _enqueue_run(run_id)
        return _ok({"run_id": run_id, "total_tasks": len(plan["items"])}, msg="批量发布任务已启动")
    except (TencentSheetError, ValueError) as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 创建批次失败: %s", exc, exc_info=True)
        return _err(f"启动批量任务失败: {exc}", 500)


def _active_workspace_filter(conn) -> str:
    """若当前处于工作区隔离上下文且存在 account_workspaces 表，返回当前工作区用户名，否则返回空串。"""
    ws_user = _db.get_workspace_user()
    if not ws_user and (getattr(conn, "is_postgres", False) or _db.is_postgres()):
        ws_user = _db.get_saved_workspace_user()
    if ws_user and _db.table_exists(conn, "account_workspaces"):
        return ws_user
    return ""


def _attach_run_owner_names(conn, runs_list: list[dict[str, Any]], ws_user: str = "") -> None:
    """为批次列表补齐每个批次涉及的归属人员名称（去重保序，存量空 owner_name 兜底查绑定表）。"""
    if not runs_list:
        return
    run_ids = [r["id"] for r in runs_list]
    ph = ",".join("?" * len(run_ids))
    order_col = "seq" if getattr(conn, "is_postgres", False) else "rowid"
    if ws_user:
        task_rows = conn.execute(
            f"""
            SELECT t.run_id, t.owner_name, t.account_id
            FROM tencent_batch_tasks t
            JOIN account_workspaces w ON w.account_id = t.account_id
            WHERE w.username = ? AND t.run_id IN ({ph})
            ORDER BY t.{order_col} ASC
            """,
            (ws_user, *run_ids),
        ).fetchall()
    else:
        task_rows = conn.execute(
            f"""
            SELECT t.run_id, t.owner_name, t.account_id
            FROM tencent_batch_tasks t
            WHERE t.run_id IN ({ph})
            ORDER BY t.{order_col} ASC
            """,
            tuple(run_ids),
        ).fetchall()

    acc_owner_map: dict[int, str] = {}
    need_fallback = any(
        not (tr["owner_name"] or "").strip() and tr["account_id"] is not None
        for tr in task_rows
    )
    if (
        need_fallback
        and _db.table_exists(conn, "account_owner_bindings")
        and _db.table_exists(conn, "account_owners")
    ):
        for br in conn.execute(
            """
            SELECT b.account_id, o.name AS owner_name
            FROM account_owner_bindings b
            JOIN account_owners o ON o.id = b.owner_id
            """
        ).fetchall():
            oname = (br["owner_name"] or "").strip()
            if oname:
                acc_owner_map[int(br["account_id"])] = oname

    owners_by_run: dict[str, list[str]] = {}
    for tr in task_rows:
        rid = tr["run_id"]
        name = (tr["owner_name"] or "").strip()
        if not name and tr["account_id"] is not None:
            name = acc_owner_map.get(int(tr["account_id"]), "")
        if not name:
            continue
        bucket = owners_by_run.setdefault(rid, [])
        if name not in bucket:
            bucket.append(name)

    for item in runs_list:
        item["owner_names"] = "、".join(owners_by_run.get(item["id"], []))


@tencent_batch_bp.get("/runs")
def list_runs():
    with _connect() as conn:
        _sync_publish_urls_from_details(conn)
        ws_user = _active_workspace_filter(conn)
        if ws_user:
            rows = conn.execute(
                """
                SELECT r.*
                FROM tencent_batch_runs r
                WHERE EXISTS (
                    SELECT 1
                    FROM tencent_batch_tasks t
                    JOIN account_workspaces w ON w.account_id = t.account_id
                    WHERE t.run_id = r.id AND w.username = ?
                )
                ORDER BY r.created_at DESC
                LIMIT 30
                """,
                (ws_user,),
            ).fetchall()
            result = [dict(r) for r in rows]
            if result:
                run_ids = [r["id"] for r in result]
                ph = ",".join("?" * len(run_ids))
                agg_rows = conn.execute(
                    f"""
                    SELECT t.run_id,
                           COUNT(*) AS total_tasks,
                           SUM(CASE WHEN t.status = 'success' THEN 1 ELSE 0 END) AS success_count,
                           SUM(CASE WHEN t.status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                           SUM(CASE WHEN t.status IN ('skipped', 'cancelled') THEN 1 ELSE 0 END) AS skipped_count
                    FROM tencent_batch_tasks t
                    JOIN account_workspaces w ON w.account_id = t.account_id
                    WHERE w.username = ? AND t.run_id IN ({ph})
                    GROUP BY t.run_id
                    """,
                    (ws_user, *run_ids),
                ).fetchall()
                agg_map = {a["run_id"]: a for a in agg_rows}
                for item in result:
                    a = agg_map.get(item["id"])
                    if a:
                        item["total_tasks"] = int(a["total_tasks"] or 0)
                        item["success_count"] = int(a["success_count"] or 0)
                        item["failed_count"] = int(a["failed_count"] or 0)
                        item["skipped_count"] = int(a["skipped_count"] or 0)
                _attach_run_owner_names(conn, result, ws_user=ws_user)
            return _ok(result)

        rows = conn.execute(
            "SELECT * FROM tencent_batch_runs ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
        result = [dict(r) for r in rows]
        _attach_run_owner_names(conn, result)
    return _ok(result)


@tencent_batch_bp.get("/runs/<run_id>")
def get_run_detail(run_id: str):
    with _connect() as conn:
        _sync_publish_urls_from_details(conn, run_id=run_id)
        run_row = conn.execute(
            "SELECT * FROM tencent_batch_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if not run_row:
            return _err("批次不存在", 404)
        order_col = "seq" if getattr(conn, "is_postgres", False) else "rowid"
        ws_user = _active_workspace_filter(conn)
        run_dict = dict(run_row)
        if ws_user:
            tasks = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT t.*
                    FROM tencent_batch_tasks t
                    JOIN account_workspaces w ON w.account_id = t.account_id
                    WHERE t.run_id = ? AND w.username = ?
                    ORDER BY t.{order_col} ASC
                    """,
                    (run_id, ws_user),
                ).fetchall()
            ]
            if not tasks:
                has_any = conn.execute(
                    "SELECT 1 FROM tencent_batch_tasks WHERE run_id = ? LIMIT 1",
                    (run_id,),
                ).fetchone()
                if has_any:
                    return _err("该批次中无当前电脑绑定账号的任务", 404)
            run_dict["total_tasks"] = len(tasks)
            run_dict["success_count"] = sum(1 for t in tasks if t.get("status") == "success")
            run_dict["failed_count"] = sum(1 for t in tasks if t.get("status") == "failed")
            run_dict["skipped_count"] = sum(1 for t in tasks if t.get("status") in ("skipped", "cancelled"))
        else:
            tasks = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM tencent_batch_tasks WHERE run_id = ? ORDER BY {order_col} ASC",
                    (run_id,),
                ).fetchall()
            ]
    for t in tasks:
        t["platform_name"] = SUPPORTED_PLATFORMS.get(t["platform"], {}).get("name", t["platform"])
        try:
            t["image_count"] = len(json.loads(t.get("images_json") or "[]"))
        except Exception:
            t["image_count"] = 0
    return _ok({"run": run_dict, "tasks": tasks})


@tencent_batch_bp.post("/runs/<run_id>/cancel")
def cancel_run(run_id: str):
    with _state_lock:
        ev = _cancel_events.get(run_id)
        if ev:
            ev.set()
    with _connect() as conn:
        run_row = conn.execute(
            "SELECT status FROM tencent_batch_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if not run_row:
            return _err("批次不存在", 404)
        if run_row["status"] in ("queued", "running"):
            conn.execute(
                "UPDATE tencent_batch_runs SET message = '正在取消中...' WHERE id = ?",
                (run_id,),
            )
            conn.commit()
    return _ok({"run_id": run_id}, msg="已发送取消指令")


@tencent_batch_bp.post("/runs/<run_id>/retry")
def retry_failed_tasks(run_id: str):
    with _state_lock:
        with _connect() as conn:
            running = _find_active_local_run(conn)
            if running:
                return _err("本机已有批量图文任务正在执行，请稍后再重试", 409)

            run_row = conn.execute(
                "SELECT * FROM tencent_batch_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not run_row:
                return _err("批次不存在", 404)
            run_dict = dict(run_row)

            ws_user = _active_workspace_filter(conn)
            if ws_user:
                target_rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, sheet_url, row_code, owner_id, owner_name, status
                        FROM tencent_batch_tasks
                        WHERE run_id = ?
                          AND status IN ('failed', 'cancelled')
                          AND account_id IN (SELECT account_id FROM account_workspaces WHERE username = ?)
                        """,
                        (run_id, ws_user),
                    ).fetchall()
                ]
            else:
                target_rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, sheet_url, row_code, owner_id, owner_name, status
                        FROM tencent_batch_tasks
                        WHERE run_id = ? AND status IN ('failed', 'cancelled')
                        """,
                        (run_id,),
                    ).fetchall()
                ]
            if not target_rows:
                return _err("该批次没有需要恢复或重试的失败/取消任务", 400)

            claim_ok, claim_err = _reclaim_rows_for_retry(conn, run_dict, target_rows)
            if not claim_ok:
                return _err(claim_err, 409)

            target_ids = [t["id"] for t in target_rows]
            placeholders = ",".join("?" for _ in target_ids)
            changed = conn.execute(
                f"""
                UPDATE tencent_batch_tasks
                SET status = 'pending', error_message = '', started_at = '', finished_at = ''
                WHERE run_id = ? AND id IN ({placeholders}) AND status IN ('failed', 'cancelled')
                """,
                [run_id, *target_ids],
            ).rowcount

            has_cancelled = any(t["status"] == "cancelled" for t in target_rows)
            run_msg = "恢复取消任务已入队" if has_cancelled else "重试任务已入队"
            conn.execute(
                "UPDATE tencent_batch_runs SET status = 'queued', message = ?, finished_at = '' WHERE id = ?",
                (run_msg, run_id),
            )
            _sync_autopilot_slot_for_run(conn, run_id, "running", "已手动恢复执行")
            _refresh_run_counters(conn, run_id)
            conn.commit()

    _enqueue_run(run_id)
    return _ok({"run_id": run_id, "retried": changed}, msg=f"已重新入队 {changed} 条任务")


@tencent_batch_bp.post("/runs/<run_id>/tasks/<task_id>/retry")
def retry_single_task(run_id: str, task_id: str):
    with _state_lock:
        with _connect() as conn:
            running = _find_active_local_run(conn)
            if running:
                return _err("本机已有批量图文任务正在执行，请稍后再重试", 409)

            run_row = conn.execute(
                "SELECT * FROM tencent_batch_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not run_row:
                return _err("批次不存在", 404)
            run_dict = dict(run_row)

            task_row = conn.execute(
                "SELECT id, sheet_url, row_code, owner_id, owner_name, status, account_id FROM tencent_batch_tasks WHERE id = ? AND run_id = ?",
                (task_id, run_id),
            ).fetchone()
            if not task_row:
                return _err("任务不存在", 404)
            task_dict = dict(task_row)
            ws_user = _active_workspace_filter(conn)
            if ws_user:
                owned = conn.execute(
                    "SELECT 1 FROM account_workspaces WHERE account_id = ? AND username = ?",
                    (task_dict["account_id"], ws_user),
                ).fetchone()
                if not owned:
                    return _err("该任务对应的账号不在当前电脑工作区中，无法在本机重试", 403)
            if task_dict["status"] not in ("failed", "cancelled"):
                return _err("仅支持恢复或重试失败/已取消的任务", 400)

            claim_ok, claim_err = _reclaim_rows_for_retry(conn, run_dict, [task_dict])
            if not claim_ok:
                return _err(claim_err, 409)

            conn.execute(
                """
                UPDATE tencent_batch_tasks
                SET status = 'pending', error_message = '', started_at = '', finished_at = ''
                WHERE id = ? AND run_id = ? AND status IN ('failed', 'cancelled')
                """,
                (task_id, run_id),
            )
            run_msg = "单条取消任务已恢复入队" if task_dict["status"] == "cancelled" else "单条重试任务已入队"
            conn.execute(
                "UPDATE tencent_batch_runs SET status = 'queued', message = ?, finished_at = '' WHERE id = ?",
                (run_msg, run_id),
            )
            _sync_autopilot_slot_for_run(conn, run_id, "running", "已手动恢复执行")
            _refresh_run_counters(conn, run_id)
            conn.commit()

    _enqueue_run(run_id)
    return _ok({"run_id": run_id, "task_id": task_id, "retried": 1}, msg="已重新入队该任务")


def _parse_single_day_param(raw_date: Any) -> str:
    """解析单日筛选参数（YYYY-MM-DD），空值默认今天，非法格式抛 ValueError。"""
    day = str(raw_date or "").strip()
    if not day:
        return datetime.now().strftime("%Y-%m-%d")
    try:
        parsed = datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("日期格式无效，请使用 YYYY-MM-DD 格式") from exc
    return parsed.strftime("%Y-%m-%d")


def _query_failed_tasks_by_date(conn, day: str, ws_user: str = "") -> list[dict[str, Any]]:
    """查询指定单日（按失败时间/创建时间归属当天）的失败任务列表，兼容工作区隔离与人员名称兜底。"""
    order_col = "seq" if getattr(conn, "is_postgres", False) else "rowid"
    date_expr = "substr(COALESCE(NULLIF(t.finished_at, ''), NULLIF(t.created_at, ''), r.created_at), 1, 10)"
    if ws_user:
        rows = conn.execute(
            f"""
            SELECT t.*,
                   r.status AS run_status,
                   r.created_at AS run_created_at,
                   r.sheet_title AS sheet_title,
                   r.dry_run AS dry_run,
                   r.strategy AS strategy,
                   r.worker_id AS worker_id
            FROM tencent_batch_tasks t
            JOIN tencent_batch_runs r ON r.id = t.run_id
            JOIN account_workspaces w ON w.account_id = t.account_id
            WHERE t.status = 'failed'
              AND w.username = ?
              AND {date_expr} = ?
            ORDER BY COALESCE(NULLIF(t.finished_at, ''), NULLIF(t.created_at, ''), r.created_at) DESC,
                     t.{order_col} DESC
            """,
            (ws_user, day),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT t.*,
                   r.status AS run_status,
                   r.created_at AS run_created_at,
                   r.sheet_title AS sheet_title,
                   r.dry_run AS dry_run,
                   r.strategy AS strategy,
                   r.worker_id AS worker_id
            FROM tencent_batch_tasks t
            JOIN tencent_batch_runs r ON r.id = t.run_id
            WHERE t.status = 'failed'
              AND {date_expr} = ?
            ORDER BY COALESCE(NULLIF(t.finished_at, ''), NULLIF(t.created_at, ''), r.created_at) DESC,
                     t.{order_col} DESC
            """,
            (day,),
        ).fetchall()

    tasks = [dict(r) for r in rows]
    acc_owner_map: dict[int, str] = {}
    need_fallback = any(
        not (t.get("owner_name") or "").strip() and t.get("account_id") is not None
        for t in tasks
    )
    if (
        need_fallback
        and _db.table_exists(conn, "account_owner_bindings")
        and _db.table_exists(conn, "account_owners")
    ):
        for br in conn.execute(
            """
            SELECT b.account_id, o.name AS owner_name
            FROM account_owner_bindings b
            JOIN account_owners o ON o.id = b.owner_id
            """
        ).fetchall():
            oname = (br["owner_name"] or "").strip()
            if oname:
                acc_owner_map[int(br["account_id"])] = oname

    for t in tasks:
        t["platform_name"] = SUPPORTED_PLATFORMS.get(t["platform"], {}).get("name", t["platform"])
        if not (t.get("owner_name") or "").strip() and t.get("account_id") is not None:
            t["owner_name"] = acc_owner_map.get(int(t["account_id"]), "")
        t["failed_at"] = t.get("finished_at") or t.get("created_at") or t.get("run_created_at") or ""
    return tasks


@tencent_batch_bp.get("/failed-tasks")
def list_failed_tasks():
    try:
        day = _parse_single_day_param(request.args.get("date"))
    except ValueError as exc:
        return _err(str(exc), 400)

    with _connect() as conn:
        ws_user = _active_workspace_filter(conn)
        tasks = _query_failed_tasks_by_date(conn, day, ws_user=ws_user)
        has_active = bool(_find_active_local_run(conn))
    return _ok(
        {
            "date": day,
            "tasks": tasks,
            "total": len(tasks),
            "has_active_local_run": has_active,
        }
    )


@tencent_batch_bp.post("/failed-tasks/retry")
def retry_failed_tasks_by_date():
    data = request.get_json(silent=True) or {}
    try:
        day = _parse_single_day_param(data.get("date"))
    except ValueError as exc:
        return _err(str(exc), 400)

    enqueued_run_ids: list[str] = []
    skipped_msgs: list[str] = []
    total_retried = 0

    with _state_lock:
        with _connect() as conn:
            running = _find_active_local_run(conn)
            if running:
                return _err("本机已有批量图文任务正在执行，请稍后再重试", 409)

            ws_user = _active_workspace_filter(conn)
            tasks = _query_failed_tasks_by_date(conn, day, ws_user=ws_user)
            if not tasks:
                return _err(f"{day} 没有可重试的失败任务", 400)

            # 按原批次时间正序分组，保证同日多批次串行入队
            by_run: dict[str, list[dict[str, Any]]] = {}
            for t in reversed(tasks):
                by_run.setdefault(t["run_id"], []).append(t)

            for rid, run_tasks in by_run.items():
                run_row = conn.execute(
                    "SELECT * FROM tencent_batch_runs WHERE id = ?", (rid,)
                ).fetchone()
                if not run_row:
                    continue
                run_dict = dict(run_row)
                if run_dict.get("status") in ("queued", "running"):
                    skipped_msgs.append(f"批次 {rid[:8]} 正在执行中")
                    continue

                claim_ok, claim_err = _reclaim_rows_for_retry(conn, run_dict, run_tasks)
                if not claim_ok:
                    skipped_msgs.append(claim_err)
                    continue

                target_ids = [t["id"] for t in run_tasks]
                placeholders = ",".join("?" for _ in target_ids)
                changed = conn.execute(
                    f"""
                    UPDATE tencent_batch_tasks
                    SET status = 'pending', error_message = '', started_at = '', finished_at = ''
                    WHERE run_id = ? AND id IN ({placeholders}) AND status = 'failed'
                    """,
                    [rid, *target_ids],
                ).rowcount
                if changed <= 0:
                    continue

                conn.execute(
                    "UPDATE tencent_batch_runs SET status = 'queued', message = '按日期一键重试已入队', finished_at = '' WHERE id = ?",
                    (rid,),
                )
                _sync_autopilot_slot_for_run(conn, rid, "running", "已按日期一键重试")
                _refresh_run_counters(conn, rid)
                total_retried += changed
                enqueued_run_ids.append(rid)

            if not enqueued_run_ids:
                conn.rollback()
                err_detail = "；".join(skipped_msgs) if skipped_msgs else f"{day} 没有可重试的失败任务"
                return _err(err_detail, 409 if skipped_msgs else 400)

            conn.commit()

    for rid in enqueued_run_ids:
        _enqueue_run(rid)

    msg = f"已一键重新入队 {day} 的 {total_retried} 条失败任务（共 {len(enqueued_run_ids)} 个批次）"
    if skipped_msgs:
        msg += f"；已跳过 {len(skipped_msgs)} 个冲突批次"
    return _ok(
        {
            "date": day,
            "retried": total_retried,
            "runs": len(enqueued_run_ids),
            "run_ids": enqueued_run_ids,
            "skipped": skipped_msgs,
        },
        msg=msg,
    )


# ---------------------------------------------------------------------------
# 腾讯文档登录态管理 & 回写
# ---------------------------------------------------------------------------

@tencent_batch_bp.get("/auth/status")
def auth_status():
    global _auto_wb_paused_auth
    raw_url = request.args.get("sheet_url") or ""
    if not raw_url:
        with _connect() as conn:
            raw_url = _get_saved_sheet_url(conn)
    try:
        res = check_auth(raw_url)
        if res.get("logged_in"):
            _auto_wb_paused_auth = False
        return _ok(res)
    except TencentSheetError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 检测腾讯文档登录态失败: %s", exc, exc_info=True)
        return _err(f"检测腾讯文档登录态失败: {exc}", 500)


@tencent_batch_bp.post("/auth/login")
def auth_login():
    global _auto_wb_paused_auth
    data = request.get_json(silent=True) or {}
    raw_url = data.get("sheet_url") or ""
    if not raw_url:
        with _connect() as conn:
            raw_url = _get_saved_sheet_url(conn)
    try:
        clean_url, _, _ = normalize_sheet_url(raw_url)
    except TencentSheetError as exc:
        return _err(str(exc), 400)

    def _bg_login():
        global _auto_wb_paused_auth
        try:
            res = open_login_window(clean_url)
            if res.get("logged_in"):
                _auto_wb_paused_auth = False
        except Exception as exc:
            logger.warning("[tencent_batch] 登录窗口结束/异常: %s", exc)

    threading.Thread(target=_bg_login, daemon=True, name="tencent-doc-login").start()
    return _ok(
        {"sheet_url": clean_url},
        msg="已在服务器/当前桌面弹出独立 Edge 登录窗口，请完成登录并确认能看到表格后关闭窗口，再点击「检测登录态」",
    )


@tencent_batch_bp.post("/writeback")
def writeback_to_sheet():
    data = request.get_json(silent=True) or {}
    run_id = (data.get("run_id") or "").strip() or None
    raw_url = (data.get("sheet_url") or "").strip()
    trigger_sync = bool(data.get("trigger_sync", False))
    include_all_success = bool(data.get("include_all_success", False))

    run_dry_run = False
    with _connect() as conn:
        is_wb_master, _, wb_master = _is_this_node_writeback_master(conn)
        ws_user = _active_workspace_filter(conn)
        if run_id:
            r = conn.execute(
                "SELECT sheet_url, dry_run FROM tencent_batch_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if r:
                if not raw_url:
                    raw_url = r["sheet_url"]
                run_dry_run = bool(r["dry_run"])
        if not raw_url:
            raw_url = _get_saved_sheet_url(conn)

        missing_detail_ids: list[str] = []
        if trigger_sync and run_id:
            _sync_publish_urls_from_details(conn, run_id=run_id)
            if ws_user:
                rows_missing = conn.execute(
                    """
                    SELECT t.detail_id
                    FROM tencent_batch_tasks t
                    JOIN account_workspaces w ON w.account_id = t.account_id
                    WHERE t.run_id = ? AND w.username = ?
                      AND t.status = 'success'
                      AND COALESCE(t.detail_id, '') != ''
                      AND COALESCE(t.publish_url, '') = ''
                    """,
                    (run_id, ws_user),
                ).fetchall()
            else:
                rows_missing = conn.execute(
                    """
                    SELECT detail_id
                    FROM tencent_batch_tasks
                    WHERE run_id = ?
                      AND status = 'success'
                      AND COALESCE(detail_id, '') != ''
                      AND COALESCE(publish_url, '') = ''
                    """,
                    (run_id,),
                ).fetchall()
            missing_detail_ids = [row["detail_id"] for row in rows_missing]

    try:
        clean_url, _, _ = normalize_sheet_url(raw_url)
        if trigger_sync:
            try:
                from services import work_stats_sync
                if run_id:
                    if missing_detail_ids:
                        work_stats_sync.trigger_sync(detail_ids=missing_detail_ids)
                        time.sleep(1)
                else:
                    work_stats_sync.trigger_sync()
                    time.sleep(1)
            except Exception as exc:
                logger.warning("[tencent_batch] 触发回链同步失败(继续回写已有数据): %s", exc)

        # PG17 多机模式下非回写主节点不在本机拉起 Edge，而是把任务入队交由唯一回写主节点统一写表
        if _db.is_postgres() and not is_wb_master:
            if not wb_master:
                return _err(
                    "当前尚未指定腾讯文档回写主节点，请先在主节点电脑右上角点击「设本机为回写主节点」并登录腾讯文档",
                    400,
                )
            if run_id and run_dry_run:
                return _err(
                    "演练模式批次不会由主节点后台自动回写，如需验证回写请在主节点执行或使用正式发布",
                    400,
                )
            with _connect() as conn:
                _sync_publish_urls_from_details(conn, run_id=run_id)
                if run_id:
                    conn.execute(
                        "UPDATE tencent_batch_runs SET auto_writeback = 1 WHERE id = ? AND dry_run = 0",
                        (run_id,),
                    )
                    status_cond = "" if include_all_success else " AND writeback_status = 'failed'"
                    if ws_user:
                        queued = conn.execute(
                            f"""
                            UPDATE tencent_batch_tasks
                            SET writeback_status = CASE
                                WHEN COALESCE(publish_url, '') != '' THEN 'pending_url'
                                ELSE 'pending_account'
                            END,
                            writeback_error = ''
                            WHERE run_id = ? AND status = 'success'{status_cond}
                              AND account_id IN (SELECT account_id FROM account_workspaces WHERE username = ?)
                            """,
                            (run_id, ws_user),
                        ).rowcount
                    else:
                        queued = conn.execute(
                            f"""
                            UPDATE tencent_batch_tasks
                            SET writeback_status = CASE
                                WHEN COALESCE(publish_url, '') != '' THEN 'pending_url'
                                ELSE 'pending_account'
                            END,
                            writeback_error = ''
                            WHERE run_id = ? AND status = 'success'{status_cond}
                            """,
                            (run_id,),
                        ).rowcount
                else:
                    status_cond = "" if include_all_success else " AND writeback_status = 'failed'"
                    if ws_user:
                        queued = conn.execute(
                            f"""
                            UPDATE tencent_batch_tasks
                            SET writeback_status = CASE
                                WHEN COALESCE(publish_url, '') != '' THEN 'pending_url'
                                ELSE 'pending_account'
                            END,
                            writeback_error = ''
                            WHERE sheet_url = ? AND status = 'success'{status_cond}
                              AND run_id IN (SELECT id FROM tencent_batch_runs WHERE dry_run = 0)
                              AND account_id IN (SELECT account_id FROM account_workspaces WHERE username = ?)
                            """,
                            (clean_url, ws_user),
                        ).rowcount
                    else:
                        queued = conn.execute(
                            f"""
                            UPDATE tencent_batch_tasks
                            SET writeback_status = CASE
                                WHEN COALESCE(publish_url, '') != '' THEN 'pending_url'
                                ELSE 'pending_account'
                            END,
                            writeback_error = ''
                            WHERE sheet_url = ? AND status = 'success'{status_cond}
                              AND run_id IN (SELECT id FROM tencent_batch_runs WHERE dry_run = 0)
                            """,
                            (clean_url,),
                        ).rowcount
                conn.commit()
            msg = (
                f"已将 {queued} 条任务提交给回写主节点（{wb_master}），后台约 {_AUTO_WRITEBACK_POLL_SECONDS} 秒内自动补写"
                if queued > 0
                else f"暂无可重新提交的任务（已由主节点 {wb_master} 统一负责回写）"
            )
            return _ok(
                {
                    "written": 0,
                    "tasks": queued,
                    "queued_for_master": True,
                    "queued_tasks": queued,
                    "writeback_master_node": wb_master,
                    "message": msg,
                },
                msg=msg,
            )

        # 允许用户把演练或已 done 但新拿到 publish_url 的任务也纳入回写检查
        if run_id and include_all_success:
            with _connect() as conn:
                _sync_publish_urls_from_details(conn, run_id=run_id)
                conn.execute(
                    """
                    UPDATE tencent_batch_tasks
                    SET writeback_status = CASE
                        WHEN COALESCE(publish_url, '') != '' THEN 'pending_url'
                        ELSE 'pending_account'
                    END,
                    writeback_error = ''
                    WHERE run_id = ? AND status = 'success'
                    """,
                    (run_id,),
                )
                conn.commit()

        _auto_wb_failed_retry_after.pop(clean_url, None)
        with _db.advisory_lock("tencent_writeback") as acquired:
            if not acquired:
                return _err("当前已有腾讯文档回写任务正在执行，请稍后再试", 409)
            res = _perform_writeback(clean_url, run_id=run_id)
        return _ok(res, msg=res.get("message", "回写完成"))
    except TencentSheetError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 回写腾讯文档失败: %s", exc, exc_info=True)
        return _err(f"回写腾讯文档失败: {exc}", 500)


# ---------------------------------------------------------------------------
# 连续自动托管 API（/api/tencent-batch/autopilot/*）
# ---------------------------------------------------------------------------

def _build_autopilot_payload(
    force_regenerate: bool = False,
    rebalance_stale: bool = False,
) -> dict[str, Any]:
    now = datetime.now()
    with _connect() as conn:
        cfg = _load_autopilot_config(conn)
        quota = _build_today_quota_view(conn, cfg, now_dt=now)
        schedule = _ensure_today_schedule(
            conn,
            cfg,
            now_dt=now,
            force_regenerate=force_regenerate,
            rebalance_stale=rebalance_stale,
        )
        is_wb_master, cur_wid, wb_master = _is_this_node_writeback_master(conn)
    with _autopilot_lock:
        state = dict(_autopilot_state)
    return {
        "config": cfg,
        "state": state,
        "today_quota": quota,
        "daily_schedule": schedule,
        "node_info": {
            "db_mode": _db.get_db_mode(),
            "node_id": _db.get_node_id(),
            "workspace_user": _get_scope_key(),
            "worker_id": cur_wid,
            "is_writeback_master": is_wb_master,
            "writeback_master_node": wb_master,
        },
        "auto_writeback_daemon": {
            "enabled": is_wb_master,
            "is_writeback_master": is_wb_master,
            "writeback_master_node": wb_master,
            "interval_seconds": _AUTO_WRITEBACK_POLL_SECONDS,
            "paused_auth": _auto_wb_paused_auth if is_wb_master else False,
            "last_message": _auto_wb_last_msg,
        },
    }


@tencent_batch_bp.get("/autopilot/status")
def autopilot_status():
    return _ok(_build_autopilot_payload())


def _validate_autopilot_window_capacity(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    today_str: str | None = None,
) -> None:
    """校验时间段数量是否满足每人每时段最多 1 次的发送要求（任务数 > 时段数时抛 ValueError）。"""
    if cfg.get("schedule_mode", "time_windows") != "time_windows":
        return
    all_windows = _collect_all_windows(cfg, strict_overlap=True)
    total_windows = len(all_windows)
    day = today_str or datetime.now().strftime("%Y-%m-%d")

    if not _uses_ramp_quota(cfg):
        required = max(1, int(cfg.get("daily_limit") or 2))
        if required > total_windows:
            raise ValueError(
                f"每日任务数量（{required} 次/人）大于已配置时间段数量（{total_windows} 个，含主时段与备用时段）；"
                f"每个人员在一个时间段内只能发送 1 次，请至少配置 {required} 个时间段或调低每日上限"
            )
        return

    # 6 天阶梯随机模式：按当前所有活跃人员所在周阶段的最大可能篇数校验（W1≥3、W2≥4、W3+≥5）
    valid_platforms = set(p for p in (cfg.get("platforms") or []) if p in SUPPORTED_PLATFORMS)
    accounts_by_plat = _list_platform_accounts(conn)
    all_accs = [
        a
        for pkey, accs in accounts_by_plat.items()
        if pkey in valid_platforms
        for a in accs
        if a.get("valid") and not a.get("excluded") and a.get("owner_id") is not None
    ]
    if all_accs:
        quotas = _resolve_account_quotas(conn, [a["id"] for a in all_accs], cfg, day)
        required = max(
            (max(int(q["max_limit"]), int(q["daily_limit"])) for q in quotas.values()),
            default=3,
        )
    else:
        required = 3

    if required > total_windows:
        raise ValueError(
            f"当前最高阶段每日最多需发送 {required} 次/人，大于已配置时间段数量（{total_windows} 个，含主时段与备用时段）；"
            f"每个人员在一个时间段内只能发送 1 次，请至少配置 {required} 个不重叠的时间段"
        )


@tencent_batch_bp.put("/autopilot/config")
def autopilot_save_config():
    data = request.get_json(silent=True) or {}
    try:
        if data.get("sheet_url"):
            normalize_sheet_url(data["sheet_url"])
        with _connect() as conn:
            merged = {**_load_autopilot_config(conn), **data}
            norm = _normalize_autopilot_config(merged, fallback_url=_get_saved_sheet_url(conn))
            _validate_autopilot_window_capacity(conn, norm)
            cfg = _save_autopilot_config(conn, norm)
            if cfg.get("sheet_url"):
                _save_sheet_url(conn, cfg["sheet_url"])
            conn.commit()
        payload = _build_autopilot_payload(force_regenerate=(cfg.get("schedule_mode") == "time_windows"))
        _autopilot_wakeup.set()
        return _ok(payload, msg="连续托管配置已保存，已更新今日剩余发送时间表")
    except (TencentSheetError, ValueError) as exc:
        return _err(str(exc), 400)


@tencent_batch_bp.post("/autopilot/regenerate")
def autopilot_regenerate_schedule():
    """重新随机生成今日尚未执行的剩余发送时间槽（已执行槽位与今日账号配额保持不变）。"""
    payload = _build_autopilot_payload(force_regenerate=True)
    _autopilot_wakeup.set()
    summary = (payload.get("daily_schedule") or {}).get("summary") or {}
    msg = (
        f"已重新生成今日时间表：主时段 {summary.get('primary_count', 0)} 轮，"
        f"备用时段 {summary.get('fallback_count', 0)} 轮"
    )
    if summary.get("unscheduled_count"):
        msg += f"（仍有 {summary['unscheduled_count']} 轮超出今日全部时段，留待次日）"
    return _ok(payload, msg=msg)


@tencent_batch_bp.post("/autopilot/start")
def autopilot_start():
    data = request.get_json(silent=True) or {}
    try:
        with _connect() as conn:
            merged = {**_load_autopilot_config(conn), **data}
            clean_url, _, _ = normalize_sheet_url(merged.get("sheet_url") or "")
            merged["sheet_url"] = clean_url
            norm = _normalize_autopilot_config(merged, fallback_url=_get_saved_sheet_url(conn))
            _validate_autopilot_window_capacity(conn, norm)
            cfg = _save_autopilot_config(conn, norm)
            _save_sheet_url(conn, clean_url)
            conn.commit()
    except (TencentSheetError, ValueError) as exc:
        return _err(str(exc), 400)

    _ensure_autopilot_thread()
    cur_ws_user = _db.get_workspace_user() or _db.get_saved_workspace_user()
    payload = _build_autopilot_payload(rebalance_stale=True)
    with _autopilot_lock:
        _autopilot_state["running"] = True
        _autopilot_state["phase"] = "idle"
        _autopilot_state["workspace_user"] = cur_ws_user
        _autopilot_state["next_run_at"] = ""
        _autopilot_state["force_next_now"] = False
        quota_desc = "6天阶梯随机(W1:1-3 / W2:3-4 / W3+:4-5)" if cfg["quota_mode"] == "ramp" else f"固定上限 {cfg['daily_limit']} 条/号/天"
        if cfg["schedule_mode"] == "time_windows":
            tw_desc = "、".join(f"{w['start']}-{w['end']}" for w in cfg["time_windows"])
            fb_desc = "、".join(f"{w['start']}-{w['end']}" for w in cfg["fallback_windows"])
            fb_part = f"，备用时段 {fb_desc}" if fb_desc else ""
            _autopilot_state["message"] = (
                f"连续自动托管已开启（{quota_desc}；主时段 {tw_desc}{fb_part}；"
                f"不同人 {cfg['between_owners_interval_min']}+0~{cfg['between_owners_jitter_min']}分，"
                f"同账号发完满 {cfg['same_account_min_interval_min']}分）"
            )
        else:
            _autopilot_state["message"] = (
                f"连续自动托管已开启（{quota_desc}，"
                f"同人间隔 {cfg['same_owner_interval_min']}+0~{cfg['same_owner_jitter_min']}分，"
                f"不同人间隔 {cfg['between_owners_interval_min']}+0~{cfg['between_owners_jitter_min']}分）"
            )
        payload["state"] = dict(_autopilot_state)
    _autopilot_wakeup.set()
    return _ok(payload, msg="连续自动托管已启动")


@tencent_batch_bp.post("/autopilot/stop")
def autopilot_stop():
    data = request.get_json(silent=True) or {}
    cancel_current = bool(data.get("cancel_current", False))
    active_rid = ""
    with _autopilot_lock:
        _autopilot_state["running"] = False
        _autopilot_state["phase"] = "stopped"
        _autopilot_state["next_run_at"] = ""
        _autopilot_state["force_next_now"] = False
        active_rid = _autopilot_state.get("last_run_id") or ""
        _autopilot_state["message"] = "已停止连续自动托管（软件重启后默认保持停止，需手动重新开启）"
    _autopilot_wakeup.set()

    if cancel_current and active_rid:
        with _state_lock:
            ev = _cancel_events.get(active_rid)
            if ev:
                ev.set()

    return _ok(_build_autopilot_payload(), msg="已暂停连续自动托管")


@tencent_batch_bp.post("/autopilot/trigger-now")
def autopilot_trigger_now():
    """跳过当前时间槽等待或冷却倒计时，立刻执行下一轮自动发布。"""
    _ensure_autopilot_thread()
    with _autopilot_lock:
        if not _autopilot_state["running"]:
            return _err("请先点击「开启连续自动托管」", 400)
        if _autopilot_state["phase"] == "running_round":
            return _err("当前轮次正在发布中，请稍候", 409)
        _autopilot_state["next_run_at"] = ""
        _autopilot_state["force_next_now"] = True
        _autopilot_state["phase"] = "idle"
        _autopilot_state["message"] = "已手动提前触发，正在立即启动下一轮..."
    _autopilot_wakeup.set()
    return _ok(_build_autopilot_payload(), msg="已立即触发下一轮")
