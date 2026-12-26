# -*- coding: utf-8 -*-
"""腾讯文档 L3 精简版回写服务（独立持久化 Edge 会话 + 文本单元格批量写入）。

设计原则：
- 使用独立 Edge Profile 目录（data/tencent_edge_profile），避免与日常办公浏览器抢锁
- 仅写入纯文本单元格（window.SpreadsheetApp.behaviorApi.cellApi.setRangeValue），
  不触碰易失效的附件上传混淆方法
- 写前先用 L1 匿名接口动态定位 row_code 对应最新行号与表头列号，防止行漂移写错行
- 支持按换行合并去重（适配策略 B 一行多账号/多链接回写）
- 写后用 L1 匿名接口回读确认生效
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from conf import BASE_DIR
from services.tencent_sheet import (
    TencentSheetError,
    load_sheet_snapshot,
    normalize_sheet_url,
)
from util._logger import get_channel_logger

logger = get_channel_logger("tencent_writer")

_writer_lock = threading.Lock()
_login_active = False


def get_profile_dir() -> Path:
    env_dir = (os.environ.get("QIANFAN_TENCENT_PROFILE") or "").strip()
    p = Path(env_dir) if env_dir else (BASE_DIR / "tencent_edge_profile")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _launch_persistent(pw, headless: bool):
    profile = str(get_profile_dir())
    # 优先使用系统安装的 Microsoft Edge，失败回退 Playwright 内置 Chromium
    try:
        return pw.chromium.launch_persistent_context(
            profile,
            channel="msedge",
            headless=headless,
            viewport={"width": 1280, "height": 800},
        )
    except Exception as exc:
        logger.warning("[tencent_writer] 启动 msedge 失败，回退 chromium: %s", exc)
        return pw.chromium.launch_persistent_context(
            profile,
            headless=headless,
            viewport={"width": 1280, "height": 800},
        )


def _merge_cell_value(existing: str, addition: str, append_newline: bool = True) -> str:
    add = (addition or "").strip()
    if not add:
        return existing
    if add.startswith("="):
        # 防止表格公式注入
        add = "'" + add
    cur = (existing or "").strip()
    if not cur or not append_newline:
        return add
    lines = [ln.strip() for ln in cur.splitlines() if ln.strip()]
    if add in lines:
        return "\n".join(lines)
    lines.append(add)
    return "\n".join(lines)


def check_auth(sheet_url: str) -> dict[str, Any]:
    """静默检查独立 Edge 会话是否已登录腾讯文档且具备目标工作表上下文。"""
    clean_url, _, tab_id = normalize_sheet_url(sheet_url)
    if _login_active:
        return {"logged_in": False, "status": "logging_in", "message": "正在等待登录窗口完成登录"}

    with _writer_lock:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            ctx = _launch_persistent(pw, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(clean_url, wait_until="domcontentloaded", timeout=45000)
                if urlsplit(page.url).hostname != "docs.qq.com":
                    return {
                        "logged_in": False,
                        "status": "expired",
                        "message": "登录已失效（已跳转登录页），请点击「登录腾讯文档」重新登录",
                    }
                try:
                    page.wait_for_selector("canvas", state="attached", timeout=20000)
                except Exception:
                    return {
                        "logged_in": False,
                        "status": "expired",
                        "message": "表格画布未加载，请先登录腾讯文档",
                    }
                page.wait_for_timeout(2000)
                info = page.evaluate(
                    """() => {
                      const cookies = document.cookie || '';
                      const hasTok = cookies.split('; ').some(s => s.startsWith('TOK=') && s.length > 4);
                      const app = window.SpreadsheetApp;
                      const activeSheetId = app?.workbook?.activeSheetId || '';
                      const hasCellApi = !!app?.behaviorApi?.cellApi?.setRangeValue;
                      return { hasTok, activeSheetId, hasCellApi };
                    }"""
                )
                if not info.get("hasTok"):
                    return {
                        "logged_in": False,
                        "status": "not_logged_in",
                        "message": "未检测到腾讯文档登录态，请先点击「登录腾讯文档」",
                    }
                return {
                    "logged_in": True,
                    "status": "ready",
                    "active_sheet_id": info.get("activeSheetId") or "",
                    "can_write_api": bool(info.get("hasCellApi")),
                    "tab_matched": (info.get("activeSheetId") == tab_id),
                    "message": "腾讯文档已登录，可执行回写",
                }
            finally:
                ctx.close()


def open_login_window(sheet_url: str, timeout_sec: int = 300) -> dict[str, Any]:
    """弹出独立 Edge 窗口供用户登录腾讯文档，登录成功或关闭窗口后持久化保存 Cookie。"""
    global _login_active
    clean_url, _, _ = normalize_sheet_url(sheet_url)
    if not _writer_lock.acquire(blocking=False):
        raise TencentSheetError("腾讯文档浏览器会话正忙（正在登录或回写），请稍后重试")
    _login_active = True
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            ctx = _launch_persistent(pw, headless=False)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(clean_url, wait_until="domcontentloaded", timeout=45000)
                deadline = time.time() + timeout_sec
                logged_in = False
                while not page.is_closed() and time.time() < deadline:
                    try:
                        if urlsplit(page.url).hostname == "docs.qq.com":
                            has_tok = page.evaluate(
                                "() => (document.cookie || '').split('; ').some(s => s.startsWith('TOK=') && s.length > 4)"
                            )
                            if has_tok:
                                logged_in = True
                    except Exception:
                        pass
                    page.wait_for_timeout(800)
                return {
                    "logged_in": logged_in,
                    "message": "腾讯文档登录态已保存" if logged_in else "窗口已关闭，请点击「检测登录态」确认",
                }
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
    finally:
        _login_active = False
        _writer_lock.release()


def write_cells_by_code(
    sheet_url: str,
    updates: list[dict[str, Any]],
) -> dict[str, Any]:
    """按业务编号(row_code)和表头名(col_header)批量安全回写纯文本单元格。

    updates 每项格式:
        {
            "task_id": "...",          # 可选透传，用于追踪结果
            "row_code": "LYTW001",
            "col_header": "抖音发布账号",
            "value": "测试号A",
            "append_newline": True,    # 同格多值换行去重合并
        }
    """
    if not updates:
        return {"written": 0, "results": []}

    clean_url, _, tab_id = normalize_sheet_url(sheet_url)
    if _login_active:
        raise TencentSheetError("正在登录腾讯文档，请等待登录窗口关闭后再回写")

    with _writer_lock:
        # 1) 写前先 L1 匿名扫描最新表格，动态定位最新行号与列号（防行漂移）
        snap = load_sheet_snapshot(clean_url)
        code_col = 0
        for col_idx, h in snap.headers.items():
            if h in ("素材编号", "编号", "编码", "ID"):
                code_col = col_idx
                break

        code_to_row: dict[str, int] = {}
        for r_idx, row_cells in snap.cells.items():
            if r_idx == 0:
                continue
            val = row_cells.get(code_col)
            code = (val[0] or "").strip() if val else ""
            if code:
                code_to_row[code] = r_idx

        header_to_col: dict[str, int] = {h: c for c, h in snap.headers.items() if h}

        # 聚合同一 (row, col) 的多次更新（例如策略 B 同行发了多个账号）
        initial_state: dict[tuple[int, int], str] = {}
        cell_state: dict[tuple[int, int], str] = {}
        planned_items: list[dict[str, Any]] = []
        failed_results: list[dict[str, Any]] = []

        for upd in updates:
            row_code = str(upd.get("row_code") or "").strip()
            col_header = str(upd.get("col_header") or "").strip()
            col_aliases = upd.get("col_aliases") or ()
            new_val = str(upd.get("value") or "").strip()
            append_nl = bool(upd.get("append_newline", True))
            preserve_if_exists = bool(upd.get("preserve_if_exists", False))

            if not new_val:
                continue
            if row_code not in code_to_row:
                failed_results.append({**upd, "ok": False, "error": f"表中未找到编号 {row_code}"})
                continue

            # 支持列名别名（按优先顺序命中表格中实际存在的列）
            matched_header = ""
            if col_header in header_to_col:
                matched_header = col_header
            else:
                for alias in col_aliases:
                    if alias in header_to_col:
                        matched_header = alias
                        break

            if not matched_header:
                if upd.get("optional_col"):
                    # 腾讯文档尚未新增该平台列时温和跳过，不阻断对接销售/发布日期及已有列的回写
                    failed_results.append({**upd, "ok": True, "skipped_missing_col": True, "error": ""})
                else:
                    failed_results.append({**upd, "ok": False, "error": f"表中未找到列「{col_header}」"})
                continue

            r_idx = code_to_row[row_code]
            c_idx = header_to_col[matched_header]
            key = (r_idx, c_idx)
            if key not in cell_state:
                cur = snap.cells.get(r_idx, {}).get(c_idx)
                cur_text = (cur[0] or "").strip() if cur else ""
                initial_state[key] = cur_text
                cell_state[key] = cur_text

            if preserve_if_exists and cell_state[key]:
                merged = cell_state[key]
            else:
                merged = _merge_cell_value(cell_state[key], new_val, append_newline=append_nl)
            cell_state[key] = merged
            planned_items.append({**upd, "row_index": r_idx, "col_index": c_idx, "expected": merged})

        if not planned_items:
            return {"written": 0, "results": failed_results}

        # 仅写入内容真正发生变化的单元格；已一致的单元格直接视为已确认，避免无意义拉起浏览器
        changed_values_map: dict[tuple[int, int], str] = {}
        unchanged_keys: set[tuple[int, int]] = set()
        for item in planned_items:
            key = (item["row_index"], item["col_index"])
            if cell_state[key].strip() == initial_state[key].strip():
                unchanged_keys.add(key)
            else:
                changed_values_map[key] = cell_state[key]

        confirmed: set[tuple[int, int]] = set(unchanged_keys)

        if changed_values_map:
            range_values = [
                [r_idx, c_idx, val]
                for (r_idx, c_idx), val in changed_values_map.items()
            ]

            # 2) 启动独立持久化 Edge 调用 SpreadsheetApp.behaviorApi.cellApi.setRangeValue
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                ctx = _launch_persistent(pw, headless=True)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(clean_url, wait_until="domcontentloaded", timeout=45000)
                    if urlsplit(page.url).hostname != "docs.qq.com":
                        raise TencentSheetError("腾讯文档登录已失效，请重新登录后再回写")
                    page.wait_for_function(
                        "() => !!window.SpreadsheetApp?.workbook?.activeSheet && !!window.SpreadsheetApp?.behaviorApi?.cellApi?.setRangeValue",
                        timeout=30000,
                    )
                    page.wait_for_timeout(3000)
                    write_res = page.evaluate(
                        """async ({ tab, values }) => {
                          const cookies = document.cookie || '';
                          const hasTok = cookies.split('; ').some(s => s.startsWith('TOK=') && s.length > 4);
                          if (!hasTok) throw new Error('未检测到腾讯文档登录态(TOK)，请重新登录');
                          const app = window.SpreadsheetApp;
                          if (app.workbook.activeSheetId !== tab) {
                            throw new Error('当前激活工作表不匹配: ' + app.workbook.activeSheetId);
                          }
                          await app.behaviorApi.cellApi.setRangeValue({
                            sheetId: tab,
                            rangeValues: values.map(([rowIndex, colIndex, userEnterValue]) => ({
                              rowIndex,
                              colIndex,
                              userEnterValue,
                            })),
                          });
                          return { ok: true, count: values.length };
                        }""",
                        {"tab": tab_id, "values": range_values},
                    )
                    logger.info("[tencent_writer] setRangeValue 完成: %s", write_res)
                    # 等待协作客户端将变更同步到服务端
                    page.wait_for_timeout(2500)
                finally:
                    ctx.close()

            # 3) 匿名回读确认写入已落盘（最多重试 5 次 × 1.5s）
            date_keys = {
                (it["row_index"], it["col_index"])
                for it in planned_items
                if it.get("field") == "publish_date"
            }
            for attempt in range(5):
                if attempt > 0:
                    time.sleep(1.5)
                try:
                    after = load_sheet_snapshot(clean_url)
                except Exception as exc:
                    logger.warning("[tencent_writer] 回读第 %d 次异常: %s", attempt + 1, exc)
                    continue
                newly_ok: set[tuple[int, int]] = set()
                for (r_idx, c_idx), expected in changed_values_map.items():
                    got_cell = after.cells.get(r_idx, {}).get(c_idx)
                    got_text = (got_cell[0] or "").strip() if got_cell else ""
                    if got_text == expected.strip():
                        newly_ok.add((r_idx, c_idx))
                    elif (r_idx, c_idx) in date_keys and got_text:
                        # 腾讯电子表格可能把 YYYY-MM-DD 自动转为日期数值类型(kind=2)，非空即确认落盘
                        newly_ok.add((r_idx, c_idx))
                confirmed = unchanged_keys | newly_ok
                if len(newly_ok) == len(changed_values_map):
                    break

        results = list(failed_results)
        ok_count = 0
        for item in planned_items:
            key = (item["row_index"], item["col_index"])
            if key in confirmed:
                ok_count += 1
                results.append({**item, "ok": True, "error": ""})
            else:
                results.append(
                    {
                        **item,
                        "ok": False,
                        "error": "已提交写入但回读未确认（请检查该账号是否具有此表格编辑权限）",
                    }
                )
        return {"written": ok_count, "results": results}
