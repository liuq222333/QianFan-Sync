# -*- coding: utf-8 -*-
"""腾讯文档批量图文发布核心单测：解析、HTML 拼装、策略 B/A 分配、Flask 路由。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.tencent_sheet import (
    SheetSnapshot,
    build_article_html,
    normalize_sheet_url,
    parse_content_rows,
    parse_topics,
)
from blueprints import tencent_image_batch as tb


def test_normalize_sheet_url_and_topics():
    clean, doc_id, tab_id = normalize_sheet_url(
        "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw&foo=bar"
    )
    assert clean == "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    assert doc_id == "DQm94TW5idGhQcmxL"
    assert tab_id == "n8rylw"

    assert parse_topics("#短视频代拍 #电商拍摄 #电商运营 #短视频代拍") == [
        "短视频代拍",
        "电商拍摄",
        "电商运营",
    ]
    assert parse_topics("#话题A#话题B，话题C") == ["话题A", "话题B", "话题C"]


def test_build_article_html_interleave_and_bottom():
    content = "第一段文案。\n第二段文案。\n第三段文案。"
    imgs = ["/api/materials/file/a.jpg", "/api/materials/file/b.jpg"]
    topics = "#短视频代拍 #电商拍摄"

    h_inter = build_article_html(content, imgs, topics, layout="interleave")
    assert "<p>第一段文案。</p>" in h_inter
    assert '<img src="/api/materials/file/a.jpg" alt="" />' in h_inter
    assert h_inter.endswith("<p>#短视频代拍 #电商拍摄</p>")
    # 穿插模式下首张图应出现在最后一段正文之前
    assert h_inter.index("a.jpg") < h_inter.index("第三段文案。")

    h_bot = build_article_html(content, imgs, topics, layout="bottom")
    assert h_bot.index("第三段文案。") < h_bot.index("a.jpg") < h_bot.index("b.jpg")


def test_parse_content_rows_handles_empty_code_header_and_blank_rows():
    snap = SheetSnapshot(
        url="https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw",
        title="IP账号运营对接表",
        tab_name="图文IP文案",
        doc_id="DQm94TW5idGhQcmxL",
        tab_id="n8rylw",
        file_id="BoxMnbthPrlK",
        rev=1,
        max_row=4,
        max_col=14,
        headers={
            0: "",
            6: "改写后文案",
            9: "封面标题",
            10: "发布的话题文案",
            11: "配图1",
            12: "配图2",
            13: "抖音发布链接",
        },
        cells={
            1: {
                0: ("LYTW001", []),
                6: ("这是改写后的正文", []),
                9: ("这是标题", []),
                10: ("#标签1 #标签2", []),
                11: (" ", [{"url": "https://docimg3.docs.qq.com/image/a.jpeg", "width": 720, "height": 960}]),
            },
            2: {
                0: ("LYTW026", []),
            },
        },
    )
    parsed = parse_content_rows(snap)
    assert len(parsed["rows"]) == 1
    assert parsed["skipped_empty"] == 1
    row = parsed["rows"][0]
    assert row["code"] == "LYTW001"
    assert row["title"] == "这是标题"
    assert row["content"] == "这是改写后的正文"
    assert row["tags"] == ["标签1", "标签2"]
    assert row["image_count"] == 1


def test_build_plan_broadcast_and_round_robin(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            CREATE TABLE user_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type INTEGER NOT NULL,
                filePath TEXT NOT NULL,
                userName TEXT NOT NULL,
                status INTEGER DEFAULT 0,
                avatar TEXT DEFAULT ''
            )
            """
        )
        conn.executemany(
            "INSERT INTO user_info (type, filePath, userName, status) VALUES (?, ?, ?, ?)",
            [
                (3, "dy1.json", "抖音号1", 1),
                (3, "dy2.json", "抖音号2", 1),
                (3, "dy3.json", "抖音失效号", 0),
                (14, "zh1.json", "知乎号1", 1),
            ],
        )
        conn.commit()

    tb.ensure_tables()

    rows = [
        {
            "code": "LYTW001",
            "title": "标题1",
            "content": "正文1",
            "topics_raw": "#电商",
            "images": [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}],
        },
        {
            "code": "LYTW002",
            "title": "标题2",
            "content": "正文2",
            "topics_raw": "#拍摄",
            "images": [{"url": "https://docimg1.docs.qq.com/image/2.jpeg"}],
        },
    ]

    with tb._connect() as conn:
        # 策略 B（全量广播）：未传 account_ids 时自动全选有效账号(dy1, dy2, zh1)，2行 × 3号 = 6 条任务
        plan_b = tb._build_plan_items(
            conn=conn,
            sheet_url="https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw",
            rows=rows,
            selected_platforms=["douyin", "zhihu"],
            selected_account_ids=[],
            strategy="broadcast",
        )
        assert plan_b["task_count"] == 6
        assert plan_b["account_counts"] == {"douyin": 2, "zhihu": 1}

        # 策略 A（轮询）：2行 × 2平台 = 4 条任务，且抖音轮流分配给 抖音号1 / 抖音号2
        plan_a = tb._build_plan_items(
            conn=conn,
            sheet_url="https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw",
            rows=rows,
            selected_platforms=["douyin", "zhihu"],
            selected_account_ids=[],
            strategy="round_robin",
        )
        assert plan_a["task_count"] == 4
        dy_accounts = [it["account_name"] for it in plan_a["items"] if it["platform"] == "douyin"]
        assert dy_accounts == ["抖音号1", "抖音号2"]
