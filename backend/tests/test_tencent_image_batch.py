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
    DEFAULT_XHS_BLOCK_KEYWORDS,
    SheetSnapshot,
    build_article_html,
    evaluate_xhs_eligibility,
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


def test_dry_run_sentinel_handling_and_skip_published_isolation(tmp_path, monkeypatch):
    db_file = tmp_path / "test_dry.db"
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
        conn.execute(
            """
            CREATE TABLE publish_batches (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                image_material_ids TEXT DEFAULT '[]',
                landscape_cover_material_id TEXT DEFAULT '',
                portrait_cover_material_id TEXT DEFAULT '',
                account_count INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                source TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE publish_details (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                account_id INTEGER,
                account_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                account_configs TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT NOT NULL DEFAULT '',
                publish_url TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            "INSERT INTO user_info (type, filePath, userName, status) VALUES (1, 'xhs.json', '小红书测试号', 1)"
        )
        conn.commit()

    tb.ensure_tables()

    # Mock 下载图片和平台实现
    monkeypatch.setattr(
        tb,
        "_ensure_docimg_material",
        lambda conn, url, code, idx: {
            "material_id": f"m-{idx}",
            "stored_path": f"materials/{idx}.jpg",
            "local_path": str(tmp_path / f"{idx}.jpg"),
            "url_path": f"/api/materials/file/materials/{idx}.jpg",
        },
    )

    class _FakeXhsDryRun:
        async def publish_image(self, **kwargs):
            raise RuntimeError("演练模式未实际发布，不计为发布成功")

    class _FakeXhsRealError:
        async def publish_image(self, **kwargs):
            raise RuntimeError("小红书图片上传失败，请检查账号登录态或图片格式")

    task = {
        "run_id": "run-dry-1",
        "row_code": "LYTW001",
        "title": "测试标题",
        "content": "测试正文",
        "topics_raw": "#电商",
        "images_json": json.dumps(["https://docimg1.docs.qq.com/image/1.jpeg"]),
        "platform": "xiaohongshu",
        "account_id": 1,
        "account_name": "小红书测试号",
        "account_file": "xhs.json",
    }

    # 1) 演练模式下捕获演练保护异常 -> 任务返回 success=True，且 publish_details 保持 failed 防误抓链
    monkeypatch.setattr(tb, "get_platform", lambda pid: _FakeXhsDryRun())
    ok, msg, _, detail_id = tb._execute_single_task(task, dry_run=True, html_layout="interleave")
    assert ok is True
    assert "演练通过" in msg
    with tb._connect() as conn:
        det = conn.execute("SELECT status FROM publish_details WHERE id = ?", (detail_id,)).fetchone()
        assert det["status"] == "failed"

    # 2) 真报错时精准透传异常原因
    monkeypatch.setattr(tb, "get_platform", lambda pid: _FakeXhsRealError())
    ok2, msg2, _, _ = tb._execute_single_task(task, dry_run=False, html_layout="interleave")
    assert ok2 is False
    assert "小红书图片上传失败" in msg2

    # 3) 演练通过记录不应被 skip_published=True 当作“已正式发布”跳过
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('run-dry-1', ?, 1, 'done')",
            (sheet_url,),
        )
        conn.execute(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, status)
            VALUES ('t1', 'run-dry-1', ?, 'LYTW001', 'xiaohongshu', 1, '小红书测试号', 'xhs.json', 'success')
            """,
            (sheet_url,),
        )
        conn.commit()
        plan = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=[
                {
                    "code": "LYTW001",
                    "title": "标题1",
                    "content": "正文1",
                    "topics_raw": "#电商",
                    "images": [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}],
                }
            ],
            selected_platforms=["xiaohongshu"],
            selected_account_ids=[],
            strategy="broadcast",
            skip_published=True,
        )
        assert plan["task_count"] == 1


def test_auto_fifo_dual_queues_promote_and_missing_platforms_only(tmp_path, monkeypatch):
    """验证：
    1. 软广仅走个人 FIFO 队列，硬广仅走企业 FIFO 队列
    2. 表格已填对接销售时强行提队首，完成后移队尾
    3. 分类与人员属性冲突时严格跳过
    4. 只补发未发布平台，全部已发时不推进队列
    """
    db_file = tmp_path / "test_fifo.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE user_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type INTEGER NOT NULL,
                filePath TEXT NOT NULL,
                userName TEXT NOT NULL,
                status INTEGER DEFAULT 0,
                avatar TEXT DEFAULT ''
            );
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                owner_type TEXT NOT NULL DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                bound_at TEXT DEFAULT ''
            );
            """
        )
        # 3 个个人归属人 + 2 个企业归属人
        conn.executemany(
            "INSERT INTO account_owners (id, name, owner_type, sort_order) VALUES (?, ?, ?, ?)",
            [
                (1, "张晓宁", "personal", 1),
                (2, "李四", "personal", 2),
                (3, "王五", "personal", 3),
                (10, "企业A", "enterprise", 1),
                (11, "企业B", "enterprise", 2),
            ],
        )
        # 每人绑定抖音(3) + 知乎(14) 有效账号
        accs = [
            (101, 3, "p1_dy.json", "张晓宁抖音", 1, 1),
            (102, 14, "p1_zh.json", "张晓宁知乎", 1, 1),
            (201, 3, "p2_dy.json", "李四抖音", 1, 2),
            (202, 14, "p2_zh.json", "李四知乎", 1, 2),
            (301, 3, "p3_dy.json", "王五抖音", 1, 3),
            (302, 14, "p3_zh.json", "王五知乎", 1, 3),
            (401, 3, "e1_dy.json", "企业A抖音", 1, 10),
            (402, 14, "e1_zh.json", "企业A知乎", 1, 10),
            (501, 3, "e2_dy.json", "企业B抖音", 1, 11),
            (502, 14, "e2_zh.json", "企业B知乎", 1, 11),
        ]
        for aid, ptype, fp, uname, st, oid in accs:
            conn.execute(
                "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, ?)",
                (aid, ptype, fp, uname, st),
            )
            conn.execute(
                "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)",
                (aid, oid),
            )
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]

    rows = [
        # 1) 软广且指定「李四」 -> 强行提队首执行，完成后移队尾 -> 个人队列变为 [张晓宁, 王五, 李四]
        #    同时抖音已在表格有链接 -> 只补发知乎！
        {
            "code": "LYTW001",
            "title": "T1",
            "content": "C1",
            "topics_raw": "#t",
            "content_category": "软广",
            "sales_owner": "李四",
            "images": img,
            "sheet_published": {"douyin": {"account": "李四抖音", "url": "https://dy/1"}, "zhihu": {"account": "", "url": ""}},
        },
        # 2) 软广未填销售 -> 轮给队首「张晓宁」，完成后队列变为 [王五, 李四, 张晓宁]
        {
            "code": "LYTW002",
            "title": "T2",
            "content": "C2",
            "topics_raw": "#t",
            "content_category": "软广",
            "sales_owner": "",
            "images": img,
            "sheet_published": {},
        },
        # 3) 软广全部平台已发 -> 跳过且不推进队列（队首仍是「王五」）
        {
            "code": "LYTW003",
            "title": "T3",
            "content": "C3",
            "topics_raw": "#t",
            "content_category": "软广",
            "sales_owner": "",
            "images": img,
            "sheet_published": {"douyin": {"url": "https://dy/3"}, "zhihu": {"url": "https://zh/3"}},
        },
        # 4) 软广未填销售 -> 应轮给「王五」
        {
            "code": "LYTW004",
            "title": "T4",
            "content": "C4",
            "topics_raw": "#t",
            "content_category": "软广",
            "sales_owner": "",
            "images": img,
            "sheet_published": {},
        },
        # 5) 硬广未填销售 -> 走企业队列队首「企业A」
        {
            "code": "LYTW005",
            "title": "T5",
            "content": "C5",
            "topics_raw": "#t",
            "content_category": "硬广",
            "sales_owner": "",
            "images": img,
            "sheet_published": {},
        },
        # 6) 硬广却指定了个人「张晓宁」 -> 冲突拦截跳过
        {
            "code": "LYTW006",
            "title": "T6",
            "content": "C6",
            "topics_raw": "#t",
            "content_category": "硬广",
            "sales_owner": "张晓宁",
            "images": img,
            "sheet_published": {},
        },
        # 7) 硬广未填销售 -> 走企业队列下一个「企业B」
        {
            "code": "LYTW007",
            "title": "T7",
            "content": "C7",
            "topics_raw": "#t",
            "content_category": "硬广",
            "sales_owner": "",
            "images": img,
            "sheet_published": {},
        },
    ]

    with tb._connect() as conn:
        plan = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "zhihu"],
            selected_account_ids=[],
            skip_published=True,
            dispatch_mode="auto_fifo",
        )

    by_code: dict[str, list[dict]] = {}
    for it in plan["items"]:
        by_code.setdefault(it["row_code"], []).append(it)

    # LYTW001 只补知乎，且归属李四
    assert [(it["platform"], it["owner_name"], it["assign_source"]) for it in by_code["LYTW001"]] == [
        ("zhihu", "李四", "sheet_owner")
    ]
    # LYTW002 归属张晓宁（双平台）
    assert {(it["platform"], it["owner_name"], it["assign_source"]) for it in by_code["LYTW002"]} == {
        ("douyin", "张晓宁", "fifo_personal"),
        ("zhihu", "张晓宁", "fifo_personal"),
    }
    # LYTW003 全部已发，不在待发中
    assert "LYTW003" not in by_code
    # LYTW004 轮给王五（证明 LYTW003 没推进队列，且李四已移队尾）
    assert {it["owner_name"] for it in by_code["LYTW004"]} == {"王五"}
    # LYTW005 走企业A，LYTW006 冲突跳过，LYTW007 走企业B
    assert {it["owner_name"] for it in by_code["LYTW005"]} == {"企业A"}
    assert "LYTW006" not in by_code
    assert {it["owner_name"] for it in by_code["LYTW007"]} == {"企业B"}

    # 校验结束后的双队列顺序：
    # 个人队列: [李四, 张晓宁, 王五]
    # 企业队列: [企业A, 企业B]（A->尾变成[B,A]，B->尾回到[A,B]）
    assert plan["_next_queue_ids"]["personal"] == [2, 1, 3]
    assert plan["_next_queue_ids"]["enterprise"] == [10, 11]


def test_perform_writeback_includes_sales_date_account_and_url(tmp_path, monkeypatch):
    db_file = tmp_path / "test_wb.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            CREATE TABLE publish_details (
                id TEXT PRIMARY KEY,
                publish_url TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            "INSERT INTO publish_details (id, publish_url) VALUES ('det-1', 'https://www.douyin.com/note/123')"
        )
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status) VALUES ('r1', ?, 0, 1, 'done')",
            (sheet_url,),
        )
        conn.execute(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name,
                 account_file, owner_id, owner_name, detail_id, status, writeback_status, finished_at)
            VALUES ('t1', 'r1', ?, 'LYTW001', 'douyin', 4, '抖音号：78033803623',
                    'dy.json', 1, '张晓宁', 'det-1', 'success', 'pending_account', '2026-12-26T10:15:00')
            """,
            (sheet_url,),
        )
        conn.commit()

    captured = {}

    def _fake_write(url, updates):
        captured["url"] = url
        captured["updates"] = updates
        return {"written": len(updates), "results": [{**u, "ok": True, "error": ""} for u in updates]}

    monkeypatch.setattr(tb, "write_cells_by_code", _fake_write)
    res = tb._perform_writeback(sheet_url, run_id="r1")
    assert res["written"] == 4

    by_header = {u["col_header"]: u for u in captured["updates"]}
    assert by_header["对接销售"]["value"] == "张晓宁"
    assert by_header["发布日期"]["value"] == "2026-12-26"
    assert by_header["发布日期"]["preserve_if_exists"] is True
    assert by_header["抖音发布账号"]["value"] == "抖音号：78033803623"
    assert by_header["抖音发布链接"]["value"] == "https://www.douyin.com/note/123"

    with tb._connect() as conn:
        t = conn.execute("SELECT writeback_status, publish_url FROM tencent_batch_tasks WHERE id = 't1'").fetchone()
        assert t["writeback_status"] == "done"
        assert t["publish_url"] == "https://www.douyin.com/note/123"


def test_douyin_verify_modal_wait_pass_and_timeout(monkeypatch):
    import asyncio
    from impl.douyin.platform import DouyinPlatform

    # 加速 sleep，纯测状态机逻辑
    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr("impl.douyin.platform.asyncio.sleep", _fast_sleep)

    # 场景 1：出现短信验证码弹窗，在等待时间内完成验证跳转到 content/manage -> 成功
    class _PassPage:
        def __init__(self):
            self.step = 0
            self.url = "https://creator.douyin.com/creator-micro/content/post/image"

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            self.step += 1
            if self.step == 1:
                return "接收短信验证码"
            if self.step >= 3:
                self.url = "https://creator.douyin.com/creator-micro/content/manage"
                return ""
            return "接收短信验证码"

    ok, err = asyncio.run(
        DouyinPlatform._wait_image_publish_result(
            _PassPage(), normal_wait_seconds=2, verify_wait_seconds=5
        )
    )
    assert ok is True
    assert err == ""

    # 场景 2：出现验证码弹窗且超时后仍在弹窗 -> 返回 False + 明确报错
    class _TimeoutPage:
        url = "https://creator.douyin.com/creator-micro/content/post/image"

        def is_closed(self):
            return False

        async def evaluate(self, _script):
            return "接收短信验证码"

    fake_clock = {"t": 0.0}

    class _FakeLoop:
        def time(self):
            fake_clock["t"] += 2.0
            return fake_clock["t"]

    monkeypatch.setattr("impl.douyin.platform.asyncio.get_event_loop", lambda: _FakeLoop())
    ok2, err2 = asyncio.run(
        DouyinPlatform._wait_image_publish_result(
            _TimeoutPage(), normal_wait_seconds=60, verify_wait_seconds=60
        )
    )
    assert ok2 is False
    assert "身份验证" in err2 and "接收短信验证码" in err2 and "60s" in err2


def test_zhihu_publish_response_body_evicted_but_redirected_succeeds():
    import asyncio
    from impl.zhihu.platform import ZhihuPlatform

    class _FakeResponse:
        status = 200

        async def json(self):
            raise RuntimeError("Response.json: Protocol error (Network.getResponseBody): No resource with given identifier found")

    class _FakeExpect:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            fut = asyncio.get_event_loop().create_future()
            fut.set_result(self._resp)
            self.value = fut
            return self

        async def __aexit__(self, *args):
            return False

    class _FakePage:
        def __init__(self):
            self.url = "https://zhuanlan.zhihu.com/p/2120100748700676725/edit"

        def expect_response(self, _pred, timeout=60000):
            return _FakeExpect(_FakeResponse())

        async def evaluate(self, script, _arg=None):
            if "disabled" in script:
                return {"found": True, "disabled": False}
            # 模拟点击发布后页面瞬间跳转到正式文章页
            self.url = "https://zhuanlan.zhihu.com/p/2120100748700676725"
            return "发布"

    # 不应抛异常，应通过跳转到 /p/<id> 确认发布成功
    asyncio.run(ZhihuPlatform._click_zhihu_publish(_FakePage(), is_scheduled=False))


def test_expanded_11_platforms_csdn_tags_and_optional_writeback_cols(tmp_path, monkeypatch):
    """验证全部 11 个图文/文章平台注册、CSDN 必填 tags 兜底、支付宝无抓链回写与缺列温和跳过。"""
    expected_keys = {
        "douyin",
        "xiaohongshu",
        "zhihu",
        "baijiahao",
        "kuaishou",
        "toutiao",
        "dayu",
        "csdn",
        "weixin_gzh",
        "weibo",
        "alipay",
        "bilibili",
        "sohu",
    }
    assert set(tb.SUPPORTED_PLATFORMS.keys()) == expected_keys

    db_file = tmp_path / "test_11.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE publish_batches (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                image_material_ids TEXT DEFAULT '[]',
                landscape_cover_material_id TEXT DEFAULT '',
                portrait_cover_material_id TEXT DEFAULT '',
                account_count INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                source TEXT DEFAULT ''
            );
            CREATE TABLE publish_details (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                account_id INTEGER,
                account_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                account_configs TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT NOT NULL DEFAULT '',
                publish_url TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT ''
            );
            """
        )
        conn.commit()
    tb.ensure_tables()

    monkeypatch.setattr(
        tb,
        "_ensure_docimg_material",
        lambda conn, url, code, idx: {
            "material_id": f"m-{idx}",
            "stored_path": f"materials/{idx}.jpg",
            "local_path": str(tmp_path / f"{idx}.jpg"),
            "url_path": f"/api/materials/file/materials/{idx}.jpg",
        },
    )

    # 1) CSDN 无话题时自动给兜底标签，且标题不足 5 字自动补正文首行
    csdn_calls = {}

    class _FakeCsdn:
        def publish_article(self, **kwargs):
            csdn_calls.update(kwargs)
            return True

    monkeypatch.setattr(tb, "get_platform", lambda pid: _FakeCsdn())
    ok, _, _, _ = tb._execute_single_task(
        task={
            "run_id": "r11",
            "row_code": "LYTW001",
            "title": "短标",
            "content": "这是补充的第一行正文内容用于满足最小标题字数",
            "topics_raw": "",
            "images_json": json.dumps(["https://docimg1.docs.qq.com/image/1.jpeg"]),
            "platform": "csdn",
            "account_id": 15,
            "account_name": "CSDN号",
            "account_file": "csdn.json",
        },
        dry_run=False,
        html_layout="interleave",
    )
    assert ok is True
    assert len(csdn_calls["title"]) >= 5
    assert csdn_calls["tags"] == ["经验分享"]

    # 2) 支付宝不支持 list_works 且腾讯文档未建「支付宝发布账号」列时，optional_col 温和跳过并标 done
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status) VALUES ('r12', ?, 0, 1, 'done')",
            (sheet_url,),
        )
        conn.execute(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name,
                 account_file, owner_id, owner_name, detail_id, status, writeback_status, finished_at)
            VALUES ('t-ali', 'r12', ?, 'LYTW001', 'alipay', 12, '支付宝号',
                    'ali.json', 1, '张晓宁', '', 'success', 'pending_account', '2026-12-26T12:30:00')
            """,
            (sheet_url,),
        )
        conn.commit()

    def _fake_write_missing_alipay_col(url, updates):
        results = []
        written = 0
        for u in updates:
            if u["col_header"] == "支付宝发布账号":
                assert u.get("optional_col") is True
                results.append({**u, "ok": True, "skipped_missing_col": True, "error": ""})
            else:
                written += 1
                results.append({**u, "ok": True, "error": ""})
        return {"written": written, "results": results}

    monkeypatch.setattr(tb, "write_cells_by_code", _fake_write_missing_alipay_col)
    res = tb._perform_writeback(sheet_url, run_id="r12")
    assert res["written"] == 2  # 对接销售 + 发布日期
    with tb._connect() as conn:
        t = conn.execute("SELECT writeback_status, writeback_error FROM tencent_batch_tasks WHERE id = 't-ali'").fetchone()
        assert t["writeback_status"] == "done"
        assert t["writeback_error"] == ""


