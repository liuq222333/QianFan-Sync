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
