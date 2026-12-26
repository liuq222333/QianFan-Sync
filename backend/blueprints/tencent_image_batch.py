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
    PLATFORM_SHEET_COLUMNS,
    TencentSheetError,
    build_article_html,
    download_docimg,
    load_sheet_snapshot,
    normalize_sheet_url,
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
DEFAULT_SHEET_URL = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"

# 本次首批打通的 4 个图文/文章平台
SUPPORTED_PLATFORMS: dict[str, dict[str, Any]] = {
    "douyin": {
        "key": "douyin",
        "id": 3,
        "name": "抖音",
        "mode": "image",
        "max_title": 20,
        "max_tags": 5,
    },
    "xiaohongshu": {
        "key": "xiaohongshu",
        "id": 1,
        "name": "小红书",
        "mode": "image",
        "max_title": 20,
        "max_tags": 10,
    },
    "zhihu": {
        "key": "zhihu",
        "id": 14,
        "name": "知乎",
        "mode": "article",
        "max_title": 100,
        "max_tags": 3,
    },
    "baijiahao": {
        "key": "baijiahao",
        "id": 6,
        "name": "百家号",
        "mode": "article",
        "max_title": 64,
        "max_tags": 0,
    },
}

_PLATFORM_ID_TO_KEY = {cfg["id"]: key for key, cfg in SUPPORTED_PLATFORMS.items()}

_state_lock = threading.Lock()
_initialized = False
_cancel_events: dict[str, threading.Event] = {}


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
                dry_run INTEGER NOT NULL DEFAULT 1,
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
        rows = conn.execute(
            f"""
            SELECT u.id, u.type, u.filePath, u.userName, u.status, u.avatar,
                   b.owner_id, o.name AS owner_name, o.color AS owner_color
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
                   NULL AS owner_id, NULL AS owner_name, NULL AS owner_color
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

    owner_rows = conn.execute(
        "SELECT id, name, remark, color FROM account_owners ORDER BY sort_order ASC, id ASC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for o in owner_rows:
        oid = int(o["id"])
        owned = [a for a in all_accs if a.get("owner_id") == oid]
        out.append(
            {
                "id": oid,
                "name": o["name"],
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
    max_title = pcfg["max_title"]
    eff_title = title[:max_title] if title else content.splitlines()[0][:max_title] if content else task["row_code"]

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
            fn = platform_obj.publish_article
            if asyncio.iscoroutinefunction(fn):
                result = asyncio.run(fn(**publish_kwargs))
            else:
                result = fn(**publish_kwargs)
            success = bool(result)
        if not success and not err_msg:
            err_msg = f"{pcfg['name']} 发布返回失败"
    except (Exception, asyncio.CancelledError) as exc:
        logger.error(
            "[tencent_batch] 任务失败 run=%s code=%s platform=%s account=%s: %s",
            task["run_id"],
            task["row_code"],
            pkey,
            task["account_name"],
            exc,
            exc_info=True,
        )
        err_msg = str(exc)
        success = False

    _update_publish_detail_and_batch(
        detail_id,
        "success" if success else "failed",
        error_message=err_msg,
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
    """将待回写的发布账号与已抓到的发布链接批量回写到腾讯文档。"""
    with _connect() as conn:
        _sync_publish_urls_from_details(conn, run_id=run_id)
        if run_id:
            rows = conn.execute(
                """
                SELECT id, row_code, platform, account_name, publish_url, writeback_status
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
                SELECT id, row_code, platform, account_name, publish_url, writeback_status
                FROM tencent_batch_tasks
                WHERE sheet_url = ?
                  AND status = 'success'
                  AND writeback_status IN ('pending_account', 'pending_url', 'failed')
                ORDER BY created_at ASC
                """,
                (sheet_url,),
            ).fetchall()

    if not rows:
        return {"written": 0, "tasks": 0, "message": "暂无需要回写的任务"}

    updates: list[dict[str, Any]] = []
    task_map: dict[str, sqlite3.Row] = {}
    for r in rows:
        task_map[r["id"]] = r
        col_pair = PLATFORM_SHEET_COLUMNS.get(r["platform"])
        if not col_pair:
            continue
        acc_col, url_col = col_pair
        if r["account_name"]:
            updates.append(
                {
                    "task_id": r["id"],
                    "field": "account",
                    "row_code": r["row_code"],
                    "col_header": acc_col,
                    "value": r["account_name"],
                    "append_newline": True,
                }
            )
        if r["publish_url"]:
            updates.append(
                {
                    "task_id": r["id"],
                    "field": "url",
                    "row_code": r["row_code"],
                    "col_header": url_col,
                    "value": r["publish_url"],
                    "append_newline": True,
                }
            )

    if not updates:
        return {"written": 0, "tasks": len(rows), "message": "无可写入的账号或链接字段"}

    res = write_cells_by_code(sheet_url, updates)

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
                # 账号和链接都写了 -> done；仅写了账号还没拿到链接 -> pending_url
                has_url = bool((row["publish_url"] or "").strip())
                new_status = "done" if has_url else "pending_url"
                conn.execute(
                    "UPDATE tencent_batch_tasks SET writeback_status = ?, writeback_error = '' WHERE id = ?",
                    (new_status, tid),
                )
        conn.commit()

    return {
        "written": res.get("written", 0),
        "tasks": len(by_task),
        "results": res.get("results", []),
        "message": f"已完成回写确认 {res.get('written', 0)} 个单元格",
    }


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


def _build_plan_items(
    conn: sqlite3.Connection,
    sheet_url: str,
    rows: list[dict[str, Any]],
    selected_platforms: list[str],
    selected_account_ids: list[int],
    strategy: str = "broadcast",
    skip_published: bool = False,
    max_rows: int = 0,
) -> dict[str, Any]:
    """生成待发布任务矩阵（默认策略 B: broadcast 全量广播；可选策略 A: round_robin 轮询）。"""
    valid_platforms = [p for p in selected_platforms if p in SUPPORTED_PLATFORMS]
    if not valid_platforms:
        raise ValueError("请至少选择一个目标平台")

    all_accounts_by_plat = _list_platform_accounts(conn)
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

    # 读取本地已成功记录用于防重
    done_pairs: set[tuple[str, str, int]] = set()
    done_code_plat: set[tuple[str, str]] = set()
    if skip_published:
        for r in conn.execute(
            """
            SELECT row_code, platform, account_id
            FROM tencent_batch_tasks
            WHERE sheet_url = ? AND status = 'success'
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

    for row in target_rows:
        code = str(row.get("code") or "").strip()
        title = str(row.get("title") or "").strip()
        content = str(row.get("content") or "").strip()
        topics_raw = str(row.get("topics_raw") or "").strip()
        images = row.get("images") or []
        img_urls = [
            (img["url"] if isinstance(img, dict) else str(img))
            for img in images
            if (img.get("url") if isinstance(img, dict) else img)
        ]

        if not content and not img_urls:
            skipped.append({"row_code": code, "reason": "文案和配图均为空"})
            continue

        sheet_pub = row.get("sheet_published") or {}

        for pkey, accs in platform_accounts.items():
            pcfg = SUPPORTED_PLATFORMS[pkey]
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
                if skip_published and (code, pkey, acc["id"]) in done_pairs:
                    skipped.append(
                        {
                            "row_code": code,
                            "platform": pkey,
                            "account_name": acc["name"],
                            "reason": "该账号已发布过此条内容",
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
                        "tags": parse_topics(topics_raw),
                        "images": img_urls,
                        "image_count": len(img_urls),
                        "platform": pkey,
                        "platform_name": pcfg["name"],
                        "publish_mode": pcfg["mode"],
                        "account_id": acc["id"],
                        "account_name": acc["name"],
                        "account_file": acc["filePath"],
                    }
                )

    return {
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
            "active_run_id": active["id"] if active else None,
        }
    )