def test_weibo_image_work_text_normalization_and_desc_matching():
    """验证微博图集 <br/> 换行与长文 ...展开 截断后能被 work_stats_sync 准确匹配。"""
    from impl.weibo.platform import WeiboPlatform
    from services.work_stats_sync import _match_work

    detail_desc = (
        "淘宝商品详情页里有个「种草」板块，很多商家没当回事——它其实能提升转化率。\n"
        "但现实是：很多商家要么不会做，要么做了展示不出来。\n"
        "今天一条说清楚问题出在哪，该怎么做。"
    )

    # 场景 1：仅返回 HTML text（含 <br /> 与 <span class="expand">展开</span>）
    mblog_html_only = {
        "mblogid": "Q1a2B3c4D",
        "pic_ids": ["pic001"],
        "created_at": "Sat Dec 26 13:52:00 +0800 2026",
        "text": (
            "淘宝商品详情页里有个「种草」板块，很多商家没当回事——它其实能提升转化率。"
            "<br />但现实是：很多商家要么不会做，要么做了展示不出来。..."
            '<span class="expand">展开</span>'
        ),
        "attitudes_count": 3,
        "comments_count": 1,
        "reposts_count": 0,
    }
    w1 = WeiboPlatform._wb_mblog_to_image_work(mblog_html_only, "8367504526")
    assert w1 is not None
    assert w1["url"] == "https://weibo.com/8367504526/Q1a2B3c4D"
    assert "提升转化率。 但现实是" in w1["title"]
    assert not w1["title"].endswith("...")

    matched = _match_work(
        detail_title="淘宝种草板块，很多商家做了也没用",
        works=[w1],
        work_type="image",
        finished_at="2026-12-26T13:52:10",
        detail_desc=detail_desc,
    )
    assert matched is not None
    assert matched["work_id"] == "Q1a2B3c4D"

    # 场景 2：接口返回 text_raw（含真实 \n 换行）
    mblog_raw = {
        "mblogid": "R9x8Y7z6W",
        "pic_infos": {"p1": {}},
        "created_at": "Sat Dec 26 13:52:00 +0800 2026",
        "text_raw": "淘宝商品详情页里有个「种草」板块，很多商家没当回事——它其实能提升转化率。\n但现实是：很多商家要么不会做...",
        "text": "broken<br/>html",
    }
    w2 = WeiboPlatform._wb_mblog_to_image_work(mblog_raw, "8367504526")
    assert w2 is not None
    matched2 = _match_work(
        detail_title="淘宝种草板块，很多商家做了也没用",
        works=[w2],
        work_type="image",
        finished_at="2026-12-26T13:52:10",
        detail_desc=detail_desc,
    )
    assert matched2 is not None
    assert matched2["work_id"] == "R9x8Y7z6W"



def test_autopilot_pick_next_round_daily_limit_and_rotation(tmp_path, monkeypatch):
    """验证连续自动托管：
    1. 每次只领 1 条内容给 1 个归属人发遍其可用平台
    2. 某账号达到每日上限（1 条/天）后自动跳过此人、轮给下一位
    3. 全员满配额时返回 reason='quota_full'
    4. 重启后默认 running=False（不自动启动）
    """
    db_file = tmp_path / "test_ap.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE user_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type INTEGER NOT NULL,
                filePath TEXT NOT NULL,
                userName TEXT NOT NULL,
                status INTEGER DEFAULT 0,
                avatar TEXT DEFAULT ''
            );
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                owner_type TEXT NOT NULL DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                bound_at TEXT DEFAULT ''
            );
            """
        )
        conn.executemany(
            "INSERT INTO account_owners (id, name, owner_type, sort_order) VALUES (?, ?, ?, ?)",
            [
                (1, "张晓宁", "personal", 1),
                (2, "李四", "personal", 2),
            ],
        )
        for aid, ptype, fp, uname, oid in [
            (11, 3, "a1.json", "张抖音", 1),
            (12, 14, "a2.json", "张知乎", 1),
            (21, 3, "b1.json", "李抖音", 2),
            (22, 14, "b2.json", "李知乎", 2),
        ]:
            conn.execute(
                "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, 1)",
                (aid, ptype, fp, uname),
            )
            conn.execute(
                "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)",
                (aid, oid),
            )
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    today = "2026-12-26"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]
    rows = [
        {"code": "LYTW001", "title": "T1", "content": "C1", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "LYTW002", "title": "T2", "content": "C2", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "LYTW003", "title": "T3", "content": "C3", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
    ]
    cfg = {
        "sheet_url": sheet_url,
        "platforms": ["douyin", "zhihu"],
        "daily_limit": 1,
        "same_owner_interval_min": 1,
        "between_owners_interval_min": 60,
    }

    with tb._connect() as conn:
        # 第 1 轮：领 LYTW001 给 张晓宁（抖音+知乎 2 条）
        p1 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert p1["found"] is True
        assert p1["row_code"] == "LYTW001"
        assert p1["owner_name"] == "张晓宁"
        assert len(p1["items"]) == 2
        # 模拟第 1 轮正式发布成功并落库 + 推进队列
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('r1', ?, 0, 'done')",
            (sheet_url,),
        )
        for idx, it in enumerate(p1["items"]):
            conn.execute(
                """
                INSERT INTO tencent_batch_tasks
                    (id, run_id, sheet_url, row_code, platform, account_id, account_name,
                     account_file, owner_id, owner_name, status, finished_at)
                VALUES (?, 'r1', ?, ?, ?, ?, ?, ?, ?, ?, 'success', ?)
                """,
                (f"t1-{idx}", sheet_url, it["row_code"], it["platform"], it["account_id"], it["account_name"], it["account_file"], it["owner_id"], it["owner_name"], f"{today}T09:05:00"),
            )
        tb._save_fifo_queues(conn, p1["next_queue_ids"])
        conn.commit()

        # 第 2 轮：LYTW001 已发完，领 LYTW002 给 李四
        p2 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert p2["found"] is True
        assert p2["row_code"] == "LYTW002"
        assert p2["owner_name"] == "李四"
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('r2', ?, 0, 'done')",
            (sheet_url,),
        )
        for idx, it in enumerate(p2["items"]):
            conn.execute(
                """
                INSERT INTO tencent_batch_tasks
                    (id, run_id, sheet_url, row_code, platform, account_id, account_name,
                     account_file, owner_id, owner_name, status, finished_at)
                VALUES (?, 'r2', ?, ?, ?, ?, ?, ?, ?, ?, 'success', ?)
                """,
                (f"t2-{idx}", sheet_url, it["row_code"], it["platform"], it["account_id"], it["account_name"], it["account_file"], it["owner_id"], it["owner_name"], f"{today}T10:05:00"),
            )
        tb._save_fifo_queues(conn, p2["next_queue_ids"])
        conn.commit()

        # 第 3 轮：LYTW003 待发，但张晓宁和李四今日上限(1/天)均已满 -> 返回 quota_full
        p3 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert p3["found"] is False
        assert p3["reason"] == "quota_full"

        # 次日配额自动刷新 -> LYTW003 轮回张晓宁
        p4 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str="2026-12-27")
        assert p4["found"] is True
        assert p4["row_code"] == "LYTW003"
        assert p4["owner_name"] == "张晓宁"


def test_toutiao_dismiss_modal_and_block_error(monkeypatch):
    import asyncio
    from impl.toutiao.platform import ToutiaoPlatform

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr("impl.toutiao.platform.asyncio.sleep", _fast_sleep)

    # 1) 可关闭弹窗：先识别并点击关闭图标，第二轮弹窗消失 -> 正常完成
    class _ClosableModalPage:
        def __init__(self):
            self.closed = False

        async def evaluate(self, script):
            if "closeTexts" in script:
                if not self.closed:
                    self.closed = True
                    return {"action": "modal_icon", "label": "close_icon", "summary": "新手创作引导"}
                return None
            return "" if self.closed else "新手创作引导"

    p1 = _ClosableModalPage()
    asyncio.run(ToutiaoPlatform._dismiss_article_guides(p1))
    assert p1.closed is True

    # 2) 不可关闭弹窗：_fill_article_title 应立即抛出带弹窗文案的明确错误，不再卡 30s
    class _FakeBox:
        async def wait_for(self, **kwargs):
            return None

        async def click(self):
            raise AssertionError("遮罩存在时不应强行 click 导致 30s 超时")

    class _FakeLocator:
        first = _FakeBox()

    class _BlockedModalPage:
        def locator(self, _sel):
            return _FakeLocator()

        async def evaluate(self, script):
            if "closeTexts" in script:
                return {"action": "modal_esc", "label": "Escape", "summary": "请先完成实名认证"}
            return "请先完成实名认证"

        class keyboard:
            @staticmethod
            async def press(_key):
                return None

        async def screenshot(self, **kwargs):
            return None

    with pytest.raises(RuntimeError, match="请先完成实名认证"):
        asyncio.run(ToutiaoPlatform._fill_article_title(_BlockedModalPage(), "测试标题"))


def test_zhihu_publish_secondary_confirm_dialog_and_response(monkeypatch):
    import asyncio
    from impl.zhihu.platform import ZhihuPlatform

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr("impl.zhihu.platform.asyncio.sleep", _fast_sleep)

    fake_clock = {"t": 0.0}

    class _FakeLoop:
        def time(self):
            fake_clock["t"] += 2.0
            return fake_clock["t"]

    monkeypatch.setattr("impl.zhihu.platform.asyncio.get_event_loop", lambda: _FakeLoop())

    class _FakeReq:
        method = "POST"

    class _FakeResp:
        url = "https://zhuanlan.zhihu.com/api/v4/content/publish"
        request = _FakeReq()
        status = 200

        async def json(self):
            return {"code": 0}

    class _FakePage:
        def __init__(self):
            self.url = "https://zhuanlan.zhihu.com/p/999/edit"
            self._cb = None
            self.confirm_clicked = False

        def on(self, event, cb):
            if event == "response":
                self._cb = cb

        def remove_listener(self, event, cb):
            self._cb = None

        async def evaluate(self, script, _arg=None):
            if "window.scrollTo" in script:
                return None
            if "disabled: matched[0].disabled" in script:
                return {"found": True, "disabled": False}
            if "dispatchEvent(new PointerEvent" in script:
                return "发布"
            if "Notification-textSection" in script:
                return "确认发布这篇文章？"
            if "确认发布" in script:
                self.confirm_clicked = True
                self.url = "https://zhuanlan.zhihu.com/p/999"
                if self._cb:
                    self._cb(_FakeResp())
                return "确认发布"
            return None

    p = _FakePage()
    asyncio.run(ZhihuPlatform._click_zhihu_publish(p, is_scheduled=False))
    assert p.confirm_clicked is True


def test_zhihu_phone_bind_modal_wait_and_retry_or_timeout(monkeypatch):
    import asyncio
    from impl.zhihu.platform import ZhihuPlatform

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr("impl.zhihu.platform.asyncio.sleep", _fast_sleep)

    class _FakeReq:
        method = "POST"

    class _FakeResp:
        url = "https://zhuanlan.zhihu.com/api/v4/content/publish"
        request = _FakeReq()
        status = 200

        async def json(self):
            return {"code": 0}

    # 场景 1：点击发布后弹出「设置手机号」，等待期间用户绑定完成弹窗消失 -> 自动补点「发布」成功
    class _BindThenSuccessPage:
        def __init__(self):
            self.url = "https://zhuanlan.zhihu.com/p/888/edit"
            self._cb = None
            self.publish_clicks = 0
            self.detect_calls = 0

        def is_closed(self):
            return False

        def on(self, event, cb):
            if event == "response":
                self._cb = cb

        def remove_listener(self, event, cb):
            self._cb = None

        async def evaluate(self, script, _arg=None):
            if "window.scrollTo" in script:
                return None
            if "disabled: matched[0].disabled" in script:
                return {"found": True, "disabled": False}
            if "dispatchEvent(new PointerEvent" in script:
                self.publish_clicks += 1
                if self.publish_clicks >= 2:
                    self.url = "https://zhuanlan.zhihu.com/p/888"
                    if self._cb:
                        self._cb(_FakeResp())
                return "发布"
            if "设置手机号" in script:
                self.detect_calls += 1
                return "设置手机号" if self.detect_calls <= 2 else ""
            return ""

    p1 = _BindThenSuccessPage()
    asyncio.run(ZhihuPlatform._click_zhihu_publish(p1, is_scheduled=False, verify_wait_seconds=60))
    assert p1.publish_clicks == 2

    # 场景 2：点击发布后一直停在「设置手机号」弹窗超过 60s -> 明确报错失败
    fake_clock = {"t": 0.0}

    class _FakeLoop:
        def time(self):
            fake_clock["t"] += 5.0
            return fake_clock["t"]

    monkeypatch.setattr("impl.zhihu.platform.asyncio.get_event_loop", lambda: _FakeLoop())

    class _BindTimeoutPage:
        url = "https://zhuanlan.zhihu.com/p/888/edit"

        def is_closed(self):
            return False

        def on(self, event, cb):
            return None

        def remove_listener(self, event, cb):
            return None

        async def screenshot(self, **kwargs):
            return None

        async def evaluate(self, script, _arg=None):
            if "window.scrollTo" in script:
                return None
            if "disabled: matched[0].disabled" in script:
                return {"found": True, "disabled": False}
            if "dispatchEvent(new PointerEvent" in script:
                return "发布"
            if "设置手机号" in script:
                return "设置手机号"
            return ""

    with pytest.raises(RuntimeError, match="设置手机号.*60s"):
        asyncio.run(
            ZhihuPlatform._click_zhihu_publish(_BindTimeoutPage(), is_scheduled=False, verify_wait_seconds=60)
        )


def test_zhihu_clear_editor_and_single_image_skip_cover(tmp_path, monkeypatch):
    import asyncio
    from impl.zhihu.platform import ZhihuPlatform

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr("impl.zhihu.platform.asyncio.sleep", _fast_sleep)

    # 1) 验证 _clear_zhihu_editor 能通过点击图片删除按钮清掉 Draft.js 残留图片
    class _FakeImgLoc:
        def __init__(self, page):
            self._page = page

        @property
        def first(self):
            return self

        async def count(self):
            return self._page.imgs

        async def click(self, timeout=3000):
            self._page.img_clicked = True

    class _FakeEditorPage:
        def __init__(self):
            self.imgs = 1
            self.img_clicked = False

        def locator(self, _sel):
            return _FakeImgLoc(self)

        class keyboard:
            @staticmethod
            async def press(_key):
                return None

        async def evaluate(self, script):
            if "textLen" in script:
                return {"imgs": self.imgs, "textLen": 0}
            if 'aria-label*="删除"' in script:
                if self.img_clicked:
                    self.imgs = 0
                    return 'button[aria-label*="删除"]'
                return None
            if "querySelectorAll('.public-DraftEditor-content img').length" in script:
                return self.imgs
            return None

    ep = _FakeEditorPage()
    cleared = asyncio.run(ZhihuPlatform._clear_zhihu_editor(ep))
    assert cleared is True
    assert ep.imgs == 0

    # 2) 验证知乎 1 张配图不重复设封面，2 张配图正常设封面
    db_file = tmp_path / "test_zh_cover.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE publish_batches (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                image_material_ids TEXT DEFAULT '[]',
                landscape_cover_material_id TEXT DEFAULT '',
                portrait_cover_material_id TEXT DEFAULT '',
                account_count INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                source TEXT DEFAULT ''
            );
            CREATE TABLE publish_details (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                account_id INTEGER,
                account_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                account_configs TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT NOT NULL DEFAULT '',
                publish_url TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT ''
            );
            """
        )
        conn.commit()
    tb.ensure_tables()

    monkeypatch.setattr(
        tb,
        "_ensure_docimg_material",
        lambda conn, url, code, idx: {
            "material_id": f"m-{idx}",
            "stored_path": f"materials/{idx}.jpg",
            "local_path": str(tmp_path / f"{idx}.jpg"),
            "url_path": f"/api/materials/file/materials/{idx}.jpg",
        },
    )
    monkeypatch.setattr(tb, "prepare_article_cover", lambda p, key: f"COVER:{p}")

    calls = []

    class _FakeZhihu:
        def publish_article(self, **kwargs):
            calls.append(kwargs)
            return True

    monkeypatch.setattr(tb, "get_platform", lambda pid: _FakeZhihu())

    base_task = {
        "run_id": "r-zh",
        "row_code": "LYTW085",
        "title": "测试知乎单图",
        "content": "正文第一段\n正文第二段",
        "topics_raw": "#电商",
        "platform": "zhihu",
        "account_id": 6,
        "account_name": "测试知乎号",
        "account_file": "zh.json",
    }

    # 1 张配图 -> cover_path 为空
    ok1, _, _, _ = tb._execute_single_task(
        {**base_task, "images_json": json.dumps(["https://docimg1.docs.qq.com/image/1.jpeg"])},
        dry_run=False,
        html_layout="interleave",
    )
    assert ok1 is True
    assert calls[-1]["cover_path"] == ""

    # 2 张配图 -> cover_path 正常设置
    ok2, _, _, _ = tb._execute_single_task(
        {
            **base_task,
            "images_json": json.dumps(
                ["https://docimg1.docs.qq.com/image/1.jpeg", "https://docimg2.docs.qq.com/image/2.jpeg"]
            ),
        },
        dry_run=False,
        html_layout="interleave",
    )
    assert ok2 is True
    assert calls[-1]["cover_path"].startswith("COVER:")



