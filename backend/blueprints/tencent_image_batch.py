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
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Blueprint, Response, jsonify, request

from conf import BASE_DIR
from impl.registry import get_platform
from services import publish_executor
from services.article_cover import prepare_article_cover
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
SETTING_OWNER_LAST_XHS_BUCKET_KEY = "tencent_batch_owner_last_xhs_bucket"
DEFAULT_SHEET_URL = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
_DRY_RUN_SENTINEL = "演练模式未实际发布"
_AUTO_WRITEBACK_POLL_SECONDS = 90
_AUTOPILOT_MAX_FAILS_PER_DAY = 2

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
}

_PLATFORM_ID_TO_KEY = {cfg["id"]: key for key, cfg in SUPPORTED_PLATFORMS.items()}

_state_lock = threading.Lock()
_initialized = False
_cancel_events: dict[str, threading.Event] = {}
_auto_wb_started = False
_auto_wb_paused_auth = False
_auto_wb_last_msg = ""

# 连续自动托管（Auto-Pilot）运行时状态：服务重启后默认 running=False，需人工点击启动
_autopilot_lock = threading.Lock()
_autopilot_wakeup = threading.Event()
_autopilot_thread_started = False
_autopilot_state: dict[str, Any] = {
    "running": False,
    "phase": "stopped",
    "next_run_at": "",
    "last_run_id": "",
    "last_row_code": "",
    "last_owner_name": "",
    "last_finished_at": "",
    "message": "已停止（点击「开启连续自动托管」后启动）",
}


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_tables() -> None:
    """幂等创建腾讯文档批量图文发布所需的轻量 SQLite 账本表。"""
    with _connect() as conn:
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
                finished_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tencent_batch_tasks (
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
        # 存量库平滑迁移
        for tbl, col_sql in (
            ("tencent_batch_runs", "dispatch_mode TEXT NOT NULL DEFAULT 'auto_fifo'"),
            ("tencent_batch_tasks", "owner_id INTEGER"),
            ("tencent_batch_tasks", "owner_name TEXT DEFAULT ''"),
            ("tencent_batch_tasks", "owner_type TEXT DEFAULT ''"),
            ("tencent_batch_tasks", "content_category TEXT DEFAULT ''"),
            ("tencent_batch_tasks", "assign_source TEXT DEFAULT ''"),
        ):
            try:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_sql}")
            except sqlite3.OperationalError:
                pass
        conn.commit()


def _recover_interrupted_runs() -> None:
    """服务重启后将中断的 queued/running 批次标记为 failed，防止锁死新批次。"""
    now = datetime.now().isoformat()
    with _connect() as conn:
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


def _read_setting_json(conn: sqlite3.Connection, key: str, default: Any) -> Any:
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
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

    saved_p = _read_setting_json(conn, SETTING_FIFO_PERSONAL_KEY, [])
    saved_e = _read_setting_json(conn, SETTING_FIFO_ENTERPRISE_KEY, [])
    return {
        "personal": _align(saved_p, personal_ids),
        "enterprise": _align(saved_e, enterprise_ids),
    }


def _save_fifo_queues(conn: sqlite3.Connection, queues: dict[str, list[int]]) -> None:
    _write_setting_json(conn, SETTING_FIFO_PERSONAL_KEY, queues.get("personal") or [])
    _write_setting_json(conn, SETTING_FIFO_ENTERPRISE_KEY, queues.get("enterprise") or [])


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


