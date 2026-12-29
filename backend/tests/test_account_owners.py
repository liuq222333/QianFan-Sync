# -*- coding: utf-8 -*-
"""账号拥有者（人员）管理与一对一绑定、以及与批量图文配置联动的单元测试。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from flask import Flask

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from blueprints import owners_bp as obp
from blueprints import tencent_image_batch as tb


def _make_test_app(tmp_path, monkeypatch):
    db_file = tmp_path / "owners_test.db"
    monkeypatch.setattr(obp, "DB_PATH", db_file)
    monkeypatch.setattr(obp, "_initialized", False)
    monkeypatch.setattr(tb, "DB_PATH", db_file)
    monkeypatch.setattr(tb, "_initialized", False)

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
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.executemany(
            "INSERT INTO user_info (type, filePath, userName, status) VALUES (?, ?, ?, ?)",
            [
                (3, "dy1.json", "抖音测试1", 1),
                (14, "zh1.json", "知乎测试1", 1),
                (1, "xhs1.json", "小红书失效", 0),
                (6, "bjh1.json", "百家号测试1", 1),
            ],
        )
        conn.commit()

    app = Flask(__name__)
    app.register_blueprint(obp.owners_bp)
    app.register_blueprint(tb.tencent_batch_bp)
    return app, db_file


def test_owner_crud_and_exclusive_binding(tmp_path, monkeypatch):
    app, db_file = _make_test_app(tmp_path, monkeypatch)
    client = app.test_client()

    # 1. 创建两位人员（含个人/企业属性与非法属性校验）
    r1 = client.post("/api/owners", json={"name": "张三", "owner_type": "personal", "remark": "华东运营"})
    assert r1.status_code == 200
    assert r1.get_json()["data"]["owner_type"] == "personal"
    zhang_id = r1.get_json()["data"]["id"]

    r2 = client.post("/api/owners", json={"name": "星辰传媒", "owner_type": "enterprise", "remark": "MCN企业主体"})
    assert r2.status_code == 200
    assert r2.get_json()["data"]["owner_type"] == "enterprise"
    li_id = r2.get_json()["data"]["id"]

    # 非法属性应拒绝
    r_bad = client.post("/api/owners", json={"name": "非法", "owner_type": "unknown"})
    assert r_bad.status_code == 400

    # 修改人员属性（个人 -> 企业 -> 个人）
    ru = client.put(f"/api/owners/{zhang_id}", json={"name": "张三", "owner_type": "enterprise", "remark": "华东运营"})
    assert ru.status_code == 200
    assert ru.get_json()["data"]["owner_type"] == "enterprise"
    ru2 = client.put(f"/api/owners/{zhang_id}", json={"name": "张三", "owner_type": "personal", "remark": "华东运营"})
    assert ru2.status_code == 200
    assert ru2.get_json()["data"]["owner_type"] == "personal"

    # 重名应拒绝
    r_dup = client.post("/api/owners", json={"name": "张三"})
    assert r_dup.status_code == 400

    # 2. 绑定账号 1、2、3 给张三
    rb = client.put(f"/api/owners/{zhang_id}/accounts", json={"account_ids": [1, 2, 3]})
    assert rb.status_code == 200
    assert rb.get_json()["data"]["bound_count"] == 3

    info = client.get("/api/owners").get_json()["data"]
    assert info["unbound_count"] == 1
    assert info["bindings"]["1"]["owner_id"] == zhang_id
    zhang = next(o for o in info["owners"] if o["id"] == zhang_id)
    assert zhang["account_count"] == 3
    assert zhang["invalid_count"] == 1  # 账号 3 status=0

    # 3. 严格一对一：把账号 2 转移给李四后，张三只剩 2 个，李四变成 1 个
    rt = client.put("/api/accounts/2/owner", json={"owner_id": li_id})
    assert rt.status_code == 200
    info2 = client.get("/api/owners").get_json()["data"]
    assert info2["bindings"]["2"]["owner_id"] == li_id
    assert next(o for o in info2["owners"] if o["id"] == zhang_id)["account_count"] == 2
    assert next(o for o in info2["owners"] if o["id"] == li_id)["account_count"] == 1

    # 4. 校验 /api/tencent-batch/config 联动返回 owner_id / owner_name / owner_type 和 owners 统计
    cfg = client.get("/api/tencent-batch/config").get_json()["data"]
    assert cfg["unbound_count"] == 1
    dy_acc = cfg["accounts_by_platform"]["douyin"][0]
    assert dy_acc["owner_id"] == zhang_id
    assert dy_acc["owner_name"] == "张三"
    assert dy_acc["owner_type"] == "personal"
    zh_acc = cfg["accounts_by_platform"]["zhihu"][0]
    assert zh_acc["owner_id"] == li_id
    assert zh_acc["owner_name"] == "星辰传媒"
    assert zh_acc["owner_type"] == "enterprise"

    # 5. 删除人员：仅解绑账号，不删除 user_info
    rd = client.delete(f"/api/owners/{zhang_id}")
    assert rd.status_code == 200
    assert rd.get_json()["data"]["unbound_accounts"] == 2

    with sqlite3.connect(str(db_file)) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM user_info").fetchone()[0]
    assert cnt == 4  # 所有平台账号完好保留

    info3 = client.get("/api/owners").get_json()["data"]
    assert info3["unbound_count"] == 3
    assert "1" not in info3["bindings"]
    assert info3["bindings"]["2"]["owner_id"] == li_id


def test_transfer_owner_workspace_migrates_accounts_cookies_and_batch_state(tmp_path, monkeypatch):
    """验证归属人跨电脑工作区整体迁移：
    1. 校验目标工作区存在、不允许同区迁移、存在在途任务时拦截 409
    2. 原子迁移 account_owners.workspace_user 与名下所有 account_workspaces.username
    3. 自动将本机最新 Cookie 写入 account_cookies 供目标电脑拉取
    4. 迁移 FIFO 队列与小红书双池桶记录，并清理源/目标今日 pending 时间槽（保留 done 槽）
    """
    import json
    from datetime import datetime
    import db as _db

    app, db_file = _make_test_app(tmp_path, monkeypatch)
    client = app.test_client()

    # 准备隔离的本地 cookiesFile 目录
    fake_base = tmp_path / "data"
    cookies_dir = fake_base / "cookiesFile"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    (cookies_dir / "dy1.json").write_text('{"cookies": [{"name": "sid", "value": "dy-ok"}]}', encoding="utf-8")
    (cookies_dir / "zh1.json").write_text('{"cookies": [{"name": "z_c0", "value": "zh-ok"}]}', encoding="utf-8")
    monkeypatch.setattr(obp, "BASE_DIR", fake_base)
    monkeypatch.setattr(_db, "BASE_DIR", fake_base)

    obp.ensure_owner_tables()
    tb.ensure_tables()
    today = datetime.now().strftime("%Y-%m-%d")

    try:
        with sqlite3.connect(str(db_file)) as conn:
            _db.ensure_workspace_tables(conn)
            conn.executemany(
                "INSERT INTO app_users (username, created_at, last_login_at) VALUES (?, '2026-12-28', '2026-12-28')",
                [("PC1",), ("PC2",)],
            )
            # 在 PC1 创建张三并绑定 1(抖音)、2(知乎)；创建另一人王五在 PC1、李四在 PC2
            conn.executemany(
                "INSERT INTO account_owners (id, name, owner_type, workspace_user) VALUES (?, ?, 'personal', ?)",
                [(10, "张三", "PC1"), (11, "王五", "PC1"), (20, "李四", "PC2")],
            )
            conn.executemany(
                "INSERT INTO account_owner_bindings (account_id, owner_id) VALUES (?, ?)",
                [(1, 10), (2, 10), (4, 11)],
            )
            conn.executemany(
                "INSERT INTO account_workspaces (account_id, username) VALUES (?, ?)",
                [(1, "PC1"), (2, "PC1"), (4, "PC1")],
            )
            # 预置 FIFO、双池记录与今日时间槽
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                [
                    ("tencent_batch_fifo_personal::PC1", json.dumps([10, 11])),
                    ("tencent_batch_fifo_personal::PC2", json.dumps([20])),
                    ("tencent_batch_owner_last_xhs_bucket::PC1", json.dumps({"10": "ok", "11": "blocked"})),
                ],
            )
            conn.executemany(
                """
                INSERT INTO tencent_autopilot_daily_slots
                    (id, day, worker_id, slot_index, scheduled_at, window_type, status)
                VALUES (?, ?, ?, ?, ?, 'primary', ?)
                """,
                [
                    ("s-pc1-done", today, "PC1", 1, f"{today}T08:00:00", "done"),
                    ("s-pc1-pend", today, "PC1", 2, f"{today}T15:00:00", "pending"),
                    ("s-pc2-pend", today, "PC2", 1, f"{today}T15:30:00", "pending"),
                ],
            )
            # 插入一条张三抖音的在途 running 任务
            conn.execute(
                "INSERT INTO tencent_batch_tasks (id, run_id, sheet_url, row_code, platform, account_id, status) VALUES ('t-busy', 'r1', 'u', 'C1', 'douyin', 1, 'running')"
            )
            conn.commit()

        _db.set_workspace_user("PC1")

        # 1) 目标工作区不存在 -> 404
        assert client.post("/api/owners/10/transfer", json={"target_workspace": "PC_NONE"}).status_code == 404
        # 2) 同工作区 -> 400
        assert client.post("/api/owners/10/transfer", json={"target_workspace": "PC1"}).status_code == 400
        # 3) 有在途任务 -> 409 拦截
        assert client.post("/api/owners/10/transfer", json={"target_workspace": "PC2"}).status_code == 409

        # 标记在途任务完成 -> 再次迁移成功
        with sqlite3.connect(str(db_file)) as conn:
            conn.execute("UPDATE tencent_batch_tasks SET status = 'success' WHERE id = 't-busy'")
            conn.commit()

        resp = client.post("/api/owners/10/transfer", json={"target_workspace": "PC2"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["data"]["from_workspace"] == "PC1"
        assert body["data"]["target_workspace"] == "PC2"
        assert body["data"]["transferred_accounts"] == 2
        assert body["data"]["synced_cookies"] == 2

        with sqlite3.connect(str(db_file)) as conn:
            conn.row_factory = sqlite3.Row
            # 归属人已切到 PC2
            o = conn.execute("SELECT workspace_user FROM account_owners WHERE id = 10").fetchone()
            assert o["workspace_user"] == "PC2"
            # 名下账号 1、2 已切到 PC2；王五的账号 4 仍在 PC1
            ws_map = {
                r["account_id"]: r["username"]
                for r in conn.execute("SELECT account_id, username FROM account_workspaces").fetchall()
            }
            assert ws_map == {1: "PC2", 2: "PC2", 4: "PC1"}
            # 本地 Cookie 已同步入库 account_cookies
            cookies = {
                r["file_path"]: r["cookie_json"]
                for r in conn.execute("SELECT file_path, cookie_json FROM account_cookies").fetchall()
            }
            assert "dy-ok" in cookies["dy1.json"]
            assert "zh-ok" in cookies["zh1.json"]
            # FIFO 与双池记录已搬运
            s_map = {r["key"]: json.loads(r["value"]) for r in conn.execute("SELECT key, value FROM settings").fetchall()}
            assert s_map["tencent_batch_fifo_personal::PC1"] == [11]
            assert s_map["tencent_batch_fifo_personal::PC2"] == [20, 10]
            assert s_map["tencent_batch_owner_last_xhs_bucket::PC1"] == {"11": "blocked"}
            assert s_map["tencent_batch_owner_last_xhs_bucket::PC2"] == {"10": "ok"}
            # 今日 pending 槽已清空（PC1 与 PC2），done 槽保留
            slots = [dict(r) for r in conn.execute("SELECT id, status FROM tencent_autopilot_daily_slots").fetchall()]
            assert slots == [{"id": "s-pc1-done", "status": "done"}]
    finally:
        _db.clear_workspace_user()


def test_create_context_sync_syncs_cookies_with_db(tmp_path, monkeypatch):
    """验证同步浏览器入口 create_context_sync 会自动拉取和回写 PG17 Cookie。"""
    import db as _db
    import conf as _conf
    from impl import _browser

    fake_base = tmp_path / "data"
    cookies_dir = fake_base / "cookiesFile"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = str(cookies_dir / "zhihu_sync.json")

    monkeypatch.setattr(_conf, "BASE_DIR", fake_base)
    monkeypatch.setattr(_db, "is_postgres", lambda: True)

    ensured: list[str] = []
    saved: list[str] = []
    monkeypatch.setattr(_db, "ensure_cookie_file", lambda name, *a, **kw: ensured.append(name))
    monkeypatch.setattr(_db, "save_cookie_to_db", lambda name, *a, **kw: saved.append(name))

    class _FakeContext:
        def storage_state(self, path=None):
            return {"cookies": [], "path": path}

    class _FakeBrowser:
        def new_context(self, **kwargs):
            return _FakeContext()

    ctx = _browser.create_context_sync(_FakeBrowser(), storage_state=cookie_path)
    assert ensured == ["zhihu_sync.json"]
    ctx.storage_state(path=cookie_path)
    assert saved == ["zhihu_sync.json"]


def test_list_app_users_returns_lowercase_username_under_pg_dualrow(monkeypatch):
    """验证 PG17 DualRow 把 username 映射为 userName 时，list_app_users 仍稳定输出小写 username 键。"""
    import db as _db

    dual_rows = [
        _db.DualRow(["username", "created_at", "last_login_at", "account_count"], ("电脑A", "2026-12-28", "2026-12-28", 10)),
        _db.DualRow(["username", "created_at", "last_login_at", "account_count"], ("电脑B", "2026-12-29", "2026-12-29", 0)),
    ]
    assert "userName" in dict(dual_rows[0])

    class _FakeCursor:
        def fetchall(self):
            return dual_rows

    class _FakeConn:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def execute(self, sql, params=()):
            return _FakeCursor()

    monkeypatch.setattr(_db, "connect", lambda *a, **kw: _FakeConn())
    monkeypatch.setattr(_db, "ensure_workspace_tables", lambda conn: None)

    users = _db.list_app_users()
    assert users == [
        {"username": "电脑A", "created_at": "2026-12-28", "last_login_at": "2026-12-28", "account_count": 10},
        {"username": "电脑B", "created_at": "2026-12-29", "last_login_at": "2026-12-29", "account_count": 0},
    ]


