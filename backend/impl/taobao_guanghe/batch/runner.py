"""同一账号分批串行执行。浏览器和登录态来自千帆，文件路径仅从素材库解析。"""
from collections import defaultdict
from contextlib import ExitStack, suppress
from itertools import groupby
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from conf import BASE_DIR
from impl._browser import create_browser_sync, create_context_sync
from services import publish_executor
from storage import get_storage_by_type
from . import interaction, ledger
from .page import BatchPublishPage, PageError
from .plan import topics


def match_ids(items, published):
    """响应可能乱序，用文案和标题交叉匹配；歧义时留空。"""
    def norm(text):
        return re.sub(r'\s+', '', text or '')

    index = defaultdict(set)
    for row in items:
        for key in ('title', 'body'):
            index[norm(row[key])].add(row['id'])
    found, reverse = defaultdict(set), defaultdict(set)
    for record in published:
        hits = [index[norm(t)] for t in record['texts'] if norm(t) in index]
        if hits:
            for uid in set.intersection(*hits):
                found[uid].add(record['id'])
                reverse[record['id']].add(uid)
    return {uid: vid for uid, vids in found.items() if len(vids) == 1
            for vid in vids if len(reverse[vid]) == 1}


def execute_page(form, run, items, paths):
    opts = run['options']
    by_name = {Path(p).name: item for p, item in zip(paths, items)}
    if len(by_name) != len(items):
        raise PageError('批次中存在重复的存储文件名')
    form.open()

    def failed(name, reason):
        ledger.mark(run, [by_name[name]], 'skipped', reason)

    def started(index, name):
        ledger.mark(run, [by_name[name]], 'running', f'上传中 {index}/{len(items)}')

    uploaded = form.upload_videos(paths, on_start=started, on_failed=failed).uploaded
    active = {k: v for k, v in by_name.items() if v['status'] != 'skipped'}
    if set(uploaded) != set(active):
        raise PageError('上传清单不一致，已停止提交')
    if not active:
        return
    group = list(active.values())
    for name, item in active.items():
        ledger.mark(run, [item], 'running', '填写表单')
        form.select_video(name)
        form.fill_title(item['title'])
        form.fill_body(item['body'])
        form.choose_declaration(opts['declaration'])
        if opts['link_product']:
            chosen = form.attach_product(item['product_id'], item['product_name'], item['product_link'])
            if chosen != item['product_id']:
                raise PageError('商品 ID 不匹配，停止本批发布')
        if opts['join_topic']:
            item['activity'] = form.join_topic_activity(topics(item['topic']))
            if not item['activity']:
                raise PageError(f'{name} 未匹配到指定话题活动')
    ledger.mark(run, group, 'running', '逐条校验并等待封面')
    for name, item in active.items():
        form.verify_video(name, item['title'], item['body'])
        if form.read_declaration() != opts['declaration']:
            raise PageError('创作者声明校验失败')
        if opts['link_product'] and set(form.read_attached_products()) != {item['product_id']}:
            raise PageError('关联商品校验失败')
        if item.get('activity') and form._norm_text(item['activity']) != form._norm_text(form.read_topic_activity()):
            raise PageError('话题活动校验失败')
        form.wait_cover_ready(name)
    form._check_uploaded(form.get_items(), uploaded)
    interaction.check_cancel()
    if opts['dry_run']:
        ledger.mark(run, group, 'filled', '已校验，未提交')
        return

    form.click_publish(next(reversed(active)), before_submit=lambda: ledger.mark(run, group, 'submitting', '等待光合返回结果'))
    result = form.wait_publish_result()
    ids = match_ids(group, result.published)
    if result.ok and result.success_count == len(group):
        ledger.mark(run, group, 'success', ids=ids)
    elif result.fail_count == len(group) and not result.success_count and not result.published:
        ledger.mark(run, group, 'failed', '光合明确返回整批发布失败')
    else:
        ledger.mark(run, group, 'unknown',
                    f'成功 {result.success_count}，失败 {result.fail_count}，请在光合核实', ids=ids)