def test_xhs_eligibility_keyword_detection_and_pool_summary():
    # 1) 命中外站推广词（含大小写不敏感 加v -> 加V）
    ok1, hit1 = evaluate_xhs_eligibility("淘宝逛逛入口怎么发", "打开千牛后台操作，加v领教程", "#电商拍摄")
    assert ok1 is False
    assert {"淘宝", "逛逛", "千牛", "加V"}.issubset(set(hit1))

    # 2) 泛电商拍摄干货不命中外站词 -> 小红书可发
    ok2, hit2 = evaluate_xhs_eligibility("电商短视频拍摄3步构图法", "用自然光拍产品卖点，转化率提升", "#短视频代拍 #电商拍摄")
    assert ok2 is True
    assert hit2 == []

    # 3) 空词表表示不屏蔽
    ok3, hit3 = evaluate_xhs_eligibility("淘宝逛逛", "京东京麦", "", keywords=[])
    assert ok3 is True and hit3 == []

    # 4) parse_content_rows 正确汇总 2×2 双池统计
    snap = SheetSnapshot(
        url="https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw",
        title="测试表",
        tab_name="图文IP文案",
        doc_id="DQm94TW5idGhQcmxL",
        tab_id="n8rylw",
        file_id="BoxMnbthPrlK",
        rev=1,
        max_row=5,
        max_col=12,
        headers={0: "编号", 1: "内容分类", 6: "改写后文案", 9: "封面标题", 11: "配图1"},
        cells={
            1: {0: ("R1", []), 1: ("软广", []), 6: ("淘宝逛逛怎么发", []), 9: ("淘宝教程", []), 11: (" ", [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}])},
            2: {0: ("R2", []), 1: ("软广", []), 6: ("产品打光3个技巧", []), 9: ("拍摄教程", []), 11: (" ", [{"url": "https://docimg1.docs.qq.com/image/2.jpeg"}])},
            3: {0: ("R3", []), 1: ("硬广", []), 6: ("短视频代拍团队介绍", []), 9: ("专业代拍", []), 11: (" ", [{"url": "https://docimg1.docs.qq.com/image/3.jpeg"}])},
            4: {0: ("R4", []), 1: ("硬广", []), 6: ("京东商品视频代拍", []), 9: ("京东代拍", []), 11: (" ", [{"url": "https://docimg1.docs.qq.com/image/4.jpeg"}])},
        },
    )
    parsed = parse_content_rows(snap)
    assert parsed["xhs_pool_summary"]["personal_ok"] == 1
    assert parsed["xhs_pool_summary"]["personal_blocked"] == 1
    assert parsed["xhs_pool_summary"]["enterprise_ok"] == 1
    assert parsed["xhs_pool_summary"]["enterprise_blocked"] == 1
    assert parsed["xhs_block_keywords"] == list(DEFAULT_XHS_BLOCK_KEYWORDS)
    by_code = {r["code"]: r for r in parsed["rows"]}
    assert by_code["R1"]["xhs_allowed"] is False and "淘宝" in by_code["R1"]["xhs_block_keywords"]
    assert by_code["R2"]["xhs_allowed"] is True


def _init_xhs_dual_pool_db(db_file: Path, owners_spec: list[tuple], accs_spec: list[tuple]) -> None:
    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE user_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type INTEGER NOT NULL,
                filePath TEXT NOT NULL,
                userName TEXT NOT NULL,
                status INTEGER DEFAULT 0,
                avatar TEXT DEFAULT ''
            );
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                owner_type TEXT NOT NULL DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                bound_at TEXT DEFAULT ''
            );
            """
        )
        conn.executemany(
            "INSERT INTO account_owners (id, name, owner_type, sort_order) VALUES (?, ?, ?, ?)",
            owners_spec,
        )
        for aid, ptype, fp, uname, st, oid in accs_spec:
            conn.execute(
                "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, ?)",
                (aid, ptype, fp, uname, st),
            )
            conn.execute(
                "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)",
                (aid, oid),
            )
        conn.commit()


def test_xhs_hard_block_guardrail_in_fifo_and_manual(tmp_path, monkeypatch):
    """无论 auto_fifo（含表格指定销售）还是 manual 模式，命中外站屏蔽词的行绝不生成小红书任务。"""
    db_file = tmp_path / "test_xhs_guard.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[(1, "张三", "personal", 1)],
        accs_spec=[
            (101, 3, "dy.json", "张三抖音", 1, 1),
            (102, 1, "xhs.json", "张三小红书", 1, 1),
        ],
    )
    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]

    rows = [
        {
            "code": "B1",
            "title": "淘宝逛逛教程",
            "content": "打开淘宝千牛后台发布视频",
            "topics_raw": "#电商",
            "content_category": "软广",
            "sales_owner": "张三",
            "images": img,
            "sheet_published": {},
        },
        {
            "code": "G1",
            "title": "产品拍摄打光技巧",
            "content": "三步拍出高质感主图视频",
            "topics_raw": "#电商拍摄",
            "content_category": "软广",
            "sales_owner": "张三",
            "images": img,
            "sheet_published": {},
        },
    ]

    with tb._connect() as conn:
        # 1) auto_fifo + 指定销售
        plan_fifo = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "xiaohongshu"],
            selected_account_ids=[],
            skip_published=True,
            dispatch_mode="auto_fifo",
        )
        b1_plats = [it["platform"] for it in plan_fifo["items"] if it["row_code"] == "B1"]
        g1_plats = [it["platform"] for it in plan_fifo["items"] if it["row_code"] == "G1"]
        assert b1_plats == ["douyin"]
        assert set(g1_plats) == {"douyin", "xiaohongshu"}
        assert any(
            s.get("row_code") == "B1" and s.get("platform") == "xiaohongshu" and "淘宝" in s.get("reason", "")
            for s in plan_fifo["skipped"]
        )

        # 2) manual 广播模式同样严格拦截小红书
        plan_manual = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "xiaohongshu"],
            selected_account_ids=[],
            strategy="broadcast",
            skip_published=False,
            dispatch_mode="manual",
        )
        assert [it["platform"] for it in plan_manual["items"] if it["row_code"] == "B1"] == ["douyin"]
        assert {it["platform"] for it in plan_manual["items"] if it["row_code"] == "G1"} == {"douyin", "xiaohongshu"}


def test_auto_fifo_dual_xhs_pool_balances_clustered_rows(tmp_path, monkeypatch):
    """表格扎堆排列 4 条禁小红书 + 2 条可发小红书时：
    - 有小红书账号的 P1、P2 各均衡分到 1 条可发小红书，不发生偏斜
    - 无小红书账号的 P3 优先消耗禁小红书稿件，不浪费稀缺的小红书可发稿件
    - 小红书可发池耗尽后自动回退到禁小红书池不卡死
    """
    db_file = tmp_path / "test_xhs_balance.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[
            (1, "P1", "personal", 1),
            (2, "P2", "personal", 2),
            (3, "P3无小红书", "personal", 3),
        ],
        accs_spec=[
            (101, 3, "p1_dy.json", "P1抖音", 1, 1),
            (102, 1, "p1_xhs.json", "P1小红书", 1, 1),
            (201, 3, "p2_dy.json", "P2抖音", 1, 2),
            (202, 1, "p2_xhs.json", "P2小红书", 1, 2),
            (301, 3, "p3_dy.json", "P3抖音", 1, 3),
        ],
    )
    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]

    # 刻意将 4 条禁小红书排在最前，2 条可发小红书排在最后
    rows = [
        {"code": f"BLK{i}", "title": f"淘宝逛逛{i}", "content": "打开淘宝发布", "topics_raw": "#电商", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}}
        for i in range(1, 5)
    ] + [
        {"code": f"OK{i}", "title": f"拍摄教程{i}", "content": "自然光打光方法", "topics_raw": "#拍摄", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}}
        for i in range(1, 3)
    ]

    with tb._connect() as conn:
        plan = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "xiaohongshu"],
            selected_account_ids=[],
            skip_published=True,
            dispatch_mode="auto_fifo",
        )

    # 统计每人拿到的 row_code 与小红书任务数
    owner_rows: dict[str, list[str]] = {}
    owner_xhs_tasks: dict[str, int] = {"P1": 0, "P2": 0, "P3无小红书": 0}
    for it in plan["items"]:
        owner = it["owner_name"]
        lst = owner_rows.setdefault(owner, [])
        if it["row_code"] not in lst:
            lst.append(it["row_code"])
        if it["platform"] == "xiaohongshu":
            owner_xhs_tasks[owner] += 1

    # P1、P2 各拿到 1 条 OK 稿 + 1 条 BLK 稿；P3无小红书 只拿 BLK 稿，未浪费任何 OK 稿
    assert owner_xhs_tasks == {"P1": 1, "P2": 1, "P3无小红书": 0}
    assert owner_rows["P1"][0] == "OK1" and owner_rows["P1"][1].startswith("BLK")
    assert owner_rows["P2"][0] == "OK2" and owner_rows["P2"][1].startswith("BLK")
    assert all(code.startswith("BLK") for code in owner_rows["P3无小红书"])
    assert len(owner_rows["P3无小红书"]) == 2
    # 禁小红书稿绝不出现 xiaohongshu 任务
    assert not any(it["row_code"].startswith("BLK") and it["platform"] == "xiaohongshu" for it in plan["items"])


def test_autopilot_dual_xhs_pool_balances_across_rounds(tmp_path, monkeypatch):
    """验证连续自动托管（Auto-Pilot）在多轮调度中：
    1) 首轮跳过扎堆在前的禁小红书行，为队首 P1 取可发小红书行
    2) 当 P1 已有 1 条小红书且上轮为 ok 时，下一轮优先取禁小红书行实现交替
    3) 当 P1 抖音今日已发 1 条但小红书为 0 时，优先补发可发小红书行
    4) 当 P1 小红书今日配额已满而抖音未满时，优先取禁小红书行以把 ok 稿件留给他人
    """
    db_file = tmp_path / "test_ap_xhs.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[(1, "P1", "personal", 1)],
        accs_spec=[
            (101, 3, "p1_dy.json", "P1抖音", 1, 1),
            (102, 1, "p1_xhs.json", "P1小红书", 1, 1),
        ],
    )
    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]
    rows = [
        {"code": "BLK1", "title": "淘宝教程1", "content": "千牛后台操作", "topics_raw": "#电商", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "BLK2", "title": "京东教程2", "content": "京麦后台操作", "topics_raw": "#电商", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "OK1", "title": "拍摄干货1", "content": "产品构图技巧", "topics_raw": "#拍摄", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "OK2", "title": "剪辑干货2", "content": "节奏卡点方法", "topics_raw": "#拍摄", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
    ]
    cfg = {"platforms": ["douyin", "xiaohongshu"], "daily_limit": 2}
    today = "2026-12-26"

    with tb._connect() as conn:
        # 场景 1：全新起步 -> 跳过前面的 BLK1/BLK2，直接挑 OK1
        r1 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert r1["found"] is True
        assert r1["row_code"] == "OK1"
        assert {it["platform"] for it in r1["items"]} == {"douyin", "xiaohongshu"}

        # 持久化第 1 轮已成功（抖音1 + 小红书1）和 last_bucket = ok
        tb._save_owner_last_xhs_bucket(conn, r1["next_owner_last_bucket"])
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('run1', ?, 0, 'done')",
            (sheet_url,),
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, status, finished_at)
            VALUES (?, 'run1', ?, 'OK1', ?, ?, 'acc', 'f.json', 'success', ?)
            """,
            [
                ("t-dy-1", sheet_url, "douyin", 101, f"{today}T10:00:00"),
                ("t-xhs-1", sheet_url, "xiaohongshu", 102, f"{today}T10:01:00"),
            ],
        )
        conn.commit()

        # 场景 2：xhs=1 == other=1 且 last_bucket='ok' -> 本轮优先取 BLK1（仅发抖音，不发小红书）
        r2 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert r2["found"] is True
        assert r2["row_code"] == "BLK1"
        assert [it["platform"] for it in r2["items"]] == ["douyin"]

        # 场景 3：模拟 P1 仅发了 1 条 BLK1 抖音（other=1, xhs=0, last_bucket='blocked'）
        #         表格里未发内容是 [BLK2, OK1, OK2]，仍应跳过 BLK2 优先补发 OK1（含小红书）
        conn.execute("DELETE FROM tencent_batch_tasks WHERE run_id = 'run1'")
        conn.execute(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, status, finished_at)
            VALUES ('t-blk1-dy', 'run1', ?, 'BLK1', 'douyin', 101, 'acc', 'f.json', 'success', ?)
            """,
            (sheet_url, f"{today}T10:05:00"),
        )
        tb._save_owner_last_xhs_bucket(conn, {1: "blocked"})
        conn.commit()
        r3 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert r3["found"] is True
        assert r3["row_code"] == "OK1"
        assert {it["platform"] for it in r3["items"]} == {"douyin", "xiaohongshu"}

        # 场景 4：模拟 P1 小红书已达每日上限 2，抖音仅 1 -> 优先取 BLK2 池，把 OK 稿件留给其他人员
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, status, finished_at)
            VALUES (?, 'run1', ?, ?, 'xiaohongshu', 102, 'acc', 'f.json', 'success', ?)
            """,
            [
                ("t-xhs-a", sheet_url, "PREV1", f"{today}T09:00:00"),
                ("t-xhs-b", sheet_url, "PREV2", f"{today}T09:30:00"),
            ],
        )
        conn.commit()
        r4 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today)
        assert r4["found"] is True
        assert r4["row_code"] == "BLK2"
        assert [it["platform"] for it in r4["items"]] == ["douyin"]


def test_ramp_stage_and_daily_account_quota_lock(tmp_path, monkeypatch):
    """验证 6 天周期阶梯随机配额：
    - 第 1 周（0~5 天）：1~3 篇
    - 第 2 周（6~11 天）：3~4 篇
    - 第 3 周及以上（>=12 天）：4~5 篇
    - 演练记录不计入发送天数
    - 当日首次抽签后落库锁定，同日不跳变，次日重新抽签
    - 同一归属人名下所有平台账号统一共享同一套当日配额与阶段
    """
    import random

    assert tb._compute_ramp_stage(0) == (1, 1, 3)
    assert tb._compute_ramp_stage(5) == (1, 1, 3)
    assert tb._compute_ramp_stage(6) == (2, 3, 4)
    assert tb._compute_ramp_stage(11) == (2, 3, 4)
    assert tb._compute_ramp_stage(12) == (3, 4, 5)
    assert tb._compute_ramp_stage(25) == (5, 4, 5)

    db_file = tmp_path / "test_ramp.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[
            (1, "P1", "personal", 1),
            (2, "P2", "personal", 2),
            (3, "P3", "personal", 3),
        ],
        accs_spec=[
            (101, 3, "a1.json", "P1抖音", 1, 1),
            (104, 1, "a1_xhs.json", "P1小红书", 1, 1),
            (105, 14, "a1_zh.json", "P1知乎", 1, 1),
            (102, 1, "a2.json", "P2小红书", 1, 2),
            (103, 14, "a3.json", "P3知乎", 1, 3),
        ],
    )
    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"

    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('formal', ?, 0, 'done')",
            (sheet_url,),
        )
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('dry', ?, 1, 'done')",
            (sheet_url,),
        )
        # P1 (101/104/105): 仅 101 有 3 天正式 + 5 天演练（演练不计入 -> sent_days=3 -> W1），104/105 历史为 0 天
        for d in range(1, 4):
            conn.execute(
                "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES (?, 'formal', ?, 'C', 'douyin', 101, 'success', ?)",
                (f"101-f-{d}", sheet_url, f"2026-12-{d:02d}T10:00:00"),
            )
        for d in range(10, 15):
            conn.execute(
                "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES (?, 'dry', ?, 'C', 'douyin', 101, 'success', ?)",
                (f"101-d-{d}", sheet_url, f"2026-12-{d:02d}T10:00:00"),
            )
        # P2 (102): 6 天正式（同一天发 2 条也只算 1 天 -> sent_days=6 -> W2）
        for d in range(1, 7):
            for k in range(2):
                conn.execute(
                    "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES (?, 'formal', ?, 'C', 'xiaohongshu', 102, 'success', ?)",
                    (f"102-f-{d}-{k}", sheet_url, f"2026-12-{d:02d}T1{k}:00:00"),
                )
        # P3 (103): 12 天正式（-> sent_days=12 -> W3）
        for d in range(1, 13):
            conn.execute(
                "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES (?, 'formal', ?, 'C', 'zhihu', 103, 'success', ?)",
                (f"103-f-{d}", sheet_url, f"2026-12-{d:02d}T10:00:00"),
            )
        conn.commit()

        today = "2026-12-28"
        q1 = tb._get_or_create_daily_account_quotas(
            conn, [101, 104, 105, 102, 103], today, rng=random.Random(42)
        )
        # P1 名下 3 个平台账号必须完全统一（同 sent_days、同 week_stage、同 daily_limit）
        assert q1[101] == q1[104] == q1[105]
        assert q1[101]["sent_days"] == 3 and q1[101]["week_stage"] == 1
        assert 1 <= q1[101]["daily_limit"] <= 3
        assert q1[102]["sent_days"] == 6 and q1[102]["week_stage"] == 2
        assert 3 <= q1[102]["daily_limit"] <= 4
        assert q1[103]["sent_days"] == 12 and q1[103]["week_stage"] == 3
        assert 4 <= q1[103]["daily_limit"] <= 5

        # 同一天换不同随机种子再次查询，必须返回完全相同的锁定配额
        q1_again = tb._get_or_create_daily_account_quotas(
            conn, [101, 104, 105, 102, 103], today, rng=random.Random(999)
        )
        assert q1_again == q1

        # 当天中途给 P1 新增绑定账号 106，应直接继承 P1 已锁定的当日配额
        conn.execute(
            "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (106, 6, 'a1_bjh.json', 'P1百家号', 1)"
        )
        conn.execute(
            "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (106, 1)"
        )
        conn.commit()
        q1_with_new = tb._get_or_create_daily_account_quotas(
            conn, [101, 104, 105, 106], today, rng=random.Random(123)
        )
        assert q1_with_new[106] == q1[101]

        # 模拟 P1 再补 3 个正式发送天达到 6 天，次日 2026-12-29 全平台应统一升 W2
        for extra_day in ("2026-12-20", "2026-12-21", "2026-12-28"):
            conn.execute(
                "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES (?, 'formal', ?, 'C', 'douyin', 101, 'success', ?)",
                (f"101-e-{extra_day}", sheet_url, f"{extra_day}T11:00:00"),
            )
        conn.commit()
        q_next = tb._get_or_create_daily_account_quotas(
            conn, [101, 104, 105, 106], "2026-12-29", rng=random.Random(7)
        )
        assert q_next[101] == q_next[104] == q_next[105] == q_next[106]
        assert q_next[101]["sent_days"] == 6
        assert q_next[101]["week_stage"] == 2
        assert 3 <= q_next[101]["daily_limit"] <= 4