def _load_owner_last_xhs_bucket(conn: sqlite3.Connection) -> dict[int, str]:
    """读取各归属人上一轮领取的内容桶（'ok' | 'blocked'），用于跨批次双池轮转。"""
    raw = _read_setting_json(conn, SETTING_OWNER_LAST_XHS_BUCKET_KEY, {})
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
    _write_setting_json(conn, SETTING_OWNER_LAST_XHS_BUCKET_KEY, clean)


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
    return f"内容含外站推广词（{preview}），小红书禁发"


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
    has_owner_tables = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_owner_bindings'"
        ).fetchone()
    )
    if has_owner_tables:
        owner_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(account_owners)").fetchall()
        }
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
            LEFT JOIN account_owner_bindings b ON b.account_id = u.id
            LEFT JOIN account_owners o ON o.id = b.owner_id
            WHERE u.type IN ({placeholders})
            ORDER BY u.status DESC, u.id ASC
            """,
            pids,
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT id, type, filePath, userName, status, avatar,
                   NULL AS owner_id, NULL AS owner_name, '' AS owner_type, NULL AS owner_color
            FROM user_info
            WHERE type IN ({placeholders})
            ORDER BY status DESC, id ASC
            """,
            pids,
        ).fetchall()

    for r in rows:
        pkey = _PLATFORM_ID_TO_KEY.get(int(r["type"]))
        if not pkey:
            continue
        grouped[pkey].append(
            {
                "id": int(r["id"]),
                "platform": pkey,
                "platform_id": int(r["type"]),
                "platform_name": SUPPORTED_PLATFORMS[pkey]["name"],
                "name": (r["userName"] or Path(r["filePath"] or "").stem).strip(),
                "filePath": r["filePath"] or "",
                "status": int(r["status"] or 0),
                "valid": int(r["status"] or 0) == 1,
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
    has_table = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_owners'"
        ).fetchone()
    )
    all_accs = [a for accs in accounts_by_platform.values() for a in accs]
    unbound_count = sum(1 for a in all_accs if a.get("owner_id") is None)
    if not has_table:
        return [], unbound_count

    owner_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(account_owners)").fetchall()
    }
    owner_type_expr = (
        "COALESCE(NULLIF(owner_type, ''), 'personal')"
        if "owner_type" in owner_cols
        else "'personal'"
    )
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
                "valid_count": sum(1 for a in owned if a.get("valid")),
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

    # 2) 写入 publish_batches + publish_details（接入发布历史和 work_stats_sync 回链）
    platform_label = pcfg["name"] if work_type == "image" else pkey
    with _connect() as conn:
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
            if local_paths:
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
    """将对接销售、发布日期、各平台发布账号与发布链接批量回写到腾讯文档。"""
    global _auto_wb_paused_auth, _auto_wb_last_msg

    with _connect() as conn:
        _sync_publish_urls_from_details(conn, run_id=run_id)
        if run_id:
            rows = conn.execute(
                """
                SELECT id, row_code, platform, account_id, account_name,
                       owner_name, publish_url, writeback_status, finished_at
                FROM tencent_batch_tasks
                WHERE run_id = ?
                  AND status = 'success'
                  AND writeback_status IN ('pending_account', 'pending_url', 'failed')
                ORDER BY created_at ASC
                """,
                (run_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT t.id, t.row_code, t.platform, t.account_id, t.account_name,
                       t.owner_name, t.publish_url, t.writeback_status, t.finished_at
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

        # 兜底：若存量旧任务 owner_name 为空，实时从 account_owner_bindings 补齐
        acc_owner_map: dict[int, str] = {}
        has_owner_tbl = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_owner_bindings'"
            ).fetchone()
        )
        if has_owner_tbl:
            for br in conn.execute(
                """
                SELECT b.account_id, o.name AS owner_name
                FROM account_owner_bindings b
                JOIN account_owners o ON o.id = b.owner_id
                """
            ).fetchall():
                acc_owner_map[int(br["account_id"])] = br["owner_name"] or ""

    if not rows:
        return {"written": 0, "tasks": 0, "message": "暂无需要回写的任务"}

    today_str = datetime.now().strftime("%Y-%m-%d")
    updates: list[dict[str, Any]] = []
    task_map: dict[str, sqlite3.Row] = {}
    for r in rows:
        task_map[r["id"]] = r
        owner_name = (r["owner_name"] or acc_owner_map.get(int(r["account_id"]), "")).strip()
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

    with _connect() as conn:
        for tid, items in by_task.items():
            row = task_map[tid]
            errs = [it["error"] for it in items if not it.get("ok") and it.get("error")]
            if errs:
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

    msg = f"已完成回写确认 {res.get('written', 0)} 个单元格"
    _auto_wb_last_msg = f"{datetime.now().strftime('%H:%M:%S')} {msg}"
    return {
        "written": res.get("written", 0),
        "tasks": len(by_task),
        "results": res.get("results", []),
        "message": msg,
    }