def resolve_files(items, stack):
    paths = []
    with ledger.connect() as db:
        for item in items:
            interaction.check_cancel()
            mat = db.execute("SELECT * FROM materials WHERE id=? AND file_type='video'",
                             (item['material_id'],)).fetchone()
            if not mat:
                raise ValueError('素材不存在，请重新选择')
            store = get_storage_by_type(mat['storage_type'])
            stored = mat['stored_path']
            if store.type == 's3' and not (BASE_DIR / stored).is_file():
                # S3 下载的临时文件仅保留到本批结束。
                directory = stack.enter_context(TemporaryDirectory())
                path = Path(directory) / Path(stored).name
                store.client.download_file(store.bucket, stored, str(path))
            else:
                path = Path(store.get_local_path(stored) or '')
            if not path.is_file() or (mat['file_size'] and path.stat().st_size != mat['file_size']):
                raise ValueError(f"{item['filename']} 缺失或大小发生变化")
            paths.append(str(path.resolve()))
    return paths


def account_path(account_id):
    with ledger.connect() as db:
        account = db.execute("SELECT filePath FROM user_info WHERE id=? AND type=18 AND status=1",
                             (account_id,)).fetchone()
    if not account:
        raise ValueError('账号已删除或登录失效')
    path = BASE_DIR / 'cookiesFile' / account['filePath']
    if not path.is_file():
        raise ValueError('账号登录文件不存在，请重新登录')
    return str(path)


def execute(run):
    with ExitStack() as session:
        browser = create_browser_sync(headless=False)
        session.callback(browser.close)
        for account_id, rows in groupby(run['items'], key=lambda x: x['account_id']):
            interaction.check_cancel()
            rows = list(rows)
            with ExitStack() as account:
                try:
                    context = create_context_sync(browser, storage_state=account_path(account_id))
                    account.callback(context.close)
                except Exception as exc:
                    ledger.mark(run, rows, 'failed', str(exc)[:400])
                    continue
                for _, batch in groupby(rows, key=lambda x: x['batch']):
                    interaction.check_cancel()
                    items = list(batch)
                    ledger.mark(run, items, 'running', '准备素材与批量发布页')
                    page = None
                    try:
                        with ExitStack() as files:
                            paths = resolve_files(items, files)
                            page = context.new_page()
                            execute_page(BatchPublishPage(page), run, items, paths)
                    except Exception as exc:
                        # 点击前即持久化 submitting。之后的任何异常都不能触发自动重发。
                        for status, final in (('submitting', 'unknown'), ('running', 'failed')):
                            unfinished = [i for i in items if i['status'] == status]
                            if unfinished:
                                ledger.mark(run, unfinished, final, str(exc)[:400])
                    finally:
                        if page:
                            if any(i['status'] in ('failed', 'unknown', 'skipped', 'filled') for i in items):
                                with suppress(Exception):
                                    page.screenshot(path=str(ledger.capture_path(run['id'], items[0])), timeout=5000)
                            page.close()


def run_job(task_id, rid, cancel):
    publish_executor.mark_running(task_id)
    token = interaction.current.set(interaction.Interaction(cancel.is_set, 0.5, 1.5))
    reason = ''
    try:
        interaction.check_cancel()
        with ledger.connect() as db:
            db.execute("UPDATE guanghe_runs SET status='running' WHERE id=?", (rid,))
            run = ledger.get_run(db, rid)
        execute(run)
    except interaction.RunCancelled:
        reason = '用户已取消，已提交的作品无法撤回'
    except Exception as exc:
        reason = str(exc)[:400]
    finally:
        interaction.current.reset(token)
        with ledger.connect() as db:
            ledger.finish(db, rid, reason)
            ok = all(i['status'] in ('filled', 'success') for i in ledger.get_run(db, rid)['items'])
        publish_executor.mark_finished(task_id, 'success' if ok else 'failed', reason)