def test_owner_quota_reconciles_legacy_inconsistent_rows(tmp_path, monkeypatch):
    """验证升级兼容：若数据库当日已存在同人各平台配额不一致的旧记录，读取时自动对齐统一。"""
    db_file = tmp_path / "test_reconcile_quota.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[(1, "张三", "personal", 1)],
        accs_spec=[
            (201, 3, "z_dy.json", "张抖音", 1, 1),
            (202, 1, "z_xhs.json", "张小红书", 1, 1),
            (203, 14, "z_zh.json", "张知乎", 1, 1),
        ],
    )
    tb.ensure_tables()
    today = "2026-12-29"

    with tb._connect() as conn:
        # 模拟旧逻辑写入的同人不同平台配额（3 / 1 / 2）
        conn.execute(
            "INSERT INTO tencent_account_daily_quotas (day, account_id, sent_days, week_stage, min_limit, max_limit, daily_limit, created_at) VALUES (?, 201, 0, 1, 1, 3, 3, '')",
            (today,),
        )
        conn.execute(
            "INSERT INTO tencent_account_daily_quotas (day, account_id, sent_days, week_stage, min_limit, max_limit, daily_limit, created_at) VALUES (?, 202, 0, 1, 1, 3, 1, '')",
            (today,),
        )
        conn.execute(
            "INSERT INTO tencent_account_daily_quotas (day, account_id, sent_days, week_stage, min_limit, max_limit, daily_limit, created_at) VALUES (?, 203, 0, 1, 1, 3, 2, '')",
            (today,),
        )
        conn.commit()

        unified = tb._get_or_create_daily_account_quotas(conn, [201, 202, 203], today)
        assert unified[201] == unified[202] == unified[203]
        assert unified[201]["daily_limit"] == 3

        # 验证前端配额看板中该归属人全部平台上限完全一致
        view = tb._build_today_quota_view(conn, {"quota_mode": "ramp"}, today_str=today)
        assert len(view) == 1
        limits = {a["limit"] for a in view[0]["accounts"]}
        assert limits == {3}


def test_time_window_weighted_random_min_gap_and_fallback_spillover():
    """验证新版按人员+时间段调度规则：
    1. 主时段与备用时段合并为统一时段列表，相邻首尾相接算多个独立时段
    2. 每个人员在任意一个时间段内最多只分配 1 次任务
    3. 第 1 个可用时间段内，每个活跃人员必分配 1 次任务
    4. 其余任务从剩余时间段中随机分配到互不相同的时段
    5. 若第 1 个配置时段已过期，把今天尚未结束的最早时段作为第 1 时段；剩余时段数不足时多余任务记入 unscheduled_count
    """
    import random
    from datetime import datetime

    # 场景 1：3 个时段（06:00-10:00 主、10:00-12:00 备、14:00-16:00 主），4 位人员分别需 [3, 2, 2, 1] 轮
    cfg1 = {
        "time_windows": [{"start": "06:00", "end": "10:00"}, {"start": "14:00", "end": "16:00"}],
        "fallback_windows": [{"start": "10:00", "end": "12:00"}],
        "min_slot_gap_min": 3,
        "between_owners_interval_min": 5,
        "same_account_min_interval_min": 60,
    }
    plans1 = [
        {"owner_id": 1, "owner_name": "张三", "remaining": 3},
        {"owner_id": 2, "owner_name": "李四", "remaining": 2},
        {"owner_id": 3, "owner_name": "王五", "remaining": 2},
        {"owner_id": 4, "owner_name": "赵六", "remaining": 1},
    ]
    res1 = tb._plan_daily_time_slots(
        "2026-12-28",
        datetime(2026, 12, 28, 5, 30, 0),
        plans1,
        cfg1,
        rng=random.Random(123),
    )
    assert res1["total_needed"] == 8
    assert res1["unscheduled_count"] == 0
    assert len(res1["slots"]) == 8

    # 验证第 1 个时段（window_index == 0）全员 4 人必各发 1 次
    w0_owners = [s["owner_id"] for s in res1["slots"] if s["window_index"] == 0]
    assert sorted(w0_owners) == [1, 2, 3, 4]

    # 验证每个人员在任意同一时间段最多出现 1 次，且总次数等于各自 remaining
    by_owner: dict[int, list[int]] = {}
    for s in res1["slots"]:
        by_owner.setdefault(s["owner_id"], []).append(s["window_index"])
    assert sorted(by_owner[1]) == [0, 1, 2]
    assert len(by_owner[2]) == 2 and len(set(by_owner[2])) == 2 and 0 in by_owner[2]
    assert len(by_owner[3]) == 2 and len(set(by_owner[3])) == 2 and 0 in by_owner[3]
    assert by_owner[4] == [0]

    # 验证同一时间段内相邻槽间隔 >= min_slot_gap_min (180s)
    for widx in (0, 1, 2):
        wtimes = sorted(
            datetime.fromisoformat(s["scheduled_at"])
            for s in res1["slots"]
            if s["window_index"] == widx
        )
        for a, b in zip(wtimes, wtimes[1:]):
            assert (b - a).total_seconds() >= 180

    # 场景 2：10:30 启动，第 1 个配置时段 06:00-10:00 已过 -> 10:00-12:00(idx=1) 成为今日第 1 可用时段
    # 共剩 2 个可用时段（idx=1, idx=2），人员需 [3, 2] -> 每人最多排 2 次，第 1 人多余 1 次计入 unscheduled_count
    res2 = tb._plan_daily_time_slots(
        "2026-12-28",
        datetime(2026, 12, 28, 10, 30, 0),
        [
            {"owner_id": 1, "owner_name": "张三", "remaining": 3},
            {"owner_id": 2, "owner_name": "李四", "remaining": 2},
        ],
        cfg1,
        rng=random.Random(99),
    )
    assert len(res2["slots"]) == 4
    assert res2["unscheduled_count"] == 1
    assert sorted(s["owner_id"] for s in res2["slots"] if s["window_index"] == 1) == [1, 2]
    assert sorted(s["owner_id"] for s in res2["slots"] if s["window_index"] == 2) == [1, 2]

    # 场景 3：15:55 启动，仅剩最后时段 14:00-16:00 的 5 分钟（间距3分最多放 2 槽），3 人各需 1 次 -> 放 2 槽、unscheduled=1
    res3 = tb._plan_daily_time_slots(
        "2026-12-28",
        datetime(2026, 12, 28, 15, 55, 0),
        [1, 1, 1],
        cfg1,
        rng=random.Random(5),
    )
    assert len(res3["slots"]) == 2
    assert res3["unscheduled_count"] == 1


def test_autopilot_save_config_validates_window_count_and_overlap(tmp_path, monkeypatch):
    """验证保存托管参数时：
    1. 固定上限模式：daily_limit > 总时间段数（主+备）时返回 400 错误
    2. 6天阶梯随机模式：按最高活跃人员周阶段最大可能篇数（W1=3 / W2=4 / W3+=5）校验，不足时返回 400 错误
    3. 相邻首尾相接的时间段保留为多个独立时段；真正重叠的时间段返回 400 错误
    4. target_owner_id 精确限定单槽仅由绑定人员领稿
    """
    from flask import Flask

    db_file = tmp_path / "test_ap_validate.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[(1, "张三", "personal", 1), (2, "李四", "personal", 2)],
        accs_spec=[
            (11, 3, "a1.json", "张抖音", 1, 1),
            (21, 3, "b1.json", "李抖音", 1, 2),
        ],
    )
    tb.ensure_tables()

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    # 1) 固定上限 4 > 3 个时间段 -> 保存报错
    r1 = client.put(
        "/api/tencent-batch/autopilot/config",
        json={
            "schedule_mode": "time_windows",
            "quota_mode": "fixed",
            "daily_limit": 4,
            "time_windows": [{"start": "08:00", "end": "10:00"}, {"start": "14:00", "end": "16:00"}],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
            "platforms": ["douyin"],
        },
    )
    assert r1.status_code == 400
    assert "大于已配置时间段数量" in r1.get_json()["msg"]

    # 2) 固定上限 3 == 3 个首尾相接的独立时间段 -> 保存成功且不合并相邻时段
    r2 = client.put(
        "/api/tencent-batch/autopilot/config",
        json={
            "schedule_mode": "time_windows",
            "quota_mode": "fixed",
            "daily_limit": 3,
            "time_windows": [{"start": "08:00", "end": "10:00"}, {"start": "12:00", "end": "14:00"}],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
            "platforms": ["douyin"],
        },
    )
    assert r2.status_code == 200
    saved_cfg = r2.get_json()["data"]["config"]
    assert len(saved_cfg["time_windows"]) == 2
    assert len(saved_cfg["fallback_windows"]) == 1

    # 3) 重叠时间段 -> 保存报错
    r3 = client.put(
        "/api/tencent-batch/autopilot/config",
        json={
            "schedule_mode": "time_windows",
            "quota_mode": "fixed",
            "daily_limit": 2,
            "time_windows": [{"start": "08:00", "end": "10:30"}],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
            "platforms": ["douyin"],
        },
    )
    assert r3.status_code == 400
    assert "重叠" in r3.get_json()["msg"]

    # 4) 6天阶梯随机模式：给张三制造 6 天历史发送（升至 W2，最大 4 篇/天），3 个时间段应保存报错，4 个时间段通过
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('r-hist', 'u', 0, 'done')"
        )
        for d in range(1, 7):
            conn.execute(
                "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES (?, 'r-hist', 'u', 'C', 'douyin', 11, 'success', ?)",
                (f"hist-{d}", f"2026-11-{d:02d}T10:00:00"),
            )
        conn.commit()

    r4 = client.put(
        "/api/tencent-batch/autopilot/config",
        json={
            "schedule_mode": "time_windows",
            "quota_mode": "ramp",
            "time_windows": [{"start": "08:00", "end": "10:00"}, {"start": "14:00", "end": "16:00"}],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
            "platforms": ["douyin"],
        },
    )
    assert r4.status_code == 400
    assert "4 次/人" in r4.get_json()["msg"]

    r5 = client.put(
        "/api/tencent-batch/autopilot/config",
        json={
            "schedule_mode": "time_windows",
            "quota_mode": "ramp",
            "time_windows": [
                {"start": "08:00", "end": "10:00"},
                {"start": "12:00", "end": "14:00"},
                {"start": "14:00", "end": "16:00"},
            ],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
            "platforms": ["douyin"],
        },
    )
    assert r5.status_code == 200

    # 5) 验证 target_owner_id 严格限定领稿归属人
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]
    rows = [
        {"code": "C1", "title": "T1", "content": "文案1", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
    ]
    with tb._connect() as conn:
        picked = tb._pick_next_autopilot_round(
            conn,
            sheet_url,
            rows,
            {"platforms": ["douyin"], "quota_mode": "fixed", "daily_limit": 2},
            today_str="2026-12-28",
            target_owner_id=2,
        )
        assert picked["found"] is True
        assert picked["owner_name"] == "李四"


def test_autopilot_same_account_60min_cooldown_from_finished_at(tmp_path, monkeypatch):
    """验证同一账号发完一篇后必须满 60 分钟（按 finished_at 计算）才能发第二篇：
    - 队首人员冷却中时，FIFO 自动先调度下一位未冷却的人员
    - 全员都在冷却中时，返回 reason='account_cooldown' 及最早解禁时间 ready_at
    - 到达 finished_at + 60 分钟后自动解禁
    """
    from datetime import datetime

    db_file = tmp_path / "test_cd.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[(1, "张晓宁", "personal", 1), (2, "李四", "personal", 2)],
        accs_spec=[
            (11, 3, "a1.json", "张抖音", 1, 1),
            (21, 3, "b1.json", "李抖音", 1, 2),
        ],
    )
    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    today = "2026-12-28"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]
    rows = [
        {"code": "C1", "title": "T1", "content": "内容1", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "C2", "title": "T2", "content": "内容2", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "C3", "title": "T3", "content": "内容3", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
    ]
    cfg = {
        "platforms": ["douyin"],
        "quota_mode": "fixed",
        "daily_limit": 3,
        "same_account_min_interval_min": 60,
    }

    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('r1', ?, 0, 'done')",
            (sheet_url,),
        )
        # 张晓宁 08:05:00 发完 C1
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, owner_id, owner_name, status, started_at, finished_at) VALUES ('t1', 'r1', ?, 'C1', 'douyin', 11, '张抖音', 'a1.json', 1, '张晓宁', 'success', ?, ?)",
            (sheet_url, f"{today}T08:00:00", f"{today}T08:05:00"),
        )
        conn.commit()

        # 08:30:00 时：张晓宁刚发完 25 分钟（未满 60 分），即使在队首也应跳过，转给李四
        p1 = tb._pick_next_autopilot_round(
            conn, sheet_url, rows, cfg, today_str=today, now_dt=datetime(2026, 12, 28, 8, 30, 0)
        )
        assert p1["found"] is True
        assert p1["owner_name"] == "李四"
        assert p1["row_code"] == "C2"

        # 李四于 08:35:00 发完 C2
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, owner_id, owner_name, status, started_at, finished_at) VALUES ('t2', 'r1', ?, 'C2', 'douyin', 21, '李抖音', 'b1.json', 2, '李四', 'success', ?, ?)",
            (sheet_url, f"{today}T08:31:00", f"{today}T08:35:00"),
        )
        conn.commit()

        # 09:04:00 时：张晓宁距 08:05:00 仅 59 分钟（按 finished_at 算未满 60 分钟！）、李四仅 29 分钟 -> 全员冷却
        p2 = tb._pick_next_autopilot_round(
            conn, sheet_url, rows, cfg, today_str=today, now_dt=datetime(2026, 12, 28, 9, 4, 0)
        )
        assert p2["found"] is False
        assert p2["reason"] == "account_cooldown"
        assert p2["ready_at"] == "2026-12-28T09:05:00"

        # 09:05:00 时：张晓宁正好满 60 分钟 -> 解禁领取 C3
        p3 = tb._pick_next_autopilot_round(
            conn, sheet_url, rows, cfg, today_str=today, now_dt=datetime(2026, 12, 28, 9, 5, 0)
        )
        assert p3["found"] is True
        assert p3["owner_name"] == "张晓宁"
        assert p3["row_code"] == "C3"


def test_autopilot_config_defaults_jitter_and_schedule_regenerate(tmp_path, monkeypatch):
    """验证默认参数、不同人 5+3 分钟浮动、旧配置平滑升级及今日时间表重排保留已完成槽位。"""
    import random
    from datetime import datetime

    default_cfg = tb._default_autopilot_config()
    assert default_cfg["schedule_mode"] == "time_windows"
    assert default_cfg["quota_mode"] == "ramp"
    assert default_cfg["min_slot_gap_min"] == 3
    assert default_cfg["same_owner_interval_min"] == 1
    assert default_cfg["same_owner_jitter_min"] == 1
    assert default_cfg["between_owners_interval_min"] == 5
    assert default_cfg["between_owners_jitter_min"] == 3
    assert default_cfg["same_account_min_interval_min"] == 60

    # 旧版仅存了 between_owners_interval_min=60 且无 schedule_mode 的配置，自动平滑升级到 5+3 分钟与时间段模式
    upgraded = tb._normalize_autopilot_config({"daily_limit": 2, "between_owners_interval_min": 60})
    assert upgraded["schedule_mode"] == "time_windows"
    assert upgraded["between_owners_interval_min"] == 5
    assert upgraded["between_owners_jitter_min"] == 3

    # 不同人冷却采样应严格落在 [5*60, 8*60] 秒区间内且具随机性
    rng = random.Random(2026)
    samples = [tb._sample_between_owners_cooldown_sec(default_cfg, rng=rng) for _ in range(40)]
    assert all(300.0 <= s <= 480.0 for s in samples)
    assert len({round(s, 2) for s in samples}) > 10

    # 验证今日时间表重排只刷新 pending 槽，保留 done 槽
    db_file = tmp_path / "test_sched.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    _init_xhs_dual_pool_db(
        db_file,
        owners_spec=[(1, "P1", "personal", 1)],
        accs_spec=[(11, 3, "a1.json", "P1抖音", 1, 1)],
    )
    tb.ensure_tables()
    cfg = tb._normalize_autopilot_config(
        {
            "schedule_mode": "time_windows",
            "quota_mode": "fixed",
            "daily_limit": 3,
            "time_windows": [{"start": "06:00", "end": "10:00"}, {"start": "14:00", "end": "16:00"}],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
            "platforms": ["douyin"],
        }
    )
    now = datetime(2026, 12, 28, 7, 0, 0)
    with tb._connect() as conn:
        s1 = tb._ensure_today_schedule(conn, cfg, now_dt=now, force_regenerate=True, rng=random.Random(1))
        assert s1["summary"]["total"] == 3
        first_id = s1["slots"][0]["id"]
        conn.execute(
            "UPDATE tencent_autopilot_daily_slots SET status = 'done', row_code = 'LYTW001', owner_name = 'P1' WHERE id = ?",
            (first_id,),
        )
        # 模拟 1 条已正式成功，剩余配额变 2
        conn.execute("INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('r1', 'u', 0, 'done')")
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, finished_at) VALUES ('t1', 'r1', 'u', 'LYTW001', 'douyin', 11, 'success', '2026-12-28T07:05:00')"
        )
        conn.commit()

        s2 = tb._ensure_today_schedule(
            conn, cfg, now_dt=datetime(2026, 12, 28, 7, 10, 0), force_regenerate=True, rng=random.Random(2)
        )
        assert s2["summary"]["done"] == 1
        assert s2["summary"]["pending"] == 2
        assert any(sl["id"] == first_id and sl["status"] == "done" for sl in s2["slots"])