def _auto_writeback_tick() -> None:
    """单次自动补写巡检：将已抓到新链接或尚未完成首轮回写的正式任务补写进腾讯文档。"""
    global _auto_wb_paused_auth, _auto_wb_last_msg
    if _auto_wb_paused_auth:
        return
    with _connect() as conn:
        _sync_publish_urls_from_details(conn)
        # 找出需要立刻回写的 sheet_url：
        # 1) writeback_status='pending_account'（首次账号/日期/销售还没写）
        # 2) writeback_status='pending_url' 且 publish_url 已由 work_stats_sync 抓回
        pending_sheets = [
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
        except Exception as exc:
            logger.warning("[tencent_batch] 后台自动补写异常: %s", exc)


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
# 连续自动托管调度器（Auto-Pilot：每日单账号上限 + 同人平台间隔 + 不同人轮次间隔）
# ---------------------------------------------------------------------------

def _default_autopilot_config(sheet_url: str = "") -> dict[str, Any]:
    return {
        "sheet_url": sheet_url or DEFAULT_SHEET_URL,
        "platforms": list(SUPPORTED_PLATFORMS.keys()),
        "daily_limit": 2,
        "same_owner_interval_min": 1,
        "between_owners_interval_min": 60,
        "idle_poll_interval_min": 10,
        "html_layout": "interleave",
        "dry_run": False,
        "auto_writeback": True,
    }


def _normalize_autopilot_config(raw: dict[str, Any] | None, fallback_url: str = "") -> dict[str, Any]:
    base = _default_autopilot_config(fallback_url)
    if not isinstance(raw, dict):
        return base
    sheet_url = str(raw.get("sheet_url") or base["sheet_url"]).strip()
    plats = [p for p in (raw.get("platforms") or base["platforms"]) if p in SUPPORTED_PLATFORMS]
    if not plats:
        plats = list(SUPPORTED_PLATFORMS.keys())
    daily_limit = max(1, min(50, int(raw.get("daily_limit", base["daily_limit"]))))
    same_min = max(0, min(120, int(raw.get("same_owner_interval_min", base["same_owner_interval_min"]))))
    between_min = max(1, min(1440, int(raw.get("between_owners_interval_min", base["between_owners_interval_min"]))))
    idle_min = max(1, min(240, int(raw.get("idle_poll_interval_min", base["idle_poll_interval_min"]))))
    html_layout = raw.get("html_layout") if raw.get("html_layout") in ("interleave", "bottom") else "interleave"
    return {
        "sheet_url": sheet_url,
        "platforms": plats,
        "daily_limit": daily_limit,
        "same_owner_interval_min": same_min,
        "between_owners_interval_min": between_min,
        "idle_poll_interval_min": idle_min,
        "html_layout": html_layout,
        "dry_run": bool(raw.get("dry_run", False)),
        "auto_writeback": bool(raw.get("auto_writeback", True)),
    }


def _load_autopilot_config(conn: sqlite3.Connection) -> dict[str, Any]:
    fallback_url = _get_saved_sheet_url(conn)
    saved = _read_setting_json(conn, SETTING_AUTOPILOT_CFG_KEY, None)
    return _normalize_autopilot_config(saved, fallback_url=fallback_url)


def _save_autopilot_config(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    norm = _normalize_autopilot_config(cfg, fallback_url=_get_saved_sheet_url(conn))
    _write_setting_json(conn, SETTING_AUTOPILOT_CFG_KEY, norm)
    return norm


def _get_today_account_usage(conn: sqlite3.Connection, today_str: str | None = None) -> tuple[dict[int, int], dict[tuple[str, str, int], int]]:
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
          AND substr(COALESCE(t.finished_at, t.created_at), 1, 10) = ?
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
          AND substr(COALESCE(t.finished_at, t.created_at), 1, 10) = ?
        GROUP BY t.row_code, t.platform, t.account_id
        """,
        (day,),
    ).fetchall():
        fails_by_triple[(r["row_code"], r["platform"], int(r["account_id"]))] = int(r["cnt"] or 0)

    return succ_by_acc, fails_by_triple


def _build_today_quota_view(
    conn: sqlite3.Connection,
    daily_limit: int,
    today_str: str | None = None,
) -> list[dict[str, Any]]:
    """生成前端配额看板：按归属人展示其各平台账号今日已发数 / 上限。"""
    accounts_by_plat = _list_platform_accounts(conn)
    owners, _ = _list_owners_summary(conn, accounts_by_plat)
    succ_by_acc, _ = _get_today_account_usage(conn, today_str=today_str)

    all_accs = [a for accs in accounts_by_plat.values() for a in accs]
    out: list[dict[str, Any]] = []
    for o in owners:
        oid = o["id"]
        owned = [a for a in all_accs if a.get("owner_id") == oid]
        acc_views = []
        for a in owned:
            used = succ_by_acc.get(a["id"], 0)
            acc_views.append(
                {
                    "account_id": a["id"],
                    "platform": a["platform"],
                    "platform_name": a["platform_name"],
                    "account_name": a["name"],
                    "valid": a["valid"],
                    "used": used,
                    "limit": daily_limit,
                    "remaining": max(0, daily_limit - used),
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
) -> dict[str, Any]:
    """按每日单账号上限 + 软广/硬广双 FIFO 队列，选出下一轮要发的 1 条内容与 1 位归属人。

    返回:
        {
            "found": bool,
            "reason": "ok" | "quota_full" | "no_content",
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

    daily_limit = max(1, int(cfg.get("daily_limit") or 2))
    all_accounts_by_plat = _list_platform_accounts(conn)
    owners, _ = _list_owners_summary(conn, all_accounts_by_plat)
    owner_by_id = {o["id"]: o for o in owners}
    owner_by_name = {o["name"].strip(): o for o in owners if o.get("name")}
    succ_by_acc, fails_by_triple = _get_today_account_usage(conn, today_str=today_str)

    # 索引：owner_id -> platform -> [valid accounts]
    owner_plat_accs: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for pkey in valid_platforms:
        for acc in all_accounts_by_plat.get(pkey, []):
            oid = acc.get("owner_id")
            if oid is not None and acc.get("valid"):
                owner_plat_accs.setdefault(int(oid), {}).setdefault(pkey, []).append(acc)

    queues = _load_fifo_queues(conn, owners)
    work_queues = {
        "personal": list(queues["personal"]),
        "enterprise": list(queues["enterprise"]),
    }
    xhs_keywords = _get_xhs_block_keywords(conn)
    owner_last_bucket = _load_owner_last_xhs_bucket(conn)

    # 本地正式发布已成功记录（用于仅补未发布平台）
    done_code_plat: set[tuple[str, str]] = set()
    for r in conn.execute(
        """
        SELECT t.row_code, t.platform
        FROM tencent_batch_tasks t
        JOIN tencent_batch_runs r ON r.id = t.run_id
        WHERE t.sheet_url = ? AND t.status = 'success' AND r.dry_run = 0
        """,
        (sheet_url,),
    ).fetchall():
        done_code_plat.add((r["row_code"], r["platform"]))

    def _eligible_accounts(oid: int, code: str, needed_plats: list[str]) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
        """返回 (可用(platform, account)列表, 是否因今日配额已满被拦截)。"""
        plat_map = owner_plat_accs.get(oid, {})
        picked: list[tuple[str, dict[str, Any]]] = []
        blocked_by_quota = False
        for pkey in needed_plats:
            for acc in plat_map.get(pkey, []):
                used = succ_by_acc.get(acc["id"], 0)
                if used >= daily_limit:
                    blocked_by_quota = True
                    continue
                if fails_by_triple.get((code, pkey, acc["id"]), 0) >= _AUTOPILOT_MAX_FAILS_PER_DAY:
                    continue
                picked.append((pkey, acc))
        return picked, blocked_by_quota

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

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=xhs_keywords,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"

        sheet_pub = row.get("sheet_published") or {}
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

    # 1) 优先处理表格已明确指定「对接销售」的待发内容（强行提队首，完成后移队尾）
    for cand in designated_cands:
        matched = owner_by_name.get(cand["sales_owner"])
        if not matched:
            continue
        matched_type = matched.get("owner_type") or "personal"
        if cand["req_type"] and matched_type != cand["req_type"]:
            continue
        pairs, q_blocked = _eligible_accounts(matched["id"], cand["code"], cand["needed_platforms"])
        if q_blocked and not pairs:
            any_blocked_by_quota = True
        if not pairs:
            continue
        _promote_then_tail(matched_type, matched["id"])
        owner_last_bucket[matched["id"]] = cand["xhs_bucket"]
        return _build_round_result(cand, matched, pairs, "sheet_owner")

    # 2) 未指定销售的待发内容：按 FIFO 人员顺序 + 双内容池（小红书可发 / 禁小红书）均衡取稿
    for req_type in category_order:
        for oid in list(work_queues.get(req_type) or []):
            owner_obj = owner_by_id.get(oid)
            if not owner_obj:
                continue
            plat_map = owner_plat_accs.get(oid, {})
            xhs_accs = plat_map.get("xiaohongshu") or []
            has_xhs_cap = ("xiaohongshu" in valid_platforms) and any(
                succ_by_acc.get(a["id"], 0) < daily_limit for a in xhs_accs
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
                    pairs, q_blocked = _eligible_accounts(oid, cand["code"], cand["needed_platforms"])
                    if q_blocked and not pairs:
                        any_blocked_by_quota = True
                    if pairs:
                        _promote_then_tail(req_type, oid)
                        owner_last_bucket[oid] = cand["xhs_bucket"]
                        return _build_round_result(cand, owner_obj, pairs, f"fifo_{req_type}")

    if any_blocked_by_quota:
        return {
            "found": False,
            "reason": "quota_full",
            "message": f"所有待发内容对应的可用账号今日均已达上限（{daily_limit} 条/天），等待次日配额刷新",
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


def _autopilot_loop() -> None:
    """连续自动托管主循环：事件唤醒 + 轮次冷却 + 实时拉表 + 单轮串行执行。"""
    while True:
        with _autopilot_lock:
            is_running = bool(_autopilot_state["running"])
            next_at_str = _autopilot_state["next_run_at"]

        if not is_running:
            _autopilot_wakeup.wait(timeout=30)
            _autopilot_wakeup.clear()
            continue

        # 检查是否仍在冷却倒计时中
        if next_at_str:
            try:
                wait_sec = (datetime.fromisoformat(next_at_str) - datetime.now()).total_seconds()
            except ValueError:
                wait_sec = 0
            if wait_sec > 0.5:
                _autopilot_wakeup.wait(timeout=min(wait_sec, 15))
                _autopilot_wakeup.clear()
                continue

        # 1) 检查是否已有手动/自动批次在运行，避免并发冲突
        with _connect() as conn:
            busy = conn.execute(
                "SELECT id FROM tencent_batch_runs WHERE status IN ('queued', 'running') LIMIT 1"
            ).fetchone()
            cfg = _load_autopilot_config(conn)

        if busy:
            with _autopilot_lock:
                _autopilot_state["phase"] = "waiting_manual"
                _autopilot_state["message"] = "检测到有其他批量任务正在执行，等待其完成后继续..."
            _autopilot_wakeup.wait(timeout=10)
            _autopilot_wakeup.clear()
            continue

        # 2) 实时拉取最新腾讯文档并挑选下一轮 1 行内容 + 1 位归属人
        try:
            clean_url, _, _ = normalize_sheet_url(cfg["sheet_url"])
            snap = load_sheet_snapshot(clean_url)
            with _connect() as conn:
                xhs_keywords = _get_xhs_block_keywords(conn)
                parsed = parse_content_rows(snap, xhs_block_keywords=xhs_keywords)
                picked = _pick_next_autopilot_round(
                    conn=conn,
                    sheet_url=clean_url,
                    rows=parsed["rows"],
                    cfg=cfg,
                )
        except Exception as exc:
            logger.warning("[tencent_batch][autopilot] 拉表或选稿异常: %s", exc)
            idle_min = max(1, int(cfg.get("idle_poll_interval_min") or 10))
            next_ts = datetime.fromtimestamp(time.time() + idle_min * 60).isoformat(timespec="seconds")
            with _autopilot_lock:
                if _autopilot_state["running"]:
                    _autopilot_state["phase"] = "error"
                    _autopilot_state["next_run_at"] = next_ts
                    _autopilot_state["message"] = f"拉表异常：{exc}（{idle_min} 分钟后自动重试）"
            continue

        if not picked.get("found"):
            idle_min = max(1, int(cfg.get("idle_poll_interval_min") or 10))
            next_ts = datetime.fromtimestamp(time.time() + idle_min * 60).isoformat(timespec="seconds")
            with _autopilot_lock:
                if _autopilot_state["running"]:
                    _autopilot_state["phase"] = picked.get("reason") or "no_content"
                    _autopilot_state["next_run_at"] = next_ts
                    _autopilot_state["message"] = picked.get("message") or "暂无待发任务"
            continue

        # 3) 创建单轮批次（同人各平台间隔 = same_owner_interval_min * 60 秒）并串行执行
        run_id = str(uuid.uuid4())
        now_iso = datetime.now().isoformat()
        dry_run = bool(cfg.get("dry_run", False))
        auto_wb = bool(cfg.get("auto_writeback", True))
        same_owner_sec = max(0, int(cfg.get("same_owner_interval_min", 1)) * 60)

        with _state_lock:
            with _connect() as conn:
                if conn.execute("SELECT 1 FROM tencent_batch_runs WHERE status IN ('queued', 'running') LIMIT 1").fetchone():
                    continue
                conn.execute(
                    """
                    INSERT INTO tencent_batch_runs
                        (id, sheet_url, sheet_title, dispatch_mode, strategy, html_layout, dry_run,
                         auto_writeback, interval_seconds, status, total_tasks,
                         skipped_count, message, created_at)
                    VALUES (?, ?, ?, 'auto_fifo', 'autopilot', ?, ?, ?, ?, 'queued', ?, 0, ?, ?)
                    """,
                    (
                        run_id,
                        clean_url,
                        parsed["sheet"]["title"],
                        cfg.get("html_layout") or "interleave",
                        1 if dry_run else 0,
                        1 if auto_wb else 0,
                        same_owner_sec,
                        len(picked["items"]),
                        f"自动托管：{picked['row_code']} → {picked['owner_name']}",
                        now_iso,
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
                if not dry_run and picked.get("next_queue_ids"):
                    _save_fifo_queues(conn, picked["next_queue_ids"])
                if not dry_run and picked.get("next_owner_last_bucket"):
                    _save_owner_last_xhs_bucket(conn, picked["next_owner_last_bucket"])
                _save_sheet_url(conn, clean_url)
                conn.commit()

        with _autopilot_lock:
            _autopilot_state["phase"] = "running_round"
            _autopilot_state["last_run_id"] = run_id
            _autopilot_state["last_row_code"] = picked["row_code"]
            _autopilot_state["last_owner_name"] = picked["owner_name"]
            _autopilot_state["next_run_at"] = ""
            _autopilot_state["message"] = f"正在自动发布 {picked['row_code']}（{picked['owner_name']}，{len(picked['items'])} 个平台，平台间隔 {cfg['same_owner_interval_min']} 分钟）"

        _enqueue_run(run_id)
        _autopilot_wait_run_finish(run_id)

        # 4) 本轮执行完毕 -> 进入「不同人 / 下一轮」冷却倒计时（默认 60 分钟）
        between_min = max(1, int(cfg.get("between_owners_interval_min") or 60))
        finished_iso = datetime.now().isoformat(timespec="seconds")
        next_ts = datetime.fromtimestamp(time.time() + between_min * 60).isoformat(timespec="seconds")
        with _autopilot_lock:
            _autopilot_state["last_finished_at"] = finished_iso
            if _autopilot_state["running"]:
                _autopilot_state["phase"] = "cooling"
                _autopilot_state["next_run_at"] = next_ts
                _autopilot_state["message"] = (
                    f"已完成 {picked['row_code']}（{picked['owner_name']}），"
                    f"冷却 {between_min} 分钟后自动进入下一轮"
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
        tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tencent_batch_tasks WHERE run_id = ? AND status = 'pending' ORDER BY rowid ASC",
                (run_id,),
            ).fetchall()
        ]
        conn.commit()

    dry_run = bool(run_cfg["dry_run"])
    html_layout = run_cfg["html_layout"] or "interleave"
    interval_sec = max(0, int(run_cfg.get("interval_seconds") or 0))
    auto_writeback = bool(run_cfg.get("auto_writeback", 1))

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
                conn.execute(
                    "UPDATE tencent_batch_runs SET status = 'cancelled', message = '已取消', finished_at = ? WHERE id = ?",
                    (datetime.now().isoformat(), run_id),
                )
                conn.commit()
            return

        start_ts = datetime.now().isoformat()
        with _connect() as conn:
            conn.execute(
                "UPDATE tencent_batch_tasks SET status = 'running', started_at = ?, error_message = '' WHERE id = ?",
                (start_ts, task["id"]),
            )
            conn.commit()

        ok, err_msg, batch_id, detail_id = _execute_single_task(
            task=task,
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

        if idx < len(tasks) - 1 and interval_sec > 0:
            cancel_event.wait(timeout=interval_sec)

    # 批次收尾：如开启自动回写且非演练模式，尝试把已成功的发布账号写回腾讯文档
    final_msg = "批次执行完成"
    if auto_writeback and not dry_run:
        try:
            wb_res = _perform_writeback(run_cfg["sheet_url"], run_id=run_id)
            final_msg = f"批次执行完成；{wb_res.get('message', '')}"
        except Exception as exc:
            logger.warning("[tencent_batch] 批次结束自动回写未完成（可稍后手动重试）: %s", exc)
            final_msg = f"批次执行完成（回写待处理：{exc}）"

    with _connect() as conn:
        counts = _refresh_run_counters(conn, run_id)
        final_status = "done" if counts["failed"] < counts["total"] or counts["total"] == 0 else "failed"
        conn.execute(
            "UPDATE tencent_batch_runs SET status = ?, message = ?, finished_at = ? WHERE id = ?",
            (final_status, final_msg, datetime.now().isoformat(), run_id),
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


def _build_auto_fifo_plan(
    conn: sqlite3.Connection,
    sheet_url: str,
    rows: list[dict[str, Any]],
    valid_platforms: list[str],
    all_accounts_by_plat: dict[str, list[dict[str, Any]]],
    skip_published: bool = True,
    max_rows: int = 0,
    allowed_owner_ids: list[int] | None = None,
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

    # 按 owner_id -> platform -> [valid accounts] 建索引
    owner_plat_accs: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for pkey in valid_platforms:
        for acc in all_accounts_by_plat.get(pkey, []):
            oid = acc.get("owner_id")
            if oid is not None and acc.get("valid"):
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

    # 本地正式发布已成功记录（排除 dry_run=1 演练记录）
    done_code_plat: set[tuple[str, str]] = set()
    if skip_published:
        for r in conn.execute(
            """
            SELECT t.row_code, t.platform
            FROM tencent_batch_tasks t
            JOIN tencent_batch_runs r ON r.id = t.run_id
            WHERE t.sheet_url = ? AND t.status = 'success' AND r.dry_run = 0
            """,
            (sheet_url,),
        ).fetchall():
            done_code_plat.add((r["row_code"], r["platform"]))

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
                skipped.append(
                    {
                        "row_code": cand["code"],
                        "platform": pkey,
                        "reason": f"「{chosen_owner['name']}」暂无可用的{pcfg['name']}有效账号",
                    }
                )
                continue
            for acc in accs:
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

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=xhs_keywords,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"
        sheet_pub = row.get("sheet_published") or {}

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
        )

    selected_id_set = {int(aid) for aid in (selected_account_ids or [])}

    platform_accounts: dict[str, list[dict[str, Any]]] = {}
    for pkey in valid_platforms:
        accs = all_accounts_by_plat.get(pkey, [])
        if selected_id_set:
            chosen = [a for a in accs if a["id"] in selected_id_set]
        else:
            # 未显式传账号时，自动选中所选平台下所有已登录有效账号
            chosen = [a for a in accs if a["valid"]]
        if chosen:
            platform_accounts[pkey] = chosen

    if not platform_accounts:
        raise ValueError("所选平台没有可用的已登录账号，请先在账号管理中登录")

    # 读取本地已「正式发布」成功记录用于防重（排除 dry_run=1 演练记录）
    done_pairs: set[tuple[str, str, int]] = set()
    done_code_plat: set[tuple[str, str]] = set()
    if skip_published:
        for r in conn.execute(
            """
            SELECT t.row_code, t.platform, t.account_id
            FROM tencent_batch_tasks t
            JOIN tencent_batch_runs r ON r.id = t.run_id
            WHERE t.sheet_url = ? AND t.status = 'success' AND r.dry_run = 0
            """,
            (sheet_url,),
        ).fetchall():
            done_pairs.add((r["row_code"], r["platform"], int(r["account_id"])))
            done_code_plat.add((r["row_code"], r["platform"]))

    target_rows = list(rows)
    if max_rows and max_rows > 0:
        target_rows = target_rows[: int(max_rows)]

    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rr_cursor: dict[str, int] = {p: 0 for p in platform_accounts}
    xhs_keywords = _get_xhs_block_keywords(conn)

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

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=xhs_keywords,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"
        sheet_pub = row.get("sheet_published") or {}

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
        active = conn.execute(
            "SELECT id, status FROM tencent_batch_runs WHERE status IN ('queued', 'running') ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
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
            "auto_writeback_daemon": {
                "enabled": True,
                "interval_seconds": _AUTO_WRITEBACK_POLL_SECONDS,
                "paused_auth": _auto_wb_paused_auth,
                "last_message": _auto_wb_last_msg,
            },
            "active_run_id": active["id"] if active else None,
        }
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


@tencent_batch_bp.post("/sheet/load")
def load_sheet():
    data = request.get_json(silent=True) or {}
    raw_url = data.get("sheet_url") or ""
    try:
        clean_url, _, _ = normalize_sheet_url(raw_url)
        snap = load_sheet_snapshot(clean_url)
    except TencentSheetError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 拉取腾讯文档异常: %s", exc, exc_info=True)
        return _err(f"拉取腾讯文档失败: {exc}", 500)

    with _connect() as conn:
        xhs_keywords = _get_xhs_block_keywords(conn)
        try:
            parsed = parse_content_rows(snap, xhs_block_keywords=xhs_keywords)
        except TencentSheetError as exc:
            return _err(str(exc), 400)
        _save_sheet_url(conn, clean_url)
        _sync_publish_urls_from_details(conn)
        # 附加本地历史「正式发布」成功状态（排除 dry_run=1 演练记录）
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
                running = conn.execute(
                    "SELECT id FROM tencent_batch_runs WHERE status IN ('queued', 'running') LIMIT 1"
                ).fetchone()
                if running:
                    return _err("已有批量图文任务正在执行，请等待完成或先取消", 409)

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
                )
                if not plan["items"]:
                    reason_hint = ""
                    if plan.get("skipped"):
                        reason_hint = f"（例如：{plan['skipped'][0].get('reason', '')}）"
                    return _err(f"没有可执行的发布任务{reason_hint}", 400)

                run_id = str(uuid.uuid4())
                now = datetime.now().isoformat()
                conn.execute(
                    """
                    INSERT INTO tencent_batch_runs
                        (id, sheet_url, sheet_title, dispatch_mode, strategy, html_layout, dry_run,
                         auto_writeback, interval_seconds, status, total_tasks,
                         skipped_count, message, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, '已入队等待执行', ?)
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
                    ),
                )
                for item in plan["items"]:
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


@tencent_batch_bp.get("/runs")
def list_runs():
    with _connect() as conn:
        _sync_publish_urls_from_details(conn)
        rows = conn.execute(
            "SELECT * FROM tencent_batch_runs ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
    return _ok([dict(r) for r in rows])


@tencent_batch_bp.get("/runs/<run_id>")
def get_run_detail(run_id: str):
    with _connect() as conn:
        _sync_publish_urls_from_details(conn, run_id=run_id)
        run_row = conn.execute(
            "SELECT * FROM tencent_batch_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if not run_row:
            return _err("批次不存在", 404)
        tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tencent_batch_tasks WHERE run_id = ? ORDER BY rowid ASC",
                (run_id,),
            ).fetchall()
        ]
    for t in tasks:
        t["platform_name"] = SUPPORTED_PLATFORMS.get(t["platform"], {}).get("name", t["platform"])
        try:
            t["image_count"] = len(json.loads(t.get("images_json") or "[]"))
        except Exception:
            t["image_count"] = 0
    return _ok({"run": dict(run_row), "tasks": tasks})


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
            running = conn.execute(
                "SELECT id FROM tencent_batch_runs WHERE status IN ('queued', 'running') LIMIT 1"
            ).fetchone()
            if running:
                return _err("已有批量图文任务正在执行，请稍后再重试", 409)

            run_row = conn.execute(
                "SELECT * FROM tencent_batch_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not run_row:
                return _err("批次不存在", 404)

            changed = conn.execute(
                """
                UPDATE tencent_batch_tasks
                SET status = 'pending', error_message = '', started_at = '', finished_at = ''
                WHERE run_id = ? AND status IN ('failed', 'cancelled')
                """,
                (run_id,),
            ).rowcount
            if changed == 0:
                return _err("该批次没有需要重试的失败或取消任务", 400)

            conn.execute(
                "UPDATE tencent_batch_runs SET status = 'queued', message = '重试任务已入队', finished_at = '' WHERE id = ?",
                (run_id,),
            )
            _refresh_run_counters(conn, run_id)
            conn.commit()

    _enqueue_run(run_id)
    return _ok({"run_id": run_id, "retried": changed}, msg=f"已重新入队 {changed} 条任务")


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

    if run_id and not raw_url:
        with _connect() as conn:
            r = conn.execute(
                "SELECT sheet_url FROM tencent_batch_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if r:
                raw_url = r["sheet_url"]
    if not raw_url:
        with _connect() as conn:
            raw_url = _get_saved_sheet_url(conn)

    try:
        clean_url, _, _ = normalize_sheet_url(raw_url)
        if trigger_sync:
            try:
                from services import work_stats_sync
                work_stats_sync.trigger_sync()
                time.sleep(1)
            except Exception as exc:
                logger.warning("[tencent_batch] 触发回链同步失败(继续回写已有数据): %s", exc)

        # 允许用户把演练或已 done 但新拿到 publish_url 的任务也纳入回写检查
        if run_id and data.get("include_all_success"):
            with _connect() as conn:
                _sync_publish_urls_from_details(conn, run_id=run_id)
                conn.execute(
                    """
                    UPDATE tencent_batch_tasks
                    SET writeback_status = CASE
                        WHEN COALESCE(publish_url, '') != '' THEN 'pending_url'
                        ELSE 'pending_account'
                    END
                    WHERE run_id = ? AND status = 'success'
                    """,
                    (run_id,),
                )
                conn.commit()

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

def _build_autopilot_payload() -> dict[str, Any]:
    with _connect() as conn:
        cfg = _load_autopilot_config(conn)
        quota = _build_today_quota_view(conn, daily_limit=cfg["daily_limit"])
    with _autopilot_lock:
        state = dict(_autopilot_state)
    return {
        "config": cfg,
        "state": state,
        "today_quota": quota,
        "auto_writeback_daemon": {
            "enabled": True,
            "interval_seconds": _AUTO_WRITEBACK_POLL_SECONDS,
            "paused_auth": _auto_wb_paused_auth,
            "last_message": _auto_wb_last_msg,
        },
    }


@tencent_batch_bp.get("/autopilot/status")
def autopilot_status():
    return _ok(_build_autopilot_payload())


@tencent_batch_bp.put("/autopilot/config")
def autopilot_save_config():
    data = request.get_json(silent=True) or {}
    try:
        if data.get("sheet_url"):
            normalize_sheet_url(data["sheet_url"])
        with _connect() as conn:
            cfg = _save_autopilot_config(conn, data)
            if cfg.get("sheet_url"):
                _save_sheet_url(conn, cfg["sheet_url"])
            conn.commit()
        return _ok(_build_autopilot_payload(), msg="连续托管配置已保存")
    except (TencentSheetError, ValueError) as exc:
        return _err(str(exc), 400)


@tencent_batch_bp.post("/autopilot/start")
def autopilot_start():
    data = request.get_json(silent=True) or {}
    try:
        with _connect() as conn:
            merged = {**_load_autopilot_config(conn), **data}
            clean_url, _, _ = normalize_sheet_url(merged.get("sheet_url") or "")
            merged["sheet_url"] = clean_url
            cfg = _save_autopilot_config(conn, merged)
            _save_sheet_url(conn, clean_url)
            conn.commit()
    except (TencentSheetError, ValueError) as exc:
        return _err(str(exc), 400)

    _ensure_autopilot_thread()
    with _autopilot_lock:
        _autopilot_state["running"] = True
        _autopilot_state["phase"] = "idle"
        _autopilot_state["next_run_at"] = ""
        _autopilot_state["message"] = (
            f"连续自动托管已开启（上限 {cfg['daily_limit']} 条/号/天，"
            f"同人间隔 {cfg['same_owner_interval_min']} 分钟，"
            f"不同人间隔 {cfg['between_owners_interval_min']} 分钟），即将开始首轮巡检..."
        )
    _autopilot_wakeup.set()
    return _ok(_build_autopilot_payload(), msg="连续自动托管已启动")


@tencent_batch_bp.post("/autopilot/stop")
def autopilot_stop():
    data = request.get_json(silent=True) or {}
    cancel_current = bool(data.get("cancel_current", False))
    active_rid = ""
    with _autopilot_lock:
        _autopilot_state["running"] = False
        _autopilot_state["phase"] = "stopped"
        _autopilot_state["next_run_at"] = ""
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
    """跳过当前冷却倒计时，立刻执行下一轮自动发布。"""
    _ensure_autopilot_thread()
    with _autopilot_lock:
        if not _autopilot_state["running"]:
            return _err("请先点击「开启连续自动托管」", 400)
        if _autopilot_state["phase"] == "running_round":
            return _err("当前轮次正在发布中，请稍候", 409)
        _autopilot_state["next_run_at"] = ""
        _autopilot_state["phase"] = "idle"
        _autopilot_state["message"] = "已手动跳过冷却，正在立即启动下一轮..."
    _autopilot_wakeup.set()
    return _ok(_build_autopilot_payload(), msg="已立即触发下一轮")
