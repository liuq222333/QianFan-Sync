"""批量操作保留逐个素材的状态，正式结果同步到千帆发布历史。"""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from conf import BASE_DIR
import db as _db

SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS guanghe_runs (
    id TEXT PRIMARY KEY, created TEXT NOT NULL, options TEXT NOT NULL,
    status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
    worker_id TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS guanghe_items (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, material_id TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL, message TEXT DEFAULT '',
    publish_id TEXT DEFAULT '', activity TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS gh_run ON guanghe_items(run_id);
CREATE INDEX IF NOT EXISTS gh_material ON guanghe_items(material_id, status);
"""

SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS guanghe_runs (
    seq BIGSERIAL,
    id TEXT PRIMARY KEY, created TEXT NOT NULL, options TEXT NOT NULL,
    status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
    worker_id TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS guanghe_items (
    seq BIGSERIAL,
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, material_id TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL, message TEXT DEFAULT '',
    publish_id TEXT DEFAULT '', activity TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS gh_run ON guanghe_items(run_id);
CREATE INDEX IF NOT EXISTS gh_material ON guanghe_items(material_id, status);
"""

SCHEMA = SCHEMA_SQLITE


@contextmanager
def connect():
    db = _db.connect(BASE_DIR / 'db' / 'database.db', timeout=15, row_factory=sqlite3.Row)
    try:
        with db:
            yield db
    finally:
        db.close()


def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def create(db, plan):
    rid = uuid.uuid4().hex
    _db.add_column_if_missing(db, 'guanghe_runs', 'worker_id', "TEXT DEFAULT ''")
    _db.add_column_if_missing(db, 'guanghe_runs', 'workspace_user', "TEXT NOT NULL DEFAULT ''")
    db.execute(
        "INSERT INTO guanghe_runs(id,created,options,status,worker_id,workspace_user) VALUES (?,?,?,'queued',?,?)",
        (rid, now(), json.dumps(plan['options'], ensure_ascii=False), _db.get_node_id(), _db.get_workspace_user()),
    )
    for item in plan['items']:
        db.execute("""INSERT INTO guanghe_items(id,run_id,material_id,payload,status)
                      VALUES(?,?,?,?,'queued')""",
                   (uuid.uuid4().hex, rid, item['material_id'], json.dumps(item, ensure_ascii=False)))
    return rid


def capture_path(rid, item):
    return BASE_DIR / 'logs' / 'guanghe' / rid / f"{item['account_id']}-{item['batch']}.png"


def get_run(db, rid):
    row = db.execute('SELECT * FROM guanghe_runs WHERE id=?', (rid,)).fetchone()
    if not row:
        raise ValueError('未找到运行记录')
    items = []
    order_col = 'seq' if getattr(db, 'is_postgres', False) else 'rowid'
    for r in db.execute(f'SELECT * FROM guanghe_items WHERE run_id=? ORDER BY {order_col}', (rid,)):
        fields = dict(r)
        item = json.loads(fields.pop('payload'))
        items.append({**item, **fields})
    return {**dict(row), 'options': json.loads(row['options']), 'items': items}


def _history(db, item, status, msg, vid):
    # 现有发布历史按视频聚合，每条视频单独保留素材引用，避免一批共用一个标题。
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    uid = item['id']
    db.execute("""INSERT INTO publish_batches
        (id,type,title,description,video_material_id,status,account_count,success_count,failed_count,
         created_at,started_at,finished_at,updated_at,source)
        VALUES (?,'video',?,?,?,?,1,?,?,?,?,?,?,'batch')
        ON CONFLICT(id) DO UPDATE SET status=excluded.status,success_count=excluded.success_count,
        failed_count=excluded.failed_count,updated_at=excluded.updated_at""",
        (uid, item['title'], item['body'], item['material_id'], status, int(status == 'success'),
         int(status == 'failed'), stamp, stamp, stamp, stamp))
    material = db.execute('SELECT orientation FROM materials WHERE id=?', (item['material_id'],)).fetchone()
    config = dict(title=item['title'], description=item['body'], guangheRun=item['run_id'],
                  productLink=item['product_link'], topic=item['topic'], activity=item.get('activity', ''))
    key = 'videoLandscape' if material and material['orientation'] == 'landscape' else 'videoPortrait'
    config[key] = dict(id=item['material_id'], original_filename=item['filename'])
    db.execute("""INSERT INTO publish_details
        (id,batch_id,account_id,account_name,platform,account_configs,status,error_message,work_id,
         created_at,started_at,finished_at)
        VALUES (?,?,?,?,'淘宝光合',?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET status=excluded.status,error_message=excluded.error_message,
        work_id=excluded.work_id""", (uid, uid, item['account_id'], item['account'],
        json.dumps(config, ensure_ascii=False), status, msg, vid, stamp, stamp, stamp))


def update(db, run, items, status, msg='', ids=None):
    for item in items:
        vid = (ids or {}).get(item['id'], '')
        note = msg
        if status == 'success' and not vid:
            note = '发布成功，未匹配到唯一视频 ID'
        if status in ('success', 'filled') and run['options']['join_topic'] and not item.get('activity'):
            note = (note + ' · ' if note else '') + '未匹配话题活动'
        db.execute("UPDATE guanghe_items SET status=?,message=?,publish_id=?,activity=? WHERE id=?",
                   (status, note, vid, item.get('activity') or '', item['id']))
        if not run['options']['dry_run'] and status in ('success', 'unknown', 'failed'):
            _history(db, item, status, note, vid)


def mark(run, items, status, msg='', ids=None):
    with connect() as db:
        update(db, run, items, status, msg, ids)
    for item in items:
        item['status'] = status


def finish(db, rid, reason=''):
    run = get_run(db, rid)
    for item in run['items']:
        if item['status'] == 'submitting':
            update(db, run, [item], 'unknown', '提交后中断，请在光合核实')
        elif item['status'] in ('queued', 'running'):
            update(db, run, [item], 'cancelled', reason or '任务中断')
    db.execute("UPDATE guanghe_runs SET status='done', message=? WHERE id=?", (reason, rid))


def recover():
    with connect() as db:
        db.executescript(SCHEMA_PG if getattr(db, 'is_postgres', False) else SCHEMA_SQLITE)
        _db.add_column_if_missing(db, 'guanghe_runs', 'worker_id', "TEXT DEFAULT ''")
        # 多机共享 PG 时，仅回收本机节点（或历史未标记节点）的中断任务，不误杀其他电脑正在运行的任务
        if getattr(db, 'is_postgres', False):
            rows = db.execute(
                "SELECT id FROM guanghe_runs WHERE status!='done' AND (worker_id=? OR worker_id='')",
                (_db.get_node_id(),),
            ).fetchall()
        else:
            rows = db.execute("SELECT id FROM guanghe_runs WHERE status!='done'").fetchall()
        for row in rows:
            finish(db, row['id'], '上次运行中断')