def test_retry_single_task_endpoint(tmp_path, monkeypatch):
    """验证单条失败任务重试接口：仅重入队目标任务、不影响同批次其他失败任务，并正确处理冲突与边界。"""
    from flask import Flask

    db_file = tmp_path / "test_single_retry.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    tb.ensure_tables()

    enqueued: list[str] = []
    monkeypatch.setattr(tb, "_enqueue_run", lambda run_id: enqueued.append(run_id))

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            """
            INSERT INTO tencent_batch_runs
                (id, sheet_url, status, total_tasks, success_count, failed_count, finished_at)
            VALUES ('run-1', ?, 'done', 3, 1, 2, '2026-12-28T10:00:00')
            """,
            (sheet_url,),
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, status, error_message, started_at, finished_at)
            VALUES (?, 'run-1', ?, ?, ?, ?, ?, ?, '2026-12-28T09:58:00', '2026-12-28T09:59:00')
            """,
            [
                ("t-ok", sheet_url, "C1", "douyin", 1, "success", ""),
                ("t-fail-1", sheet_url, "C1", "xiaohongshu", 2, "failed", "上传超时"),
                ("t-fail-2", sheet_url, "C1", "zhihu", 3, "failed", "登录失效"),
            ],
        )
        conn.commit()

    # 1) 不存在的批次或任务返回 404
    assert client.post("/api/tencent-batch/runs/no-run/tasks/t-fail-1/retry").status_code == 404
    assert client.post("/api/tencent-batch/runs/run-1/tasks/no-task/retry").status_code == 404

    # 2) 非失败/取消任务返回 400
    resp_ok = client.post("/api/tencent-batch/runs/run-1/tasks/t-ok/retry")
    assert resp_ok.status_code == 400
    assert enqueued == []

    # 3) 重试单条失败任务 t-fail-1：仅该条变为 pending，另一条 t-fail-2 仍保持 failed
    resp = client.post("/api/tencent-batch/runs/run-1/tasks/t-fail-1/retry")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["code"] == 200
    assert payload["data"] == {"run_id": "run-1", "task_id": "t-fail-1", "retried": 1}
    assert enqueued == ["run-1"]

    with tb._connect() as conn:
        t_ok = conn.execute("SELECT status FROM tencent_batch_tasks WHERE id = 't-ok'").fetchone()
        t1 = conn.execute(
            "SELECT status, error_message, started_at, finished_at FROM tencent_batch_tasks WHERE id = 't-fail-1'"
        ).fetchone()
        t2 = conn.execute(
            "SELECT status, error_message FROM tencent_batch_tasks WHERE id = 't-fail-2'"
        ).fetchone()
        run_row = conn.execute(
            "SELECT status, success_count, failed_count, finished_at FROM tencent_batch_runs WHERE id = 'run-1'"
        ).fetchone()

    assert t_ok["status"] == "success"
    assert dict(t1) == {"status": "pending", "error_message": "", "started_at": "", "finished_at": ""}
    assert dict(t2) == {"status": "failed", "error_message": "登录失效"}
    assert dict(run_row) == {"status": "queued", "success_count": 1, "failed_count": 1, "finished_at": ""}

    # 4) 当前已有 queued/running 批次时再重试另一条任务返回 409
    resp_conflict = client.post("/api/tencent-batch/runs/run-1/tasks/t-fail-2/retry")
    assert resp_conflict.status_code == 409
    assert enqueued == ["run-1"]


def test_multidevice_workspace_isolation_row_claims_and_slots(tmp_path, monkeypatch):
    """验证 PG17 多设备（各电脑登录不同 workspace_user）核心协作规则：
    1. PC1 与 PC2 的今日时间槽按 worker_id 隔离，重排互不覆盖
    2. PC1 认领 LYTW001 后，PC2 并发选稿自动跳过 LYTW001 领走 LYTW002，绝不重复发
    3. 表格指定对接销售属于 PC2（李四）时，PC1 自动跳过、由 PC2 认领
    4. 批次全失败后 _finalize_run_claims 自动释放认领锁；有成功任务则锁定 done 归属原人员
    """
    import random
    from datetime import datetime, timedelta
    import db as _db

    db_file = tmp_path / "test_multidevice.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT '');
            CREATE TABLE user_info (id INTEGER PRIMARY KEY AUTOINCREMENT, type INTEGER NOT NULL, filePath TEXT NOT NULL, userName TEXT NOT NULL, status INTEGER DEFAULT 0, avatar TEXT DEFAULT '');
            CREATE TABLE account_owners (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, owner_type TEXT NOT NULL DEFAULT 'personal', remark TEXT DEFAULT '', color TEXT DEFAULT '#6366f1', sort_order INTEGER DEFAULT 0, workspace_user TEXT NOT NULL DEFAULT '', created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
            CREATE TABLE account_owner_bindings (account_id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, bound_at TEXT DEFAULT '');
            CREATE TABLE account_workspaces (account_id INTEGER PRIMARY KEY, username TEXT NOT NULL);
            """
        )
        conn.executemany(
            "INSERT INTO account_owners (id, name, owner_type, sort_order, workspace_user) VALUES (?, ?, 'personal', ?, ?)",
            [
                (1, "张三", 1, "PC1"),
                (2, "李四", 1, "PC2"),
            ],
        )
        for aid, ptype, fp, uname, oid, ws in [
            (11, 3, "z_dy.json", "张抖音", 1, "PC1"),
            (21, 3, "l_dy.json", "李抖音", 2, "PC2"),
            (22, 14, "l_zh.json", "李知乎", 2, "PC2"),
        ]:
            conn.execute("INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, 1)", (aid, ptype, fp, uname))
            conn.execute("INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)", (aid, oid))
            conn.execute("INSERT INTO account_workspaces (account_id, username) VALUES (?, ?)", (aid, ws))
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]
    rows = [
        {"code": "R_FOR_LI", "title": "指定李四", "content": "内容A", "topics_raw": "#t", "content_category": "软广", "sales_owner": "李四", "images": img, "sheet_published": {}},
        {"code": "LYTW001", "title": "通用1", "content": "内容1", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
        {"code": "LYTW002", "title": "通用2", "content": "内容2", "topics_raw": "#t", "content_category": "软广", "sales_owner": "", "images": img, "sheet_published": {}},
    ]
    cfg = tb._normalize_autopilot_config(
        {
            "schedule_mode": "time_windows",
            "quota_mode": "fixed",
            "daily_limit": 2,
            "platforms": ["douyin", "zhihu"],
            "time_windows": [{"start": "06:00", "end": "10:00"}],
            "fallback_windows": [{"start": "10:00", "end": "12:00"}],
        }
    )
    now = datetime(2026, 12, 28, 7, 0, 0)
    today = "2026-12-28"

    try:
        with tb._connect() as conn:
            # 1) 两台电脑各自生成独立时间槽，PC2 重排不会删掉 PC1 的槽
            _db.set_workspace_user("PC1")
            s_pc1 = tb._ensure_today_schedule(conn, cfg, now_dt=now, force_regenerate=True, rng=random.Random(1))
            assert s_pc1["summary"]["pending"] == 2
            pc1_slot_ids = {s["id"] for s in s_pc1["slots"]}

            _db.set_workspace_user("PC2")
            s_pc2 = tb._ensure_today_schedule(conn, cfg, now_dt=now, force_regenerate=True, rng=random.Random(2))
            assert s_pc2["summary"]["pending"] == 2

            _db.set_workspace_user("PC1")
            s_pc1_after = tb._load_today_slots(conn, today)
            assert {s["id"] for s in s_pc1_after} == pc1_slot_ids

            # 2) PC1 选稿：自动跳过指定给李四(PC2)的 R_FOR_LI，领走 LYTW001 并原子抢占
            p_pc1 = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today, now_dt=now)
            assert p_pc1["found"] is True
            assert p_pc1["owner_name"] == "张三"
            assert p_pc1["row_code"] == "LYTW001"
            assert tb._claim_row_atomic(conn, sheet_url, "LYTW001", 1, "张三", "PC1@H1", "PC1", "run-pc1", now_dt=now) is True
            conn.commit()

            # 同一时刻 PC2 若想抢 LYTW001 必须被拒绝
            assert tb._claim_row_atomic(conn, sheet_url, "LYTW001", 2, "李四", "PC2@H2", "PC2", "run-pc2", now_dt=now) is False

            # 3) PC2 选稿：优先领走指定给李四的 R_FOR_LI；认领后再选下一篇，自动跳过 PC1 占用的 LYTW001，领走 LYTW002
            _db.set_workspace_user("PC2")
            p_pc2_a = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today, now_dt=now)
            assert p_pc2_a["found"] is True
            assert p_pc2_a["owner_name"] == "李四"
            assert p_pc2_a["row_code"] == "R_FOR_LI"
            assert tb._claim_row_atomic(conn, sheet_url, "R_FOR_LI", 2, "李四", "PC2@H2", "PC2", "run-pc2-a", now_dt=now) is True
            conn.commit()

            p_pc2_b = tb._pick_next_autopilot_round(conn, sheet_url, rows, cfg, today_str=today, now_dt=now)
            assert p_pc2_b["found"] is True
            assert p_pc2_b["row_code"] == "LYTW002"

            # 4) 模拟 PC1 的 run-pc1 全部失败 -> _finalize_run_claims 释放 LYTW001，PC2 可以重新领到
            conn.execute("INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status, worker_id) VALUES ('run-pc1', ?, 0, 'failed', 'PC1@H1')", (sheet_url,))
            conn.execute("INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status) VALUES ('tf1', 'run-pc1', ?, 'LYTW001', 'douyin', 11, 'failed')", (sheet_url,))
            tb._finalize_run_claims(conn, "run-pc1", dry_run=False)
            conn.commit()
            assert "LYTW001" not in tb._load_active_row_claims(conn, sheet_url, now_dt=now)

            # 5) 若租约超时（如机器断电超过 30 分钟），认领锁自动失效不阻塞其他电脑
            assert tb._claim_row_atomic(conn, sheet_url, "LYTW001", 1, "张三", "PC1@H1", "PC1", "run-dead", now_dt=now) is True
            conn.commit()
            after_lease = now + timedelta(minutes=31)
            assert "LYTW001" not in tb._load_active_row_claims(conn, sheet_url, now_dt=after_lease)
    finally:
        _db.clear_workspace_user()


def test_multidevice_shared_sheet_cache_reduces_fetches(tmp_path, monkeypatch):
    """验证共享腾讯文档缓存：3 分钟 TTL 内多台电脑复读缓存不重复发 HTTP，强制刷新或过期后重新拉取。"""
    from datetime import datetime, timedelta
    from services.tencent_sheet import SheetSnapshot

    db_file = tmp_path / "test_cache.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT '')")
        conn.execute("CREATE TABLE publish_details (id TEXT PRIMARY KEY, publish_url TEXT DEFAULT '')")
        conn.commit()
    tb.ensure_tables()

    fetch_count = 0
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"

    def fake_snapshot(_url):
        nonlocal fetch_count
        fetch_count += 1
        return SheetSnapshot(
            url=sheet_url,
            title="图文IP文案",
            tab_name="主表",
            doc_id="DQm94TW5idGhQcmxL",
            tab_id="n8rylw",
            file_id="f1",
            rev=fetch_count,
            max_row=2,
            max_col=5,
            headers={0: "", 1: "封面标题", 2: "改写后文案", 3: "发布的话题文案", 4: "配图1"},
            cells={
                0: {1: ("封面标题", []), 2: ("改写后文案", []), 3: ("发布的话题文案", []), 4: ("配图1", [])},
                1: {
                    0: ("LYTW001", []),
                    1: ("测试标题", []),
                    2: ("淘宝开店指南", []),
                    3: ("#电商", []),
                    4: ("", [{"url": "https://docimg1.docs.qq.com/image/1.jpeg", "width": 800, "height": 800}]),
                },
            },
        )

    monkeypatch.setattr(tb, "load_sheet_snapshot", fake_snapshot)
    t0 = datetime(2026, 12, 28, 10, 0, 0)

    with tb._connect() as conn:
        r1 = tb._load_sheet_rows_cached(conn, sheet_url, ["淘宝"], force_refresh=False, now_dt=t0)
        assert fetch_count == 1
        assert r1["from_cache"] is False
        assert r1["rows"][0]["xhs_allowed"] is False

        # 60 秒后另一台电脑读取，命中共享缓存不发请求，且能用最新屏蔽词动态重算 xhs_allowed
        r2 = tb._load_sheet_rows_cached(conn, sheet_url, [], force_refresh=False, now_dt=t0 + timedelta(seconds=60))
        assert fetch_count == 1
        assert r2["from_cache"] is True
        assert r2["rows"][0]["xhs_allowed"] is True

        # 超过 180 秒 TTL 后自动重新拉取
        r3 = tb._load_sheet_rows_cached(conn, sheet_url, ["淘宝"], force_refresh=False, now_dt=t0 + timedelta(seconds=200))
        assert fetch_count == 2
        assert r3["from_cache"] is False


def test_multidevice_single_writeback_master_node_and_parallel_busy(tmp_path, monkeypatch):
    """验证 PG17 多设备单点回写主节点与按节点隔离的并行判忙。"""
    from contextlib import contextmanager
    import db as _db

    db_file = tmp_path / "test_wb_master.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT '')")
        conn.execute("CREATE TABLE publish_details (id TEXT PRIMARY KEY, publish_url TEXT DEFAULT '')")
        conn.commit()
    tb.ensure_tables()

    def _local_sqlite_connect():
        c = sqlite3.connect(str(db_file), timeout=15)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def _fake_advisory_lock(_name):
        yield True

    # 模拟 PG17 多机模式（底层连本地 tmp SQLite，避免测试触碰远程 PG）
    monkeypatch.setattr(tb, "_connect", _local_sqlite_connect)
    monkeypatch.setattr(_db, "is_postgres", lambda: True)
    monkeypatch.setattr(_db, "advisory_lock", _fake_advisory_lock)
    monkeypatch.setattr(_db, "get_node_id", lambda: "WIN-OFFICE")

    wb_calls: list[str] = []
    monkeypatch.setattr(tb, "_perform_writeback", lambda url, run_id=None: wb_calls.append(url) or {"written": 1, "message": "ok"})
    monkeypatch.setattr(tb, "_auto_wb_paused_auth", False)

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"

    try:
        with tb._connect() as conn:
            # 设 PC1@WIN-OFFICE 为唯一回写主节点
            tb._set_writeback_master_node(conn, "PC1@WIN-OFFICE")
            # 插入一条 PC2 跑完待回写的任务 + 一条 PC1 正在运行的批次
            conn.execute("INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status, worker_id) VALUES ('r-pc2', ?, 0, 1, 'done', 'PC2@WIN-OFFICE')", (sheet_url,))
            conn.execute("INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, writeback_status) VALUES ('t-pc2', 'r-pc2', ?, 'C1', 'douyin', 21, 'success', 'pending_account')", (sheet_url,))
            conn.execute("INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status, worker_id) VALUES ('r-pc1-run', ?, 0, 1, 'running', 'PC1@WIN-OFFICE')", (sheet_url,))
            conn.commit()

            # PC2 不是主节点 -> _is_this_node_writeback_master=False；且 PC1 运行中不阻塞 PC2 并行
            _db.set_workspace_user("PC2")
            is_m2, wid2, master2 = tb._is_this_node_writeback_master(conn)
            assert is_m2 is False and wid2 == "PC2@WIN-OFFICE" and master2 == "PC1@WIN-OFFICE"
            assert tb._find_active_local_run(conn) is None

        # 在 PC2 上执行自动回写巡检 -> 必须跳过不触发回写
        _db.set_workspace_user("PC2")
        tb._auto_writeback_tick()
        assert wb_calls == []

        # 切到 PC1（回写主节点）-> 检测到本机运行中批次，且自动回写巡检会替 PC2 回写腾讯文档
        _db.set_workspace_user("PC1")
        with tb._connect() as conn:
            is_m1, wid1, _ = tb._is_this_node_writeback_master(conn)
            assert is_m1 is True and wid1 == "PC1@WIN-OFFICE"
            assert tb._find_active_local_run(conn)["id"] == "r-pc1-run"
        tb._auto_writeback_tick()
        assert wb_calls == [sheet_url]
    finally:
        _db.clear_workspace_user()


def test_excluded_accounts_per_owner_fifo_autopilot_schedule_and_api(tmp_path, monkeypatch):
    """验证跳过某人的某些账号：覆盖自动 FIFO、连续托管、今日配额/时间表与 PUT /excluded-accounts 接口。"""
    from datetime import datetime
    from flask import Flask

    db_file = tmp_path / "test_excluded_accs.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT '')")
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
        conn.execute(
            """
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                owner_type TEXT DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL
            )
            """
        )
        conn.execute("INSERT INTO account_owners (id, name, owner_type) VALUES (1, '张三', 'personal')")
        conn.execute("INSERT INTO account_owners (id, name, owner_type) VALUES (2, '李四', 'personal')")
        # 张三：抖音(11)、小红书(12)；李四：抖音(21)、小红书(22)
        conn.executemany(
            "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, 1)",
            [
                (11, 3, "dy_z.json", "抖音张三"),
                (12, 1, "xhs_z.json", "小红书张三"),
                (21, 3, "dy_l.json", "抖音李四"),
                (22, 1, "xhs_l.json", "小红书李四"),
            ],
        )
        conn.executemany(
            "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)",
            [(11, 1), (12, 1), (21, 2), (22, 2)],
        )
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    rows = [
        {
            "code": "R_OK",
            "title": "普通拍摄技巧",
            "content": "通用内容不带外站词",
            "topics_raw": "#拍摄",
            "content_category": "软广",
            "sales_owner": "",
            "images": [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}],
        },
        {
            "code": "R_BLK",
            "title": "淘宝运营干货",
            "content": "淘宝店铺怎么优化",
            "topics_raw": "#电商",
            "content_category": "软广",
            "sales_owner": "",
            "images": [{"url": "https://docimg1.docs.qq.com/image/2.jpeg"}],
        },
    ]

    # 1) 仅跳过 张三 的小红书(12)，保留 张三的抖音(11) 以及 李四全部账号(21, 22)
    with tb._connect() as conn:
        tb._save_excluded_account_ids(conn, [12])
        conn.commit()

        # 自动 FIFO：张三因无小红书能力优先拿 R_BLK(仅发抖音)，李四拿 R_OK(发抖音+小红书)
        plan = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "xiaohongshu"],
            selected_account_ids=[],
            dispatch_mode="auto_fifo",
            skip_published=True,
        )
        by_owner_plats: dict[str, list[str]] = {}
        for it in plan["items"]:
            by_owner_plats.setdefault(it["owner_name"], []).append(it["platform"])
        assert by_owner_plats["张三"] == ["douyin"]
        assert sorted(by_owner_plats["李四"]) == ["douyin", "xiaohongshu"]

        # 指定给张三的普通稿（可发小红书），应明确记录「张三」的小红书账号已设为跳过
        designated_row = dict(rows[0], sales_owner="张三")
        plan_des = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=[designated_row],
            selected_platforms=["douyin", "xiaohongshu"],
            selected_account_ids=[],
            dispatch_mode="auto_fifo",
            skip_published=True,
        )
        assert [it["platform"] for it in plan_des["items"]] == ["douyin"]
        assert any("小红书账号已设为跳过" in s.get("reason", "") for s in plan_des["skipped"])

        # 连续自动托管：张三不会发小红书(12)，且优先领 R_BLK 保留 R_OK 给能发小红书的李四
        cfg = tb._load_autopilot_config(conn)
        cfg["platforms"] = ["douyin", "xiaohongshu"]
        cfg["quota_mode"] = "fixed"
        cfg["daily_limit"] = 2
        picked = tb._pick_next_autopilot_round(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            cfg=cfg,
            today_str="2026-12-29",
            now_dt=datetime(2026, 12, 29, 9, 0, 0),
        )
        assert picked["found"] is True
        assert picked["owner_name"] == "张三"
        assert picked["row_code"] == "R_BLK"
        assert [it["account_id"] for it in picked["items"]] == [11]

        # 2) 跳过张三全部账号(11, 12) -> 排程轮数只剩李四(1人 × 2轮)，托管直接跳过张三选李四
        tb._save_excluded_account_ids(conn, [11, 12])
        conn.commit()
        rounds = tb._compute_owner_remaining_rounds(conn, cfg, "2026-12-29")
        assert rounds == [2]
        quota_view = tb._build_today_quota_view(conn, cfg, today_str="2026-12-29")
        zhang_accs = next(o["accounts"] for o in quota_view if o["owner_name"] == "张三")
        assert all(a["excluded"] is True for a in zhang_accs)
        picked2 = tb._pick_next_autopilot_round(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            cfg=cfg,
            today_str="2026-12-29",
            now_dt=datetime(2026, 12, 29, 9, 0, 0),
        )
        assert picked2["found"] is True
        assert picked2["owner_name"] == "李四"
        assert sorted(it["account_id"] for it in picked2["items"]) == [21, 22]

    # 3) HTTP 接口测试：单账号切换、批量切换、全部恢复、/config 同步返回
    test_app = Flask(__name__)
    test_app.register_blueprint(tb.tencent_batch_bp)
    monkeypatch.setattr(tb, "_initialized", True)
    client = test_app.test_client()

    r_cfg = client.get("/api/tencent-batch/config").get_json()
    assert r_cfg["data"]["excluded_account_ids"] == [11, 12]
    zhang_info = next(o for o in r_cfg["data"]["owners"] if o["name"] == "张三")
    assert zhang_info["valid_count"] == 0
    assert zhang_info["excluded_count"] == 2

    # 恢复 11（张三抖音）
    r_one = client.put("/api/tencent-batch/excluded-accounts", json={"account_id": 11, "excluded": False}).get_json()
    assert r_one["code"] == 200
    assert r_one["data"]["excluded_account_ids"] == [12]

    # 批量跳过 21、22（李四全部）
    r_batch = client.put("/api/tencent-batch/excluded-accounts", json={"account_ids": [21, 22], "excluded": True}).get_json()
    assert r_batch["data"]["excluded_account_ids"] == [12, 21, 22]

    # 全部恢复
    r_clear = client.put("/api/tencent-batch/excluded-accounts", json={"excluded_account_ids": []}).get_json()
    assert r_clear["data"]["excluded_account_ids"] == []



