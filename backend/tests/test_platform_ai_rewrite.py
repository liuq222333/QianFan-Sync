# -*- coding: utf-8 -*-
"""平台配置与按平台 AI 文案审查/改写/历史追溯单元测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from flask import Flask

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services import platform_ai_rewrite as par
from blueprints.platform_config_bp import platform_config_bp


def _setup_isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_platform_ai.db"
    monkeypatch.setattr(par, "DB_PATH", db_file)
    monkeypatch.setattr(par, "_tables_ready", False)
    # 强制测试走本地 SQLite，不触碰外部 PG
    monkeypatch.setenv("SAU_DB_MODE", "sqlite")
    par.ensure_tables()
    return db_file


def test_platform_isolation_retry_cache_and_history(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)

    # 配置全局大模型密钥
    par.save_llm_config(
        {
            "api_base_url": "https://api.example.com/v1",
            "api_key": "sk-test-1234567890abcdef",
            "model": "deepseek-chat",
            "max_retries": 2,
        }
    )

    # 仅启用抖音，配置违禁词和 20 字标题上限；知乎保持关闭
    par.save_platform_config(
        "douyin",
        {
            "enabled": True,
            "prompt": "抖音专属合规提示词",
            "keywords": ["刷单", "跟风搬运", "抄袭拼接", "混剪"],
            "check_title_length": True,
            "min_title_len": 1,
            "max_title_len": 20,
            "check_content_length": True,
            "max_content_len": 100,
            "check_topics": True,
            "on_failure": "block",
        },
    )

    llm_calls = []

    def _fake_llm(messages, llm_cfg):
        llm_calls.append(messages)
        if len(llm_calls) == 1:
            # 第 1 次故意残留违禁词「混剪」且标题 23 字，验证二次硬校验自动触发重修
            return json.dumps(
                {
                    "title": "这是一条超过二十个字的测试标题用来触发二次长度校验",
                    "content": "不要再做混剪了，踏实拍原创内容。",
                    "topics_raw": "#电商运营 #原创拍摄",
                },
                ensure_ascii=False,
            )
        # 第 2 次返回完全合规的内容
        return json.dumps(
            {
                "title": "原创实拍内容怎么做才有效",
                "content": "踏实做好原创实拍与场景展示，提升画面质感与真实转化。",
                "topics_raw": "#电商运营 #原创拍摄",
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(par, "_call_llm_chat", _fake_llm)

    orig_title = "告别跟风搬运和混剪，教你做好内容种草的完整流程指南"
    orig_content = "很多新手喜欢刷单或者抄袭拼接混剪，容易被限流。"
    orig_topics = "#电商运营 #混剪 #搬运"

    # 1) 知乎未启用 -> 0 次大模型调用，原样返回原文，不受抖音影响
    zh_res = par.review_and_rewrite_for_platform(
        "zhihu", orig_title, orig_content, orig_topics, row_code="LYTW001"
    )
    assert zh_res["rewritten"] is False
    assert zh_res["title"] == orig_title
    assert zh_res["content"] == orig_content
    assert len(llm_calls) == 0

    # 2) 抖音已启用 -> 命中违禁词 + 标题超长，第 1 次复检不通过自动重试，第 2 次通过
    dy_res = par.review_and_rewrite_for_platform(
        "douyin",
        orig_title,
        orig_content,
        orig_topics,
        run_id="run-1",
        row_code="LYTW001",
        account_name="抖音测试号",
    )
    assert dy_res["rewritten"] is True
    assert dy_res["cache_hit"] is False
    assert dy_res["attempts"] == 2
    assert len(llm_calls) == 2
    assert len(dy_res["title"]) <= 20
    assert "混剪" not in dy_res["content"]
    assert "搬运" not in dy_res["topics_raw"]

    # 3) 相同原文+规则再发抖音 -> 直接命中缓存，不增加 LLM 调用，同时记入历史可追溯
    dy_res2 = par.review_and_rewrite_for_platform(
        "douyin",
        orig_title,
        orig_content,
        orig_topics,
        run_id="run-2",
        row_code="LYTW001",
        account_name="抖音测试号2",
    )
    assert dy_res2["rewritten"] is True
    assert dy_res2["cache_hit"] is True
    assert len(llm_calls) == 2
    assert dy_res2["title"] == dy_res["title"]

    # 4) 验证改写历史可完整追溯
    hist = par.list_rewrite_history(platform="douyin", keyword="LYTW001")
    assert hist["total"] == 2
    statuses = {it["status"] for it in hist["items"]}
    assert statuses == {"success", "cache_hit"}
    assert hist["items"][0]["original_title"] == orig_title
    assert hist["items"][0]["rewritten_title"] == "原创实拍内容怎么做才有效"


def test_block_and_fallback_on_rewrite_failure(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    par.save_llm_config({"api_key": "sk-test-key", "model": "deepseek-chat", "max_retries": 0})
    par.save_platform_config(
        "xiaohongshu",
        {"enabled": True, "keywords": ["刷单"], "on_failure": "block"},
    )

    # 模拟大模型始终返回残留违禁词
    monkeypatch.setattr(
        par,
        "_call_llm_chat",
        lambda msgs, cfg: json.dumps({"title": "关于刷单", "content": "不要刷单", "topics_raw": ""}),
    )

    blocked = False
    try:
        par.review_and_rewrite_for_platform("xiaohongshu", "关于刷单", "不要刷单", "", row_code="LYTW099")
    except par.AIRewriteBlockedError as exc:
        blocked = True
        assert "拦截发布" in str(exc)
    assert blocked is True

    # 切为 fallback -> 降级放行原文，同时失败记录仍落入改写历史
    par.save_platform_config("xiaohongshu", {"on_failure": "fallback"})
    fb = par.review_and_rewrite_for_platform("xiaohongshu", "关于刷单", "不要刷单", "", row_code="LYTW099")
    assert fb["rewritten"] is False
    assert fb["content"] == "不要刷单"
    assert par.list_rewrite_history(platform="xiaohongshu", status="failed")["total"] == 2


def test_platform_config_blueprint_routes(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)

    app = Flask(__name__)
    app.register_blueprint(platform_config_bp)
    client = app.test_client()

    r1 = client.put(
        "/api/platform-config/llm",
        json={"api_base_url": "https://api.deepseek.com/v1", "api_key": "sk-1234567890abcd", "model": "deepseek-chat"},
    )
    assert r1.status_code == 200
    assert r1.get_json()["data"]["has_api_key"] is True
    assert "1234567890" not in r1.get_json()["data"]["api_key_masked"]

    r2 = client.put(
        "/api/platform-config/platforms/douyin",
        json={"enabled": True, "keywords": ["刷单", "混剪"], "max_title_len": 18, "prompt": "自定义抖音提示词"},
    )
    assert r2.status_code == 200
    assert r2.get_json()["data"]["max_title_len"] == 18

    r3 = client.get("/api/platform-config")
    assert r3.status_code == 200
    plats = {p["platform"]: p for p in r3.get_json()["data"]["platforms"]}
    assert plats["douyin"]["enabled"] is True
    assert plats["douyin"]["prompt"] == "自定义抖音提示词"
    assert plats["zhihu"]["enabled"] is False
    assert plats["bilibili"]["platform_name"] == "B站"
    assert plats["bilibili"]["max_title_len"] == 30
    assert plats["sohu"]["platform_name"] == "搜狐号"
    assert plats["sohu"]["min_title_len"] == 5 and plats["sohu"]["max_title_len"] == 72


def test_content_length_headroom_and_escalating_retry_compression(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    par.save_llm_config({"api_key": "sk-test-key", "model": "deepseek-chat", "temperature": 0.4, "max_retries": 2})
    par.save_platform_config(
        "kuaishou",
        {
            "enabled": True,
            "keywords": [],
            "check_title_length": True,
            "min_title_len": 1,
            "max_title_len": 30,
            "check_content_length": True,
            "max_content_len": 430,
            "on_failure": "block",
        },
    )

    seen_calls = []

    def _fake_llm(messages, llm_cfg):
        seen_calls.append({"messages": list(messages), "temperature": llm_cfg["temperature"]})
        if len(seen_calls) == 1:
            # 模拟第 1 轮仍超长（470 字）
            return json.dumps({"title": "内容营销是什么", "content": "测" * 470, "topics_raw": "#营销"})
        # 第 2 轮返回精简后的 320 字
        return json.dumps({"title": "内容营销是什么", "content": "精" * 320, "topics_raw": "#营销"})

    monkeypatch.setattr(par, "_call_llm_chat", _fake_llm)
    res = par.review_and_rewrite_for_platform("kuaishou", "内容营销是什么", "原" * 488, "#营销", row_code="LYTW357")
    assert res["rewritten"] is True
    assert res["attempts"] == 2
    assert len(res["content"]) == 320

    # 第 1 轮系统提示词包含安全目标余量(430 * 0.8 = 344)与允许合并精简指令
    sys_msg = seen_calls[0]["messages"][0]["content"]
    assert "344" in sys_msg and "允许合并相近要点" in sys_msg
    assert seen_calls[0]["temperature"] == 0.4

    # 第 2 轮重试提高了温度，且不把冗长失败稿拼进 assistant 历史，并给出更紧目标(430 * 0.72 = 309)和删减字数
    assert seen_calls[1]["temperature"] == 0.55
    assert len(seen_calls[1]["messages"]) == 3
    retry_user = seen_calls[1]["messages"][-1]["content"]
    assert "超出硬上限 40 字" in retry_user and "309" in retry_user

