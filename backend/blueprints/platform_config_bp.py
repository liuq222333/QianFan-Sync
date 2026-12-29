# -*- coding: utf-8 -*-
"""平台配置 Blueprint（/api/platform-config）。

提供：
- 全局大模型接入配置（OpenAI 兼容 Base URL / API Key / Model）与连通性测试
- 各平台独立审查改写配置（启用开关、专属 AI 提示词、违禁关键词、标题/正文字数检测）
- 单平台在线试改写测试（支持输入文案或未保存配置试跑，结果写入改写历史）
- 改写历史可追溯查询与删除
"""

from __future__ import annotations

from flask import Blueprint, jsonify, request

import db as _db
from services import platform_ai_rewrite as par
from util._logger import get_channel_logger

logger = get_channel_logger("platform_config")

platform_config_bp = Blueprint("platform_config", __name__, url_prefix="/api/platform-config")


def _ok(data=None, msg: str = "ok"):
    return jsonify({"code": 200, "msg": msg, "data": data})


def _err(msg: str, status: int = 400):
    return jsonify({"code": status, "msg": msg}), status


@platform_config_bp.get("")
def get_all_config():
    try:
        llm = par.get_llm_config(include_secret=False)
        platforms = par.list_all_platform_configs()
        hist = par.list_rewrite_history(page=1, page_size=1)
        return _ok(
            {
                "llm": llm,
                "platforms": platforms,
                "default_keywords": list(par.DEFAULT_BANNED_KEYWORDS),
                "history_total": hist["total"],
            }
        )
    except Exception as exc:
        logger.error("[platform_config] 读取平台配置失败: %s", exc, exc_info=True)
        return _err(f"读取平台配置失败: {exc}", 500)


@platform_config_bp.put("/llm")
def update_llm_config():
    data = request.get_json(silent=True) or {}
    try:
        saved = par.save_llm_config(data)
        return _ok(saved, msg="大模型接入配置已保存")
    except ValueError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[platform_config] 保存大模型配置失败: %s", exc, exc_info=True)
        return _err(f"保存大模型配置失败: {exc}", 500)


@platform_config_bp.post("/llm/test")
def test_llm():
    data = request.get_json(silent=True) or {}
    try:
        res = par.test_llm_connection(override=data if data else None)
        return _ok(res, msg=f"连接成功（{res['model']}，耗时 {res['elapsed_ms']}ms）")
    except par.AIRewriteError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[platform_config] 大模型连通性测试失败: %s", exc, exc_info=True)
        return _err(f"大模型连通性测试失败: {exc}", 500)


@platform_config_bp.put("/platforms/<platform_key>")
def update_platform_config(platform_key: str):
    data = request.get_json(silent=True) or {}
    try:
        saved = par.save_platform_config(platform_key, data)
        return _ok(saved, msg=f"「{saved['platform_name']}」平台配置已保存")
    except ValueError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[platform_config] 保存平台配置失败 (%s): %s", platform_key, exc, exc_info=True)
        return _err(f"保存平台配置失败: {exc}", 500)


@platform_config_bp.post("/platforms/<platform_key>/default-prompt")
def get_default_prompt(platform_key: str):
    if platform_key not in par.PLATFORM_META:
        return _err(f"不支持的平台: {platform_key}", 400)
    return _ok({"prompt": par.default_prompt_for_platform(platform_key)})


@platform_config_bp.post("/platforms/<platform_key>/test-rewrite")
def test_platform_rewrite(platform_key: str):
    """在平台配置页直接试跑审查与 AI 改写（支持传入当前表单尚未保存的规则）。"""
    data = request.get_json(silent=True) or {}
    if platform_key not in par.PLATFORM_META:
        return _err(f"不支持的平台: {platform_key}", 400)

    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    topics_raw = str(data.get("topics_raw") or "").strip()
    row_code = str(data.get("row_code") or "TEST").strip()
    if not title and not content:
        return _err("请输入测试标题或正文内容", 400)

    override_cfg = data.get("config") if isinstance(data.get("config"), dict) else None

    try:
        ws_user = _db.get_workspace_user()
        res = par.review_and_rewrite_for_platform(
            platform_key=platform_key,
            title=title,
            content=content,
            topics_raw=topics_raw,
            row_code=row_code,
            source="manual_test",
            workspace_user=ws_user,
            allow_cache=False,
            force_enabled=True,
            override_platform_cfg=override_cfg,
        )
        if not res["rewritten"] and not res["triggers"]:
            return _ok(res, msg="未命中违禁词且字数合规，无需改写")
        return _ok(res, msg="AI 改写测试完成，已记入改写历史")
    except par.AIRewriteBlockedError as exc:
        return _err(str(exc), 400)
    except par.AIRewriteError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        logger.error("[platform_config] 试改写失败 (%s): %s", platform_key, exc, exc_info=True)
        return _err(f"试改写失败: {exc}", 500)


@platform_config_bp.get("/history")
def get_rewrite_history():
    try:
        res = par.list_rewrite_history(
            platform=(request.args.get("platform") or "").strip(),
            status=(request.args.get("status") or "").strip(),
            keyword=(request.args.get("keyword") or "").strip(),
            page=int(request.args.get("page") or 1),
            page_size=int(request.args.get("page_size") or 20),
        )
        return _ok(res)
    except Exception as exc:
        logger.error("[platform_config] 查询改写历史失败: %s", exc, exc_info=True)
        return _err(f"查询改写历史失败: {exc}", 500)


@platform_config_bp.delete("/history/<record_id>")
def remove_rewrite_history(record_id: str):
    try:
        ok = par.delete_rewrite_history(record_id)
        if not ok:
            return _err("改写记录不存在", 404)
        return _ok({"id": record_id}, msg="记录已删除")
    except Exception as exc:
        return _err(f"删除记录失败: {exc}", 500)