def test_only_unpublished_rows_default_and_filtering(tmp_path, monkeypatch):
    """验证「仅发布完全未发布行」默认开启，跳过全部已发与部分已发旧行，且保留指定了销售但未发布的新行。"""
    db_file = tmp_path / "test_unpub.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE user_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type INTEGER NOT NULL,
                filePath TEXT NOT NULL,
                userName TEXT NOT NULL,
                status INTEGER DEFAULT 0,
                avatar TEXT DEFAULT ''
            );
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                owner_type TEXT NOT NULL DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                bound_at TEXT DEFAULT ''
            );
            """
        )
        conn.execute(
            "INSERT INTO account_owners (id, name, owner_type, sort_order) VALUES (1, '张晓宁', 'personal', 1)"
        )
        conn.executemany(
            "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, 1)",
            [
                (101, 3, "dy.json", "张晓宁抖音"),
                (102, 14, "zh.json", "张晓宁知乎"),
            ],
        )
        conn.executemany(
            "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, 1)",
            [(101,), (102,)],
        )
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    img = [{"url": "https://docimg1.docs.qq.com/image/1.jpeg"}]

    # 本地数据库里已有 ROW_DB_PARTIAL 的抖音正式成功记录（知乎未发）
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, status) VALUES ('r-old', ?, 0, 'done')",
            (sheet_url,),
        )
        conn.execute(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, account_name, account_file, status)
            VALUES ('t-old', 'r-old', ?, 'ROW_DB_PARTIAL', 'douyin', 101, '张晓宁抖音', 'dy.json', 'success')
            """,
            (sheet_url,),
        )
        conn.commit()

    rows = [
        # 1) 表格里全部平台已发布 -> 跳过
        {
            "code": "ROW_ALL_DONE",
            "title": "全发",
            "content": "正文1",
            "topics_raw": "#拍摄",
            "content_category": "软广",
            "sales_owner": "张晓宁",
            "images": img,
            "sheet_published": {"douyin": {"url": "https://dy/1"}, "zhihu": {"url": "https://zh/1"}},
        },
        # 2) 表格里部分平台已发布（仅发了抖音，缺知乎）-> 开启 only_unpublished_rows 时跳过
        {
            "code": "ROW_SHEET_PARTIAL",
            "title": "表部分发",
            "content": "正文2",
            "topics_raw": "#拍摄",
            "content_category": "软广",
            "sales_owner": "张晓宁",
            "images": img,
            "sheet_published": {"douyin": {"url": "https://dy/2"}, "zhihu": {"url": ""}},
        },
        # 3) 数据库里部分已发布（仅发了抖音，缺知乎）-> 开启 only_unpublished_rows 时跳过
        {
            "code": "ROW_DB_PARTIAL",
            "title": "库部分发",
            "content": "正文3",
            "topics_raw": "#拍摄",
            "content_category": "软广",
            "sales_owner": "张晓宁",
            "images": img,
            "sheet_published": {},
        },
        # 4) 仅填了对接销售但完全未发布 -> 必须保留并发送全部选中平台
        {
            "code": "ROW_FRESH_DESIGNATED",
            "title": "全新指定",
            "content": "正文4",
            "topics_raw": "#拍摄",
            "content_category": "软广",
            "sales_owner": "张晓宁",
            "images": img,
            "sheet_published": {},
        },
        # 5) 完全未发布且未填销售 -> 必须保留并按 FIFO 分配
        {
            "code": "ROW_FRESH_UNASSIGNED",
            "title": "全新未分配",
            "content": "正文5",
            "topics_raw": "#拍摄",
            "content_category": "软广",
            "sales_owner": "",
            "images": img,
            "sheet_published": {},
        },
    ]

    # 1) 默认配置检查
    ap_cfg = tb._default_autopilot_config(sheet_url)
    assert ap_cfg["only_unpublished_rows"] is True

    with tb._connect() as conn:
        # 2) 自动 FIFO 开启 only_unpublished_rows=True -> 仅发布两条全新行
        plan_fifo = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "zhihu"],
            selected_account_ids=[],
            skip_published=True,
            dispatch_mode="auto_fifo",
            only_unpublished_rows=True,
        )
        codes_fifo = [it["row_code"] for it in plan_fifo["items"]]
        assert set(codes_fifo) == {"ROW_FRESH_DESIGNATED", "ROW_FRESH_UNASSIGNED"}
        assert len(codes_fifo) == 4  # 2 行 × 2 平台

        # 3) 手动模式开启 only_unpublished_rows=True -> 同样跳过部分已发旧行
        plan_manual = tb._build_plan_items(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            selected_platforms=["douyin", "zhihu"],
            selected_account_ids=[101, 102],
            skip_published=True,
            dispatch_mode="manual",
            only_unpublished_rows=True,
        )
        assert {it["row_code"] for it in plan_manual["items"]} == {
            "ROW_FRESH_DESIGNATED",
            "ROW_FRESH_UNASSIGNED",
        }

        # 4) 自动托管默认 only_unpublished_rows=True -> 第一轮应跳过部分已发的 ROW_SHEET_PARTIAL / ROW_DB_PARTIAL，直接选全新行
        picked = tb._pick_next_autopilot_round(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            cfg={**ap_cfg, "platforms": ["douyin", "zhihu"], "quota_mode": "fixed", "daily_limit": 5},
            today_str="2026-12-29",
        )
        assert picked["found"] is True
        assert picked["row_code"] == "ROW_FRESH_DESIGNATED"

        # 5) 关闭 only_unpublished_rows=False -> 恢复优先补发旧行 ROW_SHEET_PARTIAL 的知乎
        picked_backfill = tb._pick_next_autopilot_round(
            conn=conn,
            sheet_url=sheet_url,
            rows=rows,
            cfg={
                **ap_cfg,
                "platforms": ["douyin", "zhihu"],
                "quota_mode": "fixed",
                "daily_limit": 5,
                "only_unpublished_rows": False,
            },
            today_str="2026-12-29",
        )
        assert picked_backfill["found"] is True
        assert picked_backfill["row_code"] == "ROW_SHEET_PARTIAL"
        assert [it["platform"] for it in picked_backfill["items"]] == ["zhihu"]


def test_runs_and_run_detail_isolated_by_workspace_accounts(tmp_path, monkeypatch):
    """验证批量图文运行记录与批次任务详情仅展示当前电脑工作区已绑定账号的任务：
    - 仅含 PC2 账号的批次在 PC1 下不可见，直接查详情返回 404
    - 同时含 PC1 与 PC2 账号的混合批次（例如迁移归属人后的历史批次），PC1 仅看到 PC1 账号的任务与统计数
    - 无绑定账号的 PC3 看到空列表
    - 单条/批量重试也禁止跨工作区重试他人账号任务
    """
    from flask import Flask
    import db as _db

    db_file = tmp_path / "test_runs_ws.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE publish_details (id TEXT PRIMARY KEY, publish_url TEXT DEFAULT '')")
        _db.ensure_workspace_tables(conn)
        conn.executemany(
            "INSERT INTO account_workspaces (account_id, username) VALUES (?, ?)",
            [(11, "PC1"), (21, "PC2")],
        )
        conn.commit()
    tb.ensure_tables()

    enqueued: list[str] = []
    monkeypatch.setattr(tb, "_enqueue_run", lambda rid: enqueued.append(rid))

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.executemany(
            """
            INSERT INTO tencent_batch_runs (id, sheet_url, status, total_tasks, success_count, failed_count, created_at)
            VALUES (?, ?, 'done', ?, ?, ?, ?)
            """,
            [
                ("run-pc1", sheet_url, 1, 1, 0, "2026-12-29T08:00:00"),
                ("run-pc2", sheet_url, 1, 0, 1, "2026-12-29T09:00:00"),
                ("run-mix", sheet_url, 2, 1, 1, "2026-12-29T10:00:00"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, account_name, status)
            VALUES (?, ?, ?, ?, 'douyin', ?, ?, ?)
            """,
            [
                ("t-pc1", "run-pc1", sheet_url, "C1", 11, "PC1号", "success"),
                ("t-pc2", "run-pc2", sheet_url, "C2", 21, "PC2号", "failed"),
                ("t-mix-1", "run-mix", sheet_url, "C3", 11, "PC1号", "success"),
                ("t-mix-2", "run-mix", sheet_url, "C3", 21, "PC2号", "failed"),
            ],
        )
        conn.commit()

    try:
        # 1) PC1 视角：只看到 run-mix 和 run-pc1，看不到 run-pc2；run-mix 只展示 account_id=11
        _db.set_workspace_user("PC1")
        r_list = client.get("/api/tencent-batch/runs").get_json()["data"]
        assert [r["id"] for r in r_list] == ["run-mix", "run-pc1"]
        mix_summary = r_list[0]
        assert mix_summary["total_tasks"] == 1
        assert mix_summary["success_count"] == 1
        assert mix_summary["failed_count"] == 0

        r_mix = client.get("/api/tencent-batch/runs/run-mix").get_json()["data"]
        assert [t["id"] for t in r_mix["tasks"]] == ["t-mix-1"]
        assert r_mix["run"]["total_tasks"] == 1
        assert r_mix["run"]["failed_count"] == 0

        # 直接访问属于 PC2 的批次返回 404
        assert client.get("/api/tencent-batch/runs/run-pc2").status_code == 404
        # PC1 不能重试混合批次中属于 PC2 的失败任务 t-mix-2
        assert client.post("/api/tencent-batch/runs/run-mix/tasks/t-mix-2/retry").status_code == 403
        assert client.post("/api/tencent-batch/runs/run-mix/retry").status_code == 400

        # 2) PC2 视角：只看到 run-mix 和 run-pc2，run-mix 只展示 account_id=21
        _db.set_workspace_user("PC2")
        r_list2 = client.get("/api/tencent-batch/runs").get_json()["data"]
        assert [r["id"] for r in r_list2] == ["run-mix", "run-pc2"]
        r_mix2 = client.get("/api/tencent-batch/runs/run-mix").get_json()["data"]
        assert [t["id"] for t in r_mix2["tasks"]] == ["t-mix-2"]
        assert r_mix2["run"]["total_tasks"] == 1
        assert r_mix2["run"]["failed_count"] == 1
        assert client.get("/api/tencent-batch/runs/run-pc1").status_code == 404

        # 3) PC3（无任何绑定账号）：运行记录为空
        _db.set_workspace_user("PC3")
        assert client.get("/api/tencent-batch/runs").get_json()["data"] == []
    finally:
        _db.clear_workspace_user()


def test_perform_writeback_fills_xhs_account_and_reason_for_high_risk_rows(tmp_path, monkeypatch):
    """验证高风险（禁止发送小红书）图文在回填腾讯文档时：
    1) 自动在「小红书发布账号」回填归属人对应的小红书账号，在「小红书发布链接」写明高风险禁发原因
    2) 同一行多平台（如抖音 + 知乎）都成功时，小红书高风险回填只生成 1 次不重复
    3) 归属人未绑定小红书账号时，账号列兜底填写「{姓名}（未绑定小红书账号）」
    4) 低风险图文或已经正式成功发布过小红书的图文，不写入小红书禁发原因
    """
    db_file = tmp_path / "test_wb_xhs_block.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE publish_details (
                id TEXT PRIMARY KEY,
                publish_url TEXT DEFAULT ''
            );
            CREATE TABLE user_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type INTEGER NOT NULL,
                filePath TEXT NOT NULL,
                userName TEXT NOT NULL,
                status INTEGER DEFAULT 0,
                avatar TEXT DEFAULT ''
            );
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                owner_type TEXT NOT NULL DEFAULT 'personal',
                remark TEXT DEFAULT '',
                color TEXT DEFAULT '#6366f1',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                bound_at TEXT DEFAULT ''
            );
            """
        )
        conn.executemany(
            "INSERT INTO account_owners (id, name, owner_type, sort_order) VALUES (?, ?, 'personal', ?)",
            [
                (1, "张晓宁", 1),
                (2, "李四", 2),
            ],
        )
        # 张晓宁有抖音(101)、知乎(102)、有效小红书(103)、失效小红书(104)
        # 李四只有抖音(201)，无小红书账号
        conn.executemany(
            "INSERT INTO user_info (id, type, filePath, userName, status) VALUES (?, ?, ?, ?, ?)",
            [
                (101, 3, "dy1.json", "抖音号：78033803623", 1),
                (102, 14, "zh1.json", "知乎小宁", 1),
                (103, 1, "xhs1.json", "化妆师-晴天", 1),
                (104, 1, "xhs1_old.json", "旧失效小红书", 0),
                (201, 3, "dy2.json", "李四抖音", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)",
            [(101, 1), (102, 1), (103, 1), (104, 1), (201, 2)],
        )
        conn.commit()

    tb.ensure_tables()
    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status) VALUES ('r-xhs', ?, 0, 1, 'done')",
            (sheet_url,),
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, title, content, topics_raw,
                 platform, account_id, account_name, account_file,
                 owner_id, owner_name, status, writeback_status, finished_at)
            VALUES (?, 'r-xhs', ?, ?, ?, ?, ?, ?, ?, ?, 'f.json', ?, ?, 'success', 'pending_account', '2026-12-29T11:20:00')
            """,
            [
                # R_HIGH: 高风险（含淘宝/逛逛），抖音和知乎都成功 -> 只回填 1 组小红书账号(化妆师-晴天)与禁发原因
                ("t1", sheet_url, "R_HIGH", "淘宝逛逛入口怎么发", "打开淘宝千牛发布", "#电商", "douyin", 101, "抖音号：78033803623", 1, "张晓宁"),
                ("t2", sheet_url, "R_HIGH", "淘宝逛逛入口怎么发", "打开淘宝千牛发布", "#电商", "zhihu", 102, "知乎小宁", 1, "张晓宁"),
                # R_HIGH_NOXHS: 高风险（含京东），归属人李四未绑定小红书账号 -> 兜底填写 李四（未绑定小红书账号） + 禁发原因
                ("t3", sheet_url, "R_HIGH_NOXHS", "京东视频怎么拍", "京麦后台操作", "#电商", "douyin", 201, "李四抖音", 2, "李四"),
                # R_SAFE: 低风险，不应触发小红书禁发回填
                ("t4", sheet_url, "R_SAFE", "产品拍摄打光技巧", "三步拍出高质感主图", "#电商拍摄", "douyin", 101, "抖音号：78033803623", 1, "张晓宁"),
                # R_ALREADY_XHS: 即使含外站词，但本批已真实发布小红书成功 -> 不写禁发原因
                ("t5", sheet_url, "R_ALREADY_XHS", "淘宝逛逛旧稿", "淘宝内容", "#电商", "xiaohongshu", 103, "化妆师-晴天", 1, "张晓宁"),
            ],
        )
        conn.commit()

    captured: dict = {}

    def _fake_write(url, updates):
        captured["url"] = url
        captured["updates"] = updates
        return {"written": len(updates), "results": [{**u, "ok": True, "error": ""} for u in updates]}

    monkeypatch.setattr(tb, "write_cells_by_code", _fake_write)
    res = tb._perform_writeback(sheet_url, run_id="r-xhs")
    assert res["written"] > 0

    updates = captured["updates"]
    xhs_blk_updates = [u for u in updates if u["field"] in ("xhs_blocked_account", "xhs_blocked_url")]

    # R_HIGH 只生成 1 对小红书高风险回填（不因抖音+知乎双平台重复生成）
    r_high_xhs = {u["col_header"]: u for u in xhs_blk_updates if u["row_code"] == "R_HIGH"}
    assert len([u for u in xhs_blk_updates if u["row_code"] == "R_HIGH"]) == 2
    assert r_high_xhs["小红书发布账号"]["value"] == "化妆师-晴天"
    assert r_high_xhs["小红书发布账号"]["preserve_if_exists"] is True
    assert "高风险禁止发送小红书" in r_high_xhs["小红书发布链接"]["value"]
    assert "淘宝" in r_high_xhs["小红书发布链接"]["value"]
    assert "逛逛" in r_high_xhs["小红书发布链接"]["value"]
    assert r_high_xhs["小红书发布链接"]["preserve_if_exists"] is True

    # R_HIGH_NOXHS 归属人无小红书账号时兜底填入归属人标注
    r_noxhs = {u["col_header"]: u for u in xhs_blk_updates if u["row_code"] == "R_HIGH_NOXHS"}
    assert r_noxhs["小红书发布账号"]["value"] == "李四（未绑定小红书账号）"
    assert "高风险禁止发送小红书" in r_noxhs["小红书发布链接"]["value"]
    assert "京东" in r_noxhs["小红书发布链接"]["value"]

    # R_SAFE 与 R_ALREADY_XHS 不应触发小红书禁发回填
    assert not any(u["row_code"] == "R_SAFE" for u in xhs_blk_updates)
    assert not any(u["row_code"] == "R_ALREADY_XHS" for u in xhs_blk_updates)


def test_cancel_and_resume_run_and_slot_sync(tmp_path, monkeypatch):
    """验证批次取消后可整批恢复或单条恢复，同步更新今日时间槽与行认领锁，并拦住多机冲突。"""
    import threading
    from flask import Flask

    db_file = tmp_path / "test_cancel_resume.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    tb.ensure_tables()

    enqueued: list[str] = []
    monkeypatch.setattr(tb, "_enqueue_run", lambda run_id: enqueued.append(run_id))
    monkeypatch.setattr(
        tb,
        "_execute_single_task",
        lambda task, dry_run, html_layout: (True, "", "b-1", f"d-{task['id']}"),
    )

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            """
            INSERT INTO tencent_batch_runs
                (id, sheet_url, status, dry_run, auto_writeback, total_tasks, worker_id, created_at)
            VALUES ('run-c1', ?, 'queued', 0, 0, 2, 'pc-local', '2026-12-29T10:00:00')
            """,
            (sheet_url,),
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, owner_id, owner_name, status, created_at)
            VALUES (?, 'run-c1', ?, 'ROW_C1', ?, ?, 10, '张三', 'pending', '2026-12-29T10:00:00')
            """,
            [
                ("tc-1", sheet_url, "douyin", 1),
                ("tc-2", sheet_url, "zhihu", 2),
            ],
        )
        conn.execute(
            """
            INSERT INTO tencent_autopilot_daily_slots
                (id, day, worker_id, slot_index, scheduled_at, window_type, status, run_id, row_code, owner_name, created_at)
            VALUES ('slot-c1', '2026-12-29', 'default', 1, '2026-12-29T10:00:00', 'primary', 'running', 'run-c1', 'ROW_C1', '张三', '2026-12-29T09:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO tencent_row_claims
                (sheet_url, row_code, owner_id, owner_name, worker_id, workspace_user, run_id, status, claimed_at, lease_expires_at)
            VALUES (?, 'ROW_C1', 10, '张三', 'pc-local', 'default', 'run-c1', 'claimed', '2026-12-29T10:00:00', '2026-12-29T12:00:00')
            """,
            (sheet_url,),
        )
        conn.commit()

    # 1) 取消批次：剩余任务标记 cancelled，时间槽标 skipped，0 成功释放行认领锁
    cancel_ev = threading.Event()
    cancel_ev.set()
    tb._run_batch_worker("run-c1", cancel_ev)

    with tb._connect() as conn:
        run_r = conn.execute("SELECT status, skipped_count FROM tencent_batch_runs WHERE id = 'run-c1'").fetchone()
        slot_r = conn.execute("SELECT status, note FROM tencent_autopilot_daily_slots WHERE id = 'slot-c1'").fetchone()
        claim_r = conn.execute("SELECT status FROM tencent_row_claims WHERE row_code = 'ROW_C1'").fetchone()
    assert dict(run_r) == {"status": "cancelled", "skipped_count": 2}
    assert slot_r["status"] == "skipped"
    assert "cancelled" in slot_r["note"]
    assert claim_r is None

    # 2) 若取消期间被另一台电脑认领了同一篇稿件，恢复应返回 409 防重复发布
    with tb._connect() as conn:
        conn.execute(
            """
            INSERT INTO tencent_row_claims
                (sheet_url, row_code, owner_id, owner_name, worker_id, workspace_user, run_id, status, claimed_at, lease_expires_at)
            VALUES (?, 'ROW_C1', 20, '李四', 'pc-other', 'other', 'run-other', 'claimed', '2026-12-29T10:05:00', '2099-12-29T12:00:00')
            """,
            (sheet_url,),
        )
        conn.commit()
    resp_other = client.post("/api/tencent-batch/runs/run-c1/retry")
    assert resp_other.status_code == 409
    assert enqueued == []

    # 清理冲突认领，继续测试单条恢复与整批恢复
    with tb._connect() as conn:
        conn.execute("DELETE FROM tencent_row_claims WHERE row_code = 'ROW_C1'")
        conn.commit()

    # 3) 单条恢复 tc-1：仅 tc-1 变为 pending，tc-2 仍为 cancelled，时间槽回到 running，重新拿到行锁
    resp_one = client.post("/api/tencent-batch/runs/run-c1/tasks/tc-1/retry")
    assert resp_one.status_code == 200
    assert enqueued == ["run-c1"]
    with tb._connect() as conn:
        st_map = {
            r["id"]: r["status"]
            for r in conn.execute("SELECT id, status FROM tencent_batch_tasks WHERE run_id = 'run-c1'").fetchall()
        }
        slot_r = conn.execute("SELECT status FROM tencent_autopilot_daily_slots WHERE id = 'slot-c1'").fetchone()
        claim_r = conn.execute("SELECT status, run_id FROM tencent_row_claims WHERE row_code = 'ROW_C1'").fetchone()
    assert st_map == {"tc-1": "pending", "tc-2": "cancelled"}
    assert slot_r["status"] == "running"
    assert dict(claim_r) == {"status": "claimed", "run_id": "run-c1"}

    # 执行 tc-1 完成后，再整批恢复剩余的 tc-2 并执行完成
    tb._run_batch_worker("run-c1", threading.Event())
    resp_all = client.post("/api/tencent-batch/runs/run-c1/retry")
    assert resp_all.status_code == 200
    assert resp_all.get_json()["data"]["retried"] == 1

    tb._run_batch_worker("run-c1", threading.Event())
    with tb._connect() as conn:
        run_final = conn.execute(
            "SELECT status, success_count, skipped_count FROM tencent_batch_runs WHERE id = 'run-c1'"
        ).fetchone()
        slot_final = conn.execute(
            "SELECT status, note FROM tencent_autopilot_daily_slots WHERE id = 'slot-c1'"
        ).fetchone()
        claim_final = conn.execute(
            "SELECT status FROM tencent_row_claims WHERE row_code = 'ROW_C1'"
        ).fetchone()
    assert dict(run_final) == {"status": "done", "success_count": 2, "skipped_count": 0}
    assert dict(slot_final) == {"status": "done", "note": ""}
    assert claim_final["status"] == "done"