@tencent_batch_bp.post("/sheet/load")
def load_sheet():
    data = request.get_json(silent=True) or {}
    raw_url = data.get("sheet_url") or ""
    try:
        clean_url, _, _ = normalize_sheet_url(raw_url)
        snap = load_sheet_snapshot(clean_url)
        parsed = parse_content_rows(snap)
    except TencentSheetError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 拉取腾讯文档异常: %s", exc, exc_info=True)
        return _err(f"拉取腾讯文档失败: {exc}", 500)

    with _connect() as conn:
        _save_sheet_url(conn, clean_url)
        _sync_publish_urls_from_details(conn)
        # 附加本地历史发布状态，方便界面标记哪些行已发过
        hist_rows = conn.execute(
            """
            SELECT row_code, platform, account_name, publish_url, writeback_status, finished_at
            FROM tencent_batch_tasks
            WHERE sheet_url = ? AND status = 'success'
            ORDER BY finished_at DESC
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
        if not isinstance(rows, list) or not rows:
            snap = load_sheet_snapshot(clean_url)
            rows = parse_content_rows(snap)["rows"]
        with _connect() as conn:
            plan = _build_plan_items(
                conn=conn,
                sheet_url=clean_url,
                rows=rows,
                selected_platforms=data.get("platforms") or [],
                selected_account_ids=data.get("account_ids") or [],
                strategy=data.get("strategy") or "broadcast",
                skip_published=bool(data.get("skip_published", False)),
                max_rows=int(data.get("max_rows") or 0),
            )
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
            parsed = parse_content_rows(snap)
            rows = parsed["rows"]
            sheet_title = parsed["sheet"]["title"]

        strategy = data.get("strategy") or "broadcast"
        if strategy not in ("broadcast", "round_robin"):
            strategy = "broadcast"
        html_layout = data.get("html_layout") or "interleave"
        if html_layout not in ("interleave", "bottom"):
            html_layout = "interleave"
        dry_run = bool(data.get("dry_run", True))
        auto_writeback = bool(data.get("auto_writeback", True))
        interval_seconds = max(0, min(600, int(data.get("interval_seconds", 5))))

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
                    skip_published=bool(data.get("skip_published", False)),
                    max_rows=int(data.get("max_rows") or 0),
                )
                if not plan["items"]:
                    return _err("没有可执行的发布任务（可能已全部跳过或缺少配图）", 400)

                run_id = str(uuid.uuid4())
                now = datetime.now().isoformat()
                conn.execute(
                    """
                    INSERT INTO tencent_batch_runs
                        (id, sheet_url, sheet_title, strategy, html_layout, dry_run,
                         auto_writeback, interval_seconds, status, total_tasks,
                         skipped_count, message, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, '已入队等待执行', ?)
                    """,
                    (
                        run_id,
                        clean_url,
                        sheet_title,
                        strategy,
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
                             account_file, status, writeback_status, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'none', ?)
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
                            now,
                        ),
                    )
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
    raw_url = request.args.get("sheet_url") or ""
    if not raw_url:
        with _connect() as conn:
            raw_url = _get_saved_sheet_url(conn)
    try:
        res = check_auth(raw_url)
        return _ok(res)
    except TencentSheetError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[tencent_batch] 检测腾讯文档登录态失败: %s", exc, exc_info=True)
        return _err(f"检测腾讯文档登录态失败: {exc}", 500)


@tencent_batch_bp.post("/auth/login")
def auth_login():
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
        try:
            open_login_window(clean_url)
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
