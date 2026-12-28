"""千帆原生光合批量发布。预览不打开浏览器，正式提交必须确认原计划。"""
from csv import Error as CsvError
from threading import Event, Lock
from xml.etree.ElementTree import ParseError
from urllib.parse import urlsplit
from zipfile import BadZipFile

from flask import Blueprint, jsonify, request, send_file

from impl.taobao_guanghe.batch import ledger, plan, runner, sheets
from services import publish_executor

batch_bp = Blueprint('guanghe_batch', __name__, url_prefix='/batch')
_lock = Lock()
_ready = False
_active = {}


@batch_bp.before_request
def initialize():
    global _ready
    origin = request.headers.get('Origin')
    if origin and urlsplit(origin).hostname not in {urlsplit(request.host_url).hostname, '127.0.0.1', 'localhost', '::1'}:
        return jsonify(code=403, msg='请从千帆页面操作'), 403
    with _lock:
        if not _ready:
            ledger.recover()
            _ready = True


def ok(data):
    return jsonify(code=200, data=data)


@batch_bp.errorhandler(ValueError)
def invalid(exc):
    return jsonify(code=400, msg=str(exc)), 400


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError('请提供有效的发布配置')
    return data


@batch_bp.get('/options')
def options():
    with ledger.connect() as db:
        return ok(dict(accounts=plan.accounts(db), declarations=plan.DECLARATION_OPTIONS,
                       states=sheets.STATES))


@batch_bp.post('/import')
def import_table():
    file = request.files.get('file')
    if not file:
        raise ValueError('请选择表格')
    try:
        with ledger.connect() as db:
            return ok(sheets.match(db, file, set(request.form.getlist('ids'))))
    except (BadZipFile, IndexError, KeyError, UnicodeError, CsvError, ParseError, OSError) as exc:
        raise ValueError('无法读取表格，请检查格式和编码') from exc


def download(items=None):
    return send_file(sheets.workbook(items), as_attachment=True,
                     download_name='guanghe.xlsx', max_age=0)


@batch_bp.get('/template')
def template():
    return download()


def validated(db, data):
    try:
        return plan.build(db, data)
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError('账号或素材格式错误') from exc


@batch_bp.post('/preview')
def preview():
    with ledger.connect() as db:
        return ok(validated(db, body()))


def enqueue(rid):
    cancel = Event()
    _active[rid] = cancel

    def job(task_id):
        try:
            runner.run_job(task_id, rid, cancel)
        finally:
            with _lock:
                _active.pop(rid, None)

    try:
        publish_executor.submit(job)
    except Exception:
        _active.pop(rid, None)
        with ledger.connect() as db:
            ledger.finish(db, rid, '入队失败')
        raise


@batch_bp.post('/runs')
def start():
    data = body()
    with _lock:
        with ledger.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM guanghe_runs WHERE status!='done'").fetchone():
                raise ValueError('已有批量任务正在执行或排队')
            result = validated(db, data)
            if not result['items'] or data.get('digest') != result['digest']:
                raise ValueError('计划为空或已变化，请重新预览')
            if not result['options']['dry_run'] and data.get('confirm') is not True:
                raise ValueError('请确认正式发布')
            rid = ledger.create(db, result)
        enqueue(rid)
    return ok(dict(id=rid))


@batch_bp.get('/runs')
def runs():
    import db as _db
    ws_user = _db.get_workspace_user()
    with ledger.connect() as db:
        order_col = 'seq' if getattr(db, 'is_postgres', False) else 'rowid'
        if ws_user and 'workspace_user' in _db.get_table_columns(db, 'guanghe_runs'):
            rows = db.execute(
                f"SELECT id,created,status FROM guanghe_runs WHERE workspace_user=? ORDER BY {order_col} DESC LIMIT 100",
                (ws_user,),
            )
        else:
            rows = db.execute(f"SELECT id,created,status FROM guanghe_runs ORDER BY {order_col} DESC LIMIT 100")
        return ok([dict(r) for r in rows])


@batch_bp.get('/runs/<rid>')
def detail(rid):
    with ledger.connect() as db:
        run = ledger.get_run(db, rid)
        if run['status'] == 'done':
            for item in run['items']:
                item['screenshot'] = ledger.capture_path(rid, item).is_file()
        return ok(run)


@batch_bp.get('/runs/<rid>/screenshot/<uid>')
def screenshot(rid, uid):
    with ledger.connect() as db:
        item = next((r for r in ledger.get_run(db, rid)['items'] if r['id'] == uid), None)
        if not item or not ledger.capture_path(rid, item).is_file():
            raise ValueError('没有可用截图')
        return send_file(ledger.capture_path(rid, item), mimetype='image/png', max_age=0)


@batch_bp.get('/runs/<rid>/export')
def export_table(rid):
    with ledger.connect() as db:
        return download(ledger.get_run(db, rid)['items'])


@batch_bp.post('/runs/<rid>/cancel')
def cancel_run(rid):
    with _lock:
        if rid not in _active:
            raise ValueError('任务已结束')
        _active[rid].set()
    return ok(True)


@batch_bp.post('/runs/<rid>/resolve')
def resolve(rid):
    data = body()
    with ledger.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        run = ledger.get_run(db, rid)
        item = next((i for i in run['items'] if i['id'] == data.get('id')), None)
        if run['status'] != 'done' or not item or item['status'] != 'unknown':
            raise ValueError('只能核实已结束任务的待核实记录')
        vid = str(data.get('publish_id') or '').strip()
        if data.get('unpublished') is True and not vid:
            ledger.update(db, run, [item], 'failed', '已人工确认未发布')
        elif vid.isascii() and vid.isdigit() and vid.strip('0'):
            ledger.update(db, run, [item], 'success', '已人工核实', {item['id']: vid})
        else:
            raise ValueError('请填写作品 ID 或明确确认未发布')
    return ok(True)