def test_execute_single_task_writes_workspace_user_and_worker_id(tmp_path, monkeypatch):
    """验证批量图文任务写入 publish_batches / publish_details 时落库 workspace_user 与 worker_id（含后台线程从 account_workspaces 兜底）。"""
    import db as _db

    db_file = tmp_path / "test_exec_ws.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE publish_batches (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                image_material_ids TEXT DEFAULT '[]',
                landscape_cover_material_id TEXT DEFAULT '',
                portrait_cover_material_id TEXT DEFAULT '',
                account_count INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                source TEXT NOT NULL DEFAULT '',
                workspace_user TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE publish_details (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                account_id INTEGER,
                account_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                account_configs TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT DEFAULT '',
                publish_url TEXT DEFAULT '',
                worker_id TEXT DEFAULT '',
                workspace_user TEXT NOT NULL DEFAULT '',
                created_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT ''
            );
            CREATE TABLE account_workspaces (
                account_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL
            );
            INSERT INTO account_workspaces (account_id, username) VALUES (101, 'PC2');
            """
        )
        conn.commit()
    tb.ensure_tables()

    class _FakePlatform:
        def publish_article(self, **kwargs):
            return True

    monkeypatch.setattr(tb, "get_platform", lambda _pid: _FakePlatform())
    monkeypatch.setattr(_db, "ensure_cookie_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(_db, "get_node_id", lambda: "WIN-OFFICE")

    # 模拟 publish-executor 后台线程：线程上下文 workspace_user 为空，靠 account_workspaces 补齐
    _db.clear_workspace_user()
    ok, err, batch_id, detail_id = tb._execute_single_task(
        task={
            "run_id": "run-ws-1",
            "row_code": "WS001",
            "title": "测试标题",
            "content": "测试正文内容",
            "topics_raw": "#话题",
            "images_json": "[]",
            "platform": "zhihu",
            "account_id": 101,
            "account_name": "知乎测试号",
            "account_file": "zhihu_101.json",
            "_run_worker_id": "PC2@WIN-OFFICE",
        },
        dry_run=False,
        html_layout="interleave",
    )
    assert ok is True
    assert err == ""

    with sqlite3.connect(str(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        pb = conn.execute("SELECT workspace_user, source FROM publish_batches WHERE id = ?", (batch_id,)).fetchone()
        pd = conn.execute("SELECT workspace_user, worker_id, status FROM publish_details WHERE id = ?", (detail_id,)).fetchone()
    assert dict(pb) == {"workspace_user": "PC2", "source": "tencent_batch"}
    assert dict(pd) == {"workspace_user": "PC2", "worker_id": "PC2@WIN-OFFICE", "status": "success"}


def test_auto_writeback_tick_retries_transient_failed_with_backoff_and_skips_permanent(tmp_path, monkeypatch):
    """验证 90s 自动补写巡检对瞬时 failed 任务按冷却期自动补试，但跳过「表中未找到」等永久错误。"""
    from contextlib import contextmanager
    import db as _db

    db_file = tmp_path / "test_wb_retry.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT '')")
        conn.execute("CREATE TABLE publish_details (id TEXT PRIMARY KEY, publish_url TEXT DEFAULT '')")
        conn.commit()
    tb.ensure_tables()

    def _local_sqlite_connect():
        c = sqlite3.connect(str(db_file), timeout=15)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def _fake_advisory_lock(_name):
        yield True

    monkeypatch.setattr(tb, "_connect", _local_sqlite_connect)
    monkeypatch.setattr(_db, "is_postgres", lambda: True)
    monkeypatch.setattr(_db, "advisory_lock", _fake_advisory_lock)
    monkeypatch.setattr(_db, "get_node_id", lambda: "WIN-MASTER")
    monkeypatch.setattr(tb, "_auto_wb_paused_auth", False)
    tb._auto_wb_failed_retry_after.clear()

    sheet_transient = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=t1"
    sheet_permanent = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=t2"

    with tb._connect() as conn:
        tb._set_writeback_master_node(conn, "PC1@WIN-MASTER")
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status, worker_id) VALUES ('r1', ?, 0, 1, 'done', 'PC2@WIN-SLAVE')",
            (sheet_transient,),
        )
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, writeback_status, writeback_error) "
            "VALUES ('t1', 'r1', ?, 'C1', 'douyin', 1, 'success', 'failed', '已提交写入但回读未确认')",
            (sheet_transient,),
        )
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status, worker_id) VALUES ('r2', ?, 0, 1, 'done', 'PC2@WIN-SLAVE')",
            (sheet_permanent,),
        )
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status, writeback_status, writeback_error) "
            "VALUES ('t2', 'r2', ?, 'C999', 'douyin', 1, 'success', 'failed', '表中未找到编号 C999')",
            (sheet_permanent,),
        )
        conn.commit()

    calls: list[str] = []

    def _fake_perform(url, run_id=None):
        calls.append(url)
        if len(calls) == 1:
            tb._auto_wb_failed_retry_after[url] = tb.time.time() + 600
            return {"written": 0, "tasks": 1, "failed_tasks": 1, "message": "still failed"}
        with tb._connect() as c:
            c.execute("UPDATE tencent_batch_tasks SET writeback_status = 'done', writeback_error = '' WHERE id = 't1'")
            c.commit()
        tb._auto_wb_failed_retry_after.pop(url, None)
        return {"written": 1, "tasks": 1, "failed_tasks": 0, "message": "ok"}

    monkeypatch.setattr(tb, "_perform_writeback", _fake_perform)

    try:
        _db.set_workspace_user("PC1")
        # 第 1 次巡检：仅重试瞬时失败的 sheet_transient，不触发永久错误的 sheet_permanent
        tb._auto_writeback_tick()
        assert calls == [sheet_transient]

        # 冷却期内第 2 次巡检：不重复刷表
        tb._auto_writeback_tick()
        assert calls == [sheet_transient]

        # 冷却期满后第 3 次巡检：再次自动重试并成功转 done
        tb._auto_wb_failed_retry_after[sheet_transient] = 0.0
        tb._auto_writeback_tick()
        assert calls == [sheet_transient, sheet_transient]
    finally:
        _db.clear_workspace_user()
        tb._auto_wb_failed_retry_after.clear()


def test_manual_writeback_multidevice_slave_queues_for_master_and_master_uses_lock(tmp_path, monkeypatch):
    """验证 PG17 多机模式下手动回写：
    - 未指定主节点时从节点返回 400；
    - 已指定主节点时从节点不拉起本地 Edge，而是触发本机缺链明细同步并将任务入队交由主节点回写；
    - 主节点执行手动回写时受 advisory_lock('tencent_writeback') 保护（冲突返回 409）。
    """
    from contextlib import contextmanager
    from flask import Flask
    import db as _db
    from services import work_stats_sync as wss

    db_file = tmp_path / "test_manual_wb_multi.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT '');
            CREATE TABLE publish_details (id TEXT PRIMARY KEY, publish_url TEXT DEFAULT '');
            CREATE TABLE account_workspaces (account_id INTEGER PRIMARY KEY, username TEXT NOT NULL);
            INSERT INTO account_workspaces (account_id, username) VALUES (11, 'PC1');
            INSERT INTO account_workspaces (account_id, username) VALUES (21, 'PC2');
            INSERT INTO publish_details (id, publish_url) VALUES ('d-pc2-url', 'https://douyin.com/note/21');
            INSERT INTO publish_details (id, publish_url) VALUES ('d-pc2-miss', '');
            """
        )
        conn.commit()
    tb.ensure_tables()

    def _local_sqlite_connect():
        c = sqlite3.connect(str(db_file), timeout=15)
        c.row_factory = sqlite3.Row
        return c

    lock_state = {"acquired": True, "names": []}

    @contextmanager
    def _fake_advisory_lock(name):
        lock_state["names"].append(name)
        yield lock_state["acquired"]

    wb_calls: list[tuple[str, str | None]] = []
    sync_calls: list[list[str] | None] = []

    monkeypatch.setattr(tb, "_connect", _local_sqlite_connect)
    monkeypatch.setattr(_db, "is_postgres", lambda: True)
    monkeypatch.setattr(_db, "advisory_lock", _fake_advisory_lock)
    monkeypatch.setattr(_db, "get_node_id", lambda: "WIN-OFFICE")
    monkeypatch.setattr(tb, "_perform_writeback", lambda url, run_id=None: wb_calls.append((url, run_id)) or {"written": 2, "message": "ok"})
    monkeypatch.setattr(wss, "trigger_sync", lambda detail_ids=None: sync_calls.append(detail_ids) or True)
    monkeypatch.setattr(tb.time, "sleep", lambda _s: None)

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.execute(
            "INSERT INTO tencent_batch_runs (id, sheet_url, dry_run, auto_writeback, status, worker_id, workspace_user) "
            "VALUES ('r-pc2', ?, 0, 0, 'done', 'PC2@WIN-OFFICE', 'PC2')",
            (sheet_url,),
        )
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, detail_id, status, writeback_status, writeback_error) "
            "VALUES ('t-pc2-1', 'r-pc2', ?, 'C1', 'douyin', 21, 'd-pc2-url', 'success', 'failed', 'timeout')",
            (sheet_url,),
        )
        conn.execute(
            "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, detail_id, status, writeback_status, writeback_error) "
            "VALUES ('t-pc2-2', 'r-pc2', ?, 'C2', 'zhihu', 21, 'd-pc2-miss', 'success', 'done', '')",
            (sheet_url,),
        )
        conn.commit()

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    try:
        # 1) 尚未指定主节点时，从节点手动回写返回 400，且不执行本地 _perform_writeback
        _db.set_workspace_user("PC2")
        r_no_master = client.post(
            "/api/tencent-batch/writeback",
            json={"run_id": "r-pc2", "sheet_url": sheet_url, "trigger_sync": False, "include_all_success": True},
        )
        assert r_no_master.status_code == 400
        assert "回写主节点" in r_no_master.get_json()["msg"]
        assert wb_calls == []

        # 2) 指定 PC1 为主节点后，从节点 PC2 点击补写：仅触发缺失链接明细同步 + 标记待主节点回写，不本地跑 Edge
        with tb._connect() as conn:
            tb._set_writeback_master_node(conn, "PC1@WIN-OFFICE")
            conn.commit()

        r_slave = client.post(
            "/api/tencent-batch/writeback",
            json={"run_id": "r-pc2", "sheet_url": sheet_url, "trigger_sync": True, "include_all_success": True},
        )
        assert r_slave.status_code == 200
        body = r_slave.get_json()["data"]
        assert body["queued_for_master"] is True
        assert body["writeback_master_node"] == "PC1@WIN-OFFICE"
        assert body["queued_tasks"] == 2
        assert wb_calls == []
        # d-pc2-url 已在 publish_details 有链接，因此仅针对缺链的 d-pc2-miss 触发同步
        assert sync_calls == [["d-pc2-miss"]]

        with tb._connect() as conn:
            run_row = conn.execute("SELECT auto_writeback FROM tencent_batch_runs WHERE id = 'r-pc2'").fetchone()
            task_rows = {
                r["id"]: (r["writeback_status"], r["publish_url"], r["writeback_error"])
                for r in conn.execute("SELECT id, writeback_status, publish_url, writeback_error FROM tencent_batch_tasks WHERE run_id = 'r-pc2'").fetchall()
            }
        assert run_row["auto_writeback"] == 1
        assert task_rows["t-pc2-1"] == ("pending_url", "https://douyin.com/note/21", "")
        assert task_rows["t-pc2-2"] == ("pending_account", "", "")

        # 3) 切到主节点 PC1：锁被占用返回 409；锁空闲则立刻执行 _perform_writeback
        _db.set_workspace_user("PC1")
        lock_state["acquired"] = False
        r_busy = client.post(
            "/api/tencent-batch/writeback",
            json={"run_id": "r-pc2", "sheet_url": sheet_url, "trigger_sync": False, "include_all_success": False},
        )
        assert r_busy.status_code == 409
        assert wb_calls == []

        lock_state["acquired"] = True
        r_master = client.post(
            "/api/tencent-batch/writeback",
            json={"run_id": "r-pc2", "sheet_url": sheet_url, "trigger_sync": False, "include_all_success": False},
        )
        assert r_master.status_code == 200
        assert wb_calls == [(sheet_url, "r-pc2")]
        assert "tencent_writeback" in lock_state["names"]
    finally:
        _db.clear_workspace_user()


def test_list_runs_attaches_owner_names(tmp_path, monkeypatch):
    """验证 /runs 返回每个批次涉及的归属人员名称（去重保序、兼容存量空字段兜底与工作区隔离）。"""
    from flask import Flask
    import db as _db

    db_file = tmp_path / "test_list_runs_owners.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    monkeypatch.setattr(tb, "_sync_publish_urls_from_details", lambda conn, run_id=None: None)
    monkeypatch.setattr(_db, "is_postgres", lambda: False)
    monkeypatch.setattr(_db, "get_workspace_user", lambda: "")
    monkeypatch.setattr(_db, "get_saved_workspace_user", lambda: "")

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL
            );
            CREATE TABLE account_workspaces (
                account_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL
            );
            INSERT INTO account_owners (id, name) VALUES (1, '张晓宁'), (2, '李四'), (3, '王五');
            INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (101, 1), (102, 2), (103, 3);
            INSERT INTO account_workspaces (account_id, username) VALUES (101, 'pc1'), (102, 'pc2'), (103, 'pc1');
            """
        )
    tb.ensure_tables()

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.executemany(
            """
            INSERT INTO tencent_batch_runs (id, sheet_url, status, created_at)
            VALUES (?, ?, 'done', ?)
            """,
            [
                ("r-multi", sheet_url, "2026-12-29T10:00:00"),
                ("r-fallback", sheet_url, "2026-12-29T09:00:00"),
                ("r-empty", sheet_url, "2026-12-29T08:00:00"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, platform, account_id, owner_name, status)
            VALUES (?, ?, ?, 'C1', ?, ?, ?, 'success')
            """,
            [
                ("t1", "r-multi", sheet_url, "douyin", 101, "张晓宁"),
                ("t2", "r-multi", sheet_url, "xiaohongshu", 101, "张晓宁"),
                ("t3", "r-multi", sheet_url, "zhihu", 102, "李四"),
                ("t4", "r-fallback", sheet_url, "douyin", 103, ""),
                ("t5", "r-empty", sheet_url, "douyin", 999, ""),
            ],
        )
        conn.commit()

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    # 1) 无工作区过滤：去重保序 + 兜底查绑定表 + 未绑定为空串
    resp = client.get("/api/tencent-batch/runs")
    assert resp.status_code == 200
    by_id = {r["id"]: r for r in resp.get_json()["data"]}
    assert by_id["r-multi"]["owner_names"] == "张晓宁、李四"
    assert by_id["r-fallback"]["owner_names"] == "王五"
    assert by_id["r-empty"]["owner_names"] == ""

    # 2) 开启工作区过滤 pc1：仅统计 pc1 账号对应的归属人
    monkeypatch.setattr(_db, "get_workspace_user", lambda: "pc1")
    resp_ws = client.get("/api/tencent-batch/runs")
    assert resp_ws.status_code == 200
    by_id_ws = {r["id"]: r for r in resp_ws.get_json()["data"]}
    assert set(by_id_ws.keys()) == {"r-multi", "r-fallback"}
    assert by_id_ws["r-multi"]["owner_names"] == "张晓宁"
    assert by_id_ws["r-fallback"]["owner_names"] == "王五"


def test_failed_tasks_list_and_retry_by_date(tmp_path, monkeypatch):
    """验证失败任务单日筛选查询、人员名称兜底、工作区隔离以及按日期一键重试跨批次失败任务。"""
    from flask import Flask
    import db as _db

    db_file = tmp_path / "test_failed_by_date.db"
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", True)
    monkeypatch.setattr(_db, "is_postgres", lambda: False)
    monkeypatch.setattr(_db, "get_workspace_user", lambda: "")
    monkeypatch.setattr(_db, "get_saved_workspace_user", lambda: "")

    enqueued: list[str] = []
    monkeypatch.setattr(tb, "_enqueue_run", lambda run_id: enqueued.append(run_id))

    with sqlite3.connect(str(db_file)) as conn:
        conn.executescript(
            """
            CREATE TABLE account_owners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL
            );
            CREATE TABLE account_owner_bindings (
                account_id INTEGER PRIMARY KEY,
                owner_id INTEGER NOT NULL
            );
            CREATE TABLE account_workspaces (
                account_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL
            );
            INSERT INTO account_owners (id, name) VALUES (1, '张晓宁'), (2, '李四');
            INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (101, 1), (102, 2);
            INSERT INTO account_workspaces (account_id, username) VALUES (101, 'pc1'), (102, 'pc2');
            """
        )
    tb.ensure_tables()

    sheet_url = "https://docs.qq.com/sheet/DQm94TW5idGhQcmxL?tab=n8rylw"
    with tb._connect() as conn:
        conn.executemany(
            """
            INSERT INTO tencent_batch_runs
                (id, sheet_url, sheet_title, dry_run, status, total_tasks, success_count, failed_count, created_at, finished_at)
            VALUES (?, ?, '测试文档', 1, 'done', 2, 1, 1, ?, ?)
            """,
            [
                ("r-day1-a", sheet_url, "2026-12-29T09:00:00", "2026-12-29T09:05:00"),
                ("r-day1-b", sheet_url, "2026-12-29T14:00:00", "2026-12-29T14:05:00"),
                ("r-day2", sheet_url, "2026-12-28T10:00:00", "2026-12-28T10:05:00"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO tencent_batch_tasks
                (id, run_id, sheet_url, row_code, title, platform, account_id, account_name, owner_name, status, error_message, created_at, finished_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("t-ok", "r-day1-a", sheet_url, "C1", "成功稿", "douyin", 101, "张抖音", "张晓宁", "success", "", "2026-12-29T09:00:00", "2026-12-29T09:01:00"),
                ("t-f1", "r-day1-a", sheet_url, "C1", "失败稿1", "xiaohongshu", 101, "张小红书", "张晓宁", "failed", "上传失败", "2026-12-29T09:00:00", "2026-12-29T09:02:00"),
                ("t-f2", "r-day1-b", sheet_url, "C2", "失败稿2", "zhihu", 102, "李知乎", "", "failed", "登录过期", "2026-12-29T14:00:00", "2026-12-29T14:03:00"),
                ("t-prev", "r-day2", sheet_url, "C3", "昨天失败稿", "douyin", 101, "张抖音", "张晓宁", "failed", "网络超时", "2026-12-28T10:00:00", "2026-12-28T10:02:00"),
            ],
        )
        conn.commit()

    app = Flask(__name__)
    app.register_blueprint(tb.tencent_batch_bp)
    client = app.test_client()

    # 1) 非法日期返回 400
    assert client.get("/api/tencent-batch/failed-tasks?date=2026/12/29").status_code == 400
    assert client.post("/api/tencent-batch/failed-tasks/retry", json={"date": "bad-date"}).status_code == 400

    # 2) 按单日筛选 2026-12-29：仅返回当天 2 条失败任务，且 t-f2 的空 owner_name 自动兜底为「李四」
    resp = client.get("/api/tencent-batch/failed-tasks?date=2026-12-29")
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["date"] == "2026-12-29"
    assert data["total"] == 2
    assert data["has_active_local_run"] is False
    assert [t["id"] for t in data["tasks"]] == ["t-f2", "t-f1"]
    assert data["tasks"][0]["owner_name"] == "李四"
    assert data["tasks"][1]["owner_name"] == "张晓宁"

    # 3) 工作区过滤 pc1：仅见 pc1 账号的任务 t-f1
    monkeypatch.setattr(_db, "get_workspace_user", lambda: "pc1")
    resp_ws = client.get("/api/tencent-batch/failed-tasks?date=2026-12-29")
    assert [t["id"] for t in resp_ws.get_json()["data"]["tasks"]] == ["t-f1"]
    monkeypatch.setattr(_db, "get_workspace_user", lambda: "")

    # 4) 无失败任务的日期一键重试返回 400
    assert client.post("/api/tencent-batch/failed-tasks/retry", json={"date": "2026-12-20"}).status_code == 400

    # 5) 一键重试 2026-12-29：跨 2 个批次的 t-f1、t-f2 均重置为 pending 并按时间正序入队；昨天 t-prev 不受影响
    resp_retry = client.post("/api/tencent-batch/failed-tasks/retry", json={"date": "2026-12-29"})
    assert resp_retry.status_code == 200
    rdata = resp_retry.get_json()["data"]
    assert rdata["retried"] == 2
    assert rdata["runs"] == 2
    assert rdata["run_ids"] == ["r-day1-a", "r-day1-b"]
    assert enqueued == ["r-day1-a", "r-day1-b"]

    with tb._connect() as conn:
        statuses = {
            r["id"]: (r["status"], r["error_message"])
            for r in conn.execute("SELECT id, status, error_message FROM tencent_batch_tasks").fetchall()
        }
        run_statuses = {
            r["id"]: r["status"]
            for r in conn.execute("SELECT id, status FROM tencent_batch_runs").fetchall()
        }
    assert statuses["t-ok"] == ("success", "")
    assert statuses["t-f1"] == ("pending", "")
    assert statuses["t-f2"] == ("pending", "")
    assert statuses["t-prev"] == ("failed", "网络超时")
    assert run_statuses == {"r-day1-a": "queued", "r-day1-b": "queued", "r-day2": "done"}

    # 6) 已有排队/执行中批次时再点一键重试返回 409
    assert client.post("/api/tencent-batch/failed-tasks/retry", json={"date": "2026-12-28"}).status_code == 409


def test_zhihu_bind_modal_guard_waits_and_protects_escape(monkeypatch):
    """知乎进入发布页及编辑中途出现「设置手机号」弹窗时：暂停等待 60s，绝不按 Escape 误关弹窗。"""
    import asyncio
    from impl.zhihu.platform import ZhihuPlatform

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    # 1) 无弹窗 -> 直接返回 False
    class _CleanPage:
        def is_closed(self):
            return False

        async def evaluate(self, _script, *_args):
            return ""

    assert asyncio.run(
        ZhihuPlatform._wait_for_bind_or_verify_modal_if_present(_CleanPage(), stage="进入发布页")
    ) is False

    # 2) 进入发布页即出现「设置手机号」，轮询 2 次后人工完成关闭 -> 返回 True
    class _RecoverPage:
        def __init__(self):
            self.checks = 0

        def is_closed(self):
            return False

        async def evaluate(self, _script, *_args):
            self.checks += 1
            return "设置手机号" if self.checks <= 2 else ""

    rp = _RecoverPage()
    assert asyncio.run(
        ZhihuPlatform._wait_for_bind_or_verify_modal_if_present(rp, stage="进入发布页", verify_wait_seconds=60)
    ) is True
    assert rp.checks == 3

    # 3) 弹窗持续超过 60s -> 抛出带阶段与 60s 提示的异常
    class _StuckPage:
        def __init__(self):
            self.screenshot_called = False

        def is_closed(self):
            return False

        async def evaluate(self, _script, *_args):
            return "设置手机号"

        async def screenshot(self, **_kwargs):
            self.screenshot_called = True

    now = [0.0]

    class _FakeLoop:
        def time(self):
            now[0] += 25.0
            return now[0]

    monkeypatch.setattr(asyncio, "get_event_loop", lambda: _FakeLoop())
    sp = _StuckPage()
    with pytest.raises(RuntimeError, match=r"进入发布页.*设置手机号.*60s"):
        asyncio.run(
            ZhihuPlatform._wait_for_bind_or_verify_modal_if_present(sp, stage="进入发布页", verify_wait_seconds=60)
        )
    assert sp.screenshot_called is True

    # 4) _wait_modal_closed 超时兜底时检测到「设置手机号」弹窗 -> 绝不按 Escape，改为等待人工关闭
    now[0] = 0.0
    escape_calls = []

    class _ModalClosedProtectPage:
        def __init__(self):
            self.modal_checks = 0

        def is_closed(self):
            return False

        class _Kbd:
            async def press(self, key):
                escape_calls.append(key)

        @property
        def keyboard(self):
            return self._Kbd()

        async def evaluate(self, script, *_args):
            if "Modal-inner" in script:
                return 1  # 弹窗仍在
            if "设置手机号" in script:
                self.modal_checks += 1
                # 第 1 次在 _wait_modal_closed 判定为手机绑定弹窗，第 2~3 次在护卫中等待后关闭
                return "设置手机号" if self.modal_checks <= 2 else ""
            return ""

    mp = _ModalClosedProtectPage()
    asyncio.run(ZhihuPlatform._wait_modal_closed(mp, timeout_s=1))
    assert escape_calls == []
    assert mp.modal_checks == 3

    # 5) _set_zhihu_topics 选完话题后若刚好弹出「设置手机号」 -> 不按 Escape 关弹窗，改为等待关闭
    now[0] = 0.0
    topic_escape_calls = []

    class _FakeTopicInput:
        async def is_visible(self):
            return True

        async def wait_for(self, **_kwargs):
            return None

        async def click(self):
            return None

        async def fill(self, _v):
            return None

        async def press_sequentially(self, _t, **_kwargs):
            return None

    class _FakeLocator:
        def __init__(self, target):
            self.first = target

    class _TopicModalPage:
        def __init__(self):
            self.detect_calls = 0

        def is_closed(self):
            return False

        class _Kbd:
            async def press(self, key):
                topic_escape_calls.append(key)

        @property
        def keyboard(self):
            return self._Kbd()

        def locator(self, _sel):
            return _FakeLocator(_FakeTopicInput())

        async def evaluate(self, script, *_args):
            if "scrollTo" in script:
                return None
            if "设置手机号" in script:
                self.detect_calls += 1
                # 第 1 次进入话题循环时无弹窗；选完话题按 Escape 前(第 2~3 次)弹出，第 4 次人工完成关闭
                if self.detect_calls == 1:
                    return ""
                return "设置手机号" if self.detect_calls <= 3 else ""
            if "querySelectorAll('div, ul')" in script:
                return "电商拍摄"
            if "startsWith('文章话题')" in script:
                return True
            return ""

    tp = _TopicModalPage()
    asyncio.run(ZhihuPlatform._set_zhihu_topics(tp, ["电商拍摄"]))
    assert topic_escape_calls == []
    assert tp.detect_calls == 4


def test_zhihu_batch_image_upload_clears_once_resets_input_and_retries(monkeypatch):
    """知乎正文多图上传：连续传完所有图后仅末尾清空 1 次；同图复传可识别；失败重试会重置 input.value 并保留诊断信息。"""
    import asyncio
    from impl.zhihu.platform import ZhihuPlatform

    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    # 1) 3 张图（含 2 张不同路径但图床同 URL + 1 张重复路径）：不中途清空，仅最后清空 1 次
    clear_calls = []

    async def _fake_clear(page, max_rounds=5):
        clear_calls.append(len(page.editor_imgs))
        page.editor_imgs.clear()
        return True

    monkeypatch.setattr(ZhihuPlatform, "_clear_zhihu_editor", staticmethod(_fake_clear))

    class _BatchUploadPage:
        def __init__(self):
            self.editor_imgs = []
            self.input_resets = 0
            self.upload_calls = []
            self.editor_focused = 0

        def is_closed(self):
            return False

        def locator(self, sel):
            page = self

            class _Loc:
                @property
                def first(self):
                    return self

                async def count(self):
                    return 1

                async def click(self, **_kwargs):
                    page.editor_focused += 1

                async def evaluate(self, script):
                    if "el.value = ''" in script:
                        page.input_resets += 1

                async def set_input_files(self, path):
                    page.upload_calls.append(str(path))
                    if str(path).endswith("1.jpg") or str(path).endswith("2.jpg"):
                        # 模拟同图不同文件名拿到相同知乎图床 URL
                        page.editor_imgs.append("https://picx.zhimg.com/v2-same.jpg")
                    else:
                        page.editor_imgs.append("https://picx.zhimg.com/v2-third.jpg")

            return _Loc()

        async def evaluate(self, script, *_args):
            if "设置手机号" in script:
                return ""
            if "ed.focus()" in script:
                self.editor_focused += 1
                return True
            if "querySelectorAll" in script and ".public-DraftEditor-content img" in script:
                return list(self.editor_imgs)
            return ""

    bp = _BatchUploadPage()
    platform = ZhihuPlatform()
    urls = asyncio.run(
        platform._upload_article_images_to_zhihu(
            bp,
            ["/tmp/1.jpg", "/tmp/2.jpg", "/tmp/3.jpg", "/tmp/1.jpg"],
            per_attempt_timeout=15,
            max_attempts=2,
        )
    )
    assert urls == [
        "https://picx.zhimg.com/v2-same.jpg",
        "https://picx.zhimg.com/v2-same.jpg",
        "https://picx.zhimg.com/v2-third.jpg",
        "https://picx.zhimg.com/v2-same.jpg",
    ]
    # 4 个槽位里有 1 个重复路径复用缓存 -> 只真正上传 3 次、重置 input.value 3 次
    assert len(bp.upload_calls) == 3
    assert bp.input_resets == 3
    assert bp.editor_focused >= 1
    # 仅在全部传完后统一清空 1 次（清空时编辑器里保留了 3 张图）
    assert clear_calls == [3]

    # 2) 第 1 次上传卡在 blob: 超时 -> 第 2 次重试清空残留 + 重置 input.value 后成功
    clear_calls.clear()
    now = [0.0]

    class _FakeLoop:
        def time(self):
            now[0] += 10.0
            return now[0]

    monkeypatch.setattr(asyncio, "get_event_loop", lambda: _FakeLoop())

    class _RetrySuccessPage(_BatchUploadPage):
        def __init__(self):
            super().__init__()
            self.attempts = 0

        def locator(self, sel):
            page = self

            class _Loc:
                @property
                def first(self):
                    return self

                async def count(self):
                    return 1

                async def click(self, **_kwargs):
                    page.editor_focused += 1

                async def evaluate(self, script):
                    if "el.value = ''" in script:
                        page.input_resets += 1

                async def set_input_files(self, path):
                    page.attempts += 1
                    page.upload_calls.append(str(path))
                    if page.attempts == 1:
                        # 首次卡在 blob:
                        page.editor_imgs.append("blob:https://zhuanlan.zhihu.com/stuck")
                    else:
                        page.editor_imgs.append("https://picx.zhimg.com/v2-recovered.jpg")

            return _Loc()

    rsp = _RetrySuccessPage()
    urls2 = asyncio.run(
        platform._upload_article_images_to_zhihu(
            rsp, ["/tmp/retry.jpg"], per_attempt_timeout=15, max_attempts=3
        )
    )
    assert urls2 == ["https://picx.zhimg.com/v2-recovered.jpg"]
    assert rsp.attempts == 2
    assert rsp.input_resets == 2
    # 第 1 次重试前清 1 次卡死 blob + 全部完成后清 1 次
    assert len(clear_calls) == 2

    # 3) 全部重试均卡在 blob: -> 截图并抛出含编辑器图片状态与页面提示的诊断异常
    now[0] = 0.0

    class _AlwaysStuckPage(_BatchUploadPage):
        def __init__(self):
            super().__init__()
            self.screenshot_called = False

        async def screenshot(self, **_kwargs):
            self.screenshot_called = True

        def locator(self, sel):
            page = self

            class _Loc:
                @property
                def first(self):
                    return self

                async def count(self):
                    return 1

                async def click(self, **_kwargs):
                    return None

                async def evaluate(self, script):
                    if "el.value = ''" in script:
                        page.input_resets += 1

                async def set_input_files(self, path):
                    page.upload_calls.append(str(path))
                    page.editor_imgs = ["blob:https://zhuanlan.zhihu.com/always-stuck"]

            return _Loc()

        async def evaluate(self, script, *_args):
            if "Notification-textSection" in script:
                return "图片上传失败，请稍后重试"
            return await super().evaluate(script, *_args)

    asp = _AlwaysStuckPage()
    with pytest.raises(RuntimeError, match=r"图片上传超时\(stuck\.jpg.*blob=1.*图片上传失败"):
        asyncio.run(
            platform._upload_article_images_to_zhihu(
                asp, ["/tmp/stuck.jpg"], per_attempt_timeout=15, max_attempts=2
            )
        )
    assert asp.screenshot_called is True
    assert len(asp.upload_calls) == 2



















