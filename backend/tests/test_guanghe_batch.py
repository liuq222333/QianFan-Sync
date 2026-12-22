"""光合批量发布，临时数据库与本地模拟页面，不连接真实账号。"""
import io
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import openpyxl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import app
import init_db
from blueprints import guanghe_batch as api
from impl.taobao_guanghe.batch import ledger, runner, plan, interaction
from impl.taobao_guanghe.batch.page import BatchPublishPage, PublishOutcome, UploadOutcome, BATCH_URL

URL = '/api/taobao_guanghe/batch'


@pytest.fixture
def client(tmp_path, monkeypatch):
    import ext_api
    monkeypatch.setattr(ext_api, 'DB_PATH', tmp_path / 'db/database.db')
    monkeypatch.setattr(init_db, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(init_db, 'DB_PATH', tmp_path / 'db/database.db')
    monkeypatch.setattr(ledger, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(runner, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(api, '_ready', False)
    monkeypatch.setattr(api, '_active', {})
    monkeypatch.setattr(api, 'enqueue', lambda rid: None)
    init_db.init_database()
    init_db.migrate_database()
    with ledger.connect() as db:
        db.executemany('INSERT INTO user_info(id,type,filePath,userName,status) VALUES(?,?,?,?,?)',
                       [(1, 18, 'a.json', 'A', 1), (2, 18, 'b.json', 'B', 1),
                        (3, 2, 'c.json', 'C', 1), (4, 18, 'd.json', 'D', 0)])
        for i in range(5):
            db.execute("""INSERT INTO materials(id, original_filename,stored_path,file_type)
                          VALUES (?,?,?,'video')""", (str(i), f'v{i}.mp4', f'file{i}.mp4'))
    c = app.test_client()
    assert c.get(URL + '/options').status_code == 200
    return c


def payload(n=2, dry=False):
    return dict(accounts=[dict(id=1)], declaration='内容含营销信息', dry_run=dry, videos=5,
                rows=[dict(material_id=str(i), title=f'标题{i}', body=f'文案{i}') for i in range(n)])


def start(client, data):
    preview = client.post(URL + '/preview', json=data).get_json()['data']
    response = client.post(URL + '/runs', json=dict(data, confirm=True, digest=preview['digest']))
    assert response.status_code == 200, response.data
    with ledger.connect() as db:
        return ledger.get_run(db, response.get_json()['data']['id'])


def test_planning(client):
    data = payload(5)
    data.update(accounts=[dict(id=1, domains=['数码']), dict(id=2)], batch_size=2)
    for r in data['rows'][:3]:
        r['domain'] = '数码'
    result = client.post(URL + '/preview', json=data).get_json()['data']
    assert [(i['account_id'], i['batch']) for i in result['items']] == [(1,1),(1,1),(1,2),(2,1),(2,1)]
    for changes in [dict(accounts=[dict(id=3)]), dict(accounts=[dict(id=4)]),
                    dict(link_product=True), dict(batch_size=101), dict(dry_run='false'),
                    dict(rows=data['rows'] * 2)]:
        assert client.post(URL + '/preview', json=dict(data, **changes)).status_code == 400
    assert client.post(URL + '/runs', json=dict(data, digest=result['digest'])).status_code == 400
    data['rows'][0]['title'] = '计划变动'
    assert client.post(URL + '/runs', json=dict(data, digest=result['digest'], confirm=True)).status_code == 400
    assert plan.product_id('https://item.taobao.com/item.htm?id=342&spm=8') == '342'


def test_import(client):
    csv = '编号,标题,文案,发布视频ID,备注\nv0,甲,一,,\nv1,乙,二,123,\nv2,丙,三,,跳过\nv3,丁,四,,'
    result = client.post(URL + '/import', data={'file': (io.BytesIO(csv.encode()), '表.csv'),
                                                  'ids': ['0','1','2']}).get_json()['data']
    assert [r['material_id'] for r in result['rows']] == ['0']
    assert len(result['notes']) == 3
    book = openpyxl.load_workbook(io.BytesIO(client.get(URL + '/template').data))
    book.active.append(['v2.mp4', '标题', '文案'])
    buf = io.BytesIO()
    book.save(buf)
    buf.seek(0)
    r = client.post(URL + '/import', data={'file': (buf, '模板.xlsx')}).get_json()
    assert r['data']['rows'][0]['material_id'] == '2'


def fake_form():
    page = MagicMock()
    page.upload_videos.return_value = UploadOutcome(uploaded={'a.mp4':'','b.mp4':''})
    page.read_declaration.return_value = '内容含营销信息'
    page.click_publish.side_effect = lambda filename, before_submit: before_submit()
    page.wait_publish_result.return_value = PublishOutcome(success_count=2, published=[
        {'texts':['文案1'], 'id':'123456789123456789'}, {'texts':['文案0'], 'id':'234'}])
    return page


def test_unconfirmed_second_cover_blocks_batch(client):
    job = start(client, payload(dry=False))
    page = fake_form()
    page.wait_cover_ready.side_effect = [0.5, runner.PageError('未确认智能封面')]
    with pytest.raises(runner.PageError, match='未确认智能封面'):
        runner.execute_page(page, job, job['items'], ['a.mp4', 'b.mp4'])
    assert [c.args[0] for c in page.wait_cover_ready.call_args_list] == ['a.mp4', 'b.mp4']
    page.click_publish.assert_not_called()


@pytest.mark.parametrize('dry', [True, False])
def test_results(client, dry):
    job = start(client, payload(dry=dry))
    page = fake_form()
    runner.execute_page(page, job, job['items'], ['a.mp4','b.mp4'])
    assert page.click_publish.call_count == (0 if dry else 1)
    assert page.verify_video.call_count == 2
    assert client.get('/api/v2/history').get_json()['data']['total'] == (0 if dry else 2)
    with ledger.connect() as db:
        ledger.finish(db, job['id'])
        history = db.execute('SELECT work_id FROM publish_details ORDER BY rowid').fetchall()
    assert [h[0] for h in history] == ([] if dry else ['234', '123456789123456789'])
    data = client.get(URL + '/runs/' + job['id'] + '/export').data
    assert openpyxl.load_workbook(io.BytesIO(data)).active['I3'].value == (None if dry else '123456789123456789')
    preview = client.post(URL + '/preview', json=payload()).get_json()['data']
    assert len(preview['items']) == (2 if dry else 0)


def test_interrupted_and_resolve(client):
    run = start(client, payload())
    assert client.post(URL + '/runs', json=payload()).status_code == 400
    ledger.mark(run, run['items'][:1], 'submitting')
    ledger.recover()
    url = URL + '/runs/' + run['id']
    rows = client.get(url).get_json()['data']['items']
    assert [i['status'] for i in rows] == ['unknown','cancelled']
    assert len(client.post(URL + '/preview', json=payload()).get_json()['data']['items']) == 1
    assert client.post(url + '/resolve', json={'id':rows[0]['id'],'publish_id':'654'}).status_code == 200
    assert client.get(url).get_json()['data']['items'][0]['status'] == 'success'


def test_mixed_results(client):
    job = start(client, payload())
    form = fake_form()
    form.wait_publish_result.return_value = PublishOutcome(success_count=1, fail_count=1)
    runner.execute_page(form, job, job['items'], ['a.mp4','b.mp4'])
    assert all(r['status'] == 'unknown' for r in job['items'])


def test_no_product_or_activity_in_dry_run(client):
    data = payload(dry=True)
    data.update(link_product=False, join_topic=False)
    for row in data['rows']:
        row.update(product_link='https://e.tb.cn/example', topic='#亲子')
    job = start(client, data)
    page = fake_form()
    runner.execute_page(page, job, job['items'], ['a.mp4', 'b.mp4'])
    page.attach_product.assert_not_called()
    page.read_attached_products.assert_not_called()
    page.join_topic_activity.assert_not_called()
    page.click_publish.assert_not_called()


def test_activity_title_and_product_id():
    assert plan.topics('#亲子出游，看大大的世界 #亲子户外运动') == ['亲子出游，看大大的世界', '亲子户外运动']
    assert plan.product_id('https://detail.tmall.hk/item.htm?id=650039948460') == '650039948460'


def test_product_mismatch(client):
    data = payload()
    for item in data['rows']:
        item['product_link'] = 'https://item.taobao.com/item.htm?id=98765'
    job = start(client, dict(data, link_product=True))
    page = fake_form()
    page.attach_product.return_value = '123'
    with pytest.raises(runner.PageError):
        runner.execute_page(page, job, job['items'], ['a.mp4','b.mp4'])
    page.click_publish.assert_not_called()


@pytest.mark.skipif(not os.environ.get('QF_TEST_BROWSER'), reason='设置 QF_TEST_BROWSER 指定 Chromium 可执行文件')
def test_offline_browser(client, tmp_path):
    """真实浏览器，所有网络请求都由本地路由接管，跨域 iframe 内模拟两条上传和一次批量提交。"""
    from playwright.sync_api import sync_playwright
    frame_url = 'https://huodong.taobao.com/gg-batch-video'
    html = """
    <meta charset=utf-8>
    <div class=batchVideoOutWrap>
      <input type=file multiple onchange="add(this.files[0].name)">
      <div id=list></div>
      <div class=video-show--info-- id=preview></div>
      <div>视频封面<span>*</span></div>
      <div><img width=120 height=160><span>智能封面</span></div>
      <div><b>智能封面图</b><span id=busy></span>
        <div><img width=90 height=120><span id=undo>撤销使用</span></div>
        <div><img width=90 height=120></div>
      </div>
      <script>
        for (const img of document.images)
          img.src="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' width='90' height='120'></svg>"
      </script>
      <div>视频描述</div>
      <input id=titleBox placeholder="加个标题让内容更吸引人" oninput="row.title=this.value">
      <div class=rich-text-content style="min-height:30px" onclick="editor.focus()"></div>
      <textarea data-cangjie-dockey id=editor oninput="row.body=this.value;render()"></textarea>
      <div class=richText-text-limit></div>
      <div class=publish-button--claim-->
        <label class=next-radio-wrapper><input type=radio id=claim onchange="row.checked=true"><span
        class=next-radio-label>内容含营销信息</span></label>
      </div>
      <button onclick="publish()">批量发布</button><div id=result></div>
    </div>
    <script>
      let row, entries=[], clicks=0
      window.addEventListener('message', e => add(e.data))
      function add(filename){
        let item={filename,title:'',body:'',checked:false}
        entries.push(item)
        let button=document.createElement('button')
        button.className='batchItemWrap'
        button.innerHTML='<span class=batchItemTitle>'+filename+'</span> 已上传'
        list.append(button)
        button.onclick=()=>{
          for(const child of list.children)child.className='batchItemWrap'
          button.className+=' batchItemWrap-active'
          row=item; preview.innerText=filename.split('.')[0]
          titleBox.value=row.title;editor.value=row.body;claim.checked=row.checked;render()
        }
      }
      function render(){
        document.querySelector('.rich-text-content').innerText=row.body
        document.querySelector('.richText-text-limit').innerText=row.body.length+'/1000'
      }
      async function publish(){
        clicks++
        for(const e of [...entries].reverse()){
          await fetch('/mtop.taobao.media.guang.pcpublish.publish/1.0/',{
            method:'POST',body:JSON.stringify({request:{shortTitle:e.title,title:e.body}})})
        }
        result.innerText='2条内容发布成功'
      }
    </script>"""
    responses = []

    def route(req):
        if req.request.url == BATCH_URL:
            req.fulfill(content_type='text/html', body=f"""
              <div class=next-upload-dragable>
                <input type=file onchange="document.querySelector('iframe').style.display='block';
                    frames[0].postMessage(this.files[0].name,'*');window.landingUsed=true">
              </div>
              <iframe style="display:none" width="820" height="600" src="{frame_url}"></iframe>""")
        elif req.request.url == frame_url:
            req.fulfill(content_type='text/html', body=html)
        elif req.request.method == 'POST':
            responses.append(req.request.post_data)
            req.fulfill(json={'ret':['SUCCESS'], 'data':{'result':str(len(responses))}})
        else:
            req.abort()

    run = start(client, payload())
    paths = [tmp_path / 'first.mp4', tmp_path / 'second.mp4']
    for p in paths:
        p.write_bytes(b'test')
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ['QF_TEST_BROWSER'], headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route)
            form = BatchPublishPage(page)
            runner.execute_page(form, run, run['items'], list(map(str, paths)))
            assert page.evaluate('window.landingUsed') is True
            assert form._eval_frame('clicks') == 1
            name = form._eval_frame("document.querySelector('.batchItemWrap-active .batchItemTitle').innerText")
            probe = form._COVER_STATE_JS.replace('__EXPECTED_ITEM__', form._item_locator(name))
            assert form._eval_frame(probe)['ready']
            assert '不匹配' in form._eval_frame(probe.replace(name, 'other.mp4'))['reason']
            form._eval_frame("busy.innerText='智能封面图生成中，请耐心等待'")
            assert '生成中' in form._eval_frame(probe)['reason']
            form._eval_frame("busy.innerText='生成失败'")
            with pytest.raises(runner.PageError, match='生成失败'):
                form.wait_cover_ready(name, timeout=1)
            form._eval_frame("busy.innerText=''; undo.hidden=true")
            assert '未确认' in form._eval_frame(probe)['reason']
            form._eval_frame("undo.hidden=false; document.images[1].removeAttribute('src')")
            assert '未加载' in form._eval_frame(probe)['reason']
        finally:
            browser.close()
    with ledger.connect() as db:
        assert [r['publish_id'] for r in ledger.get_run(db, run['id'])['items']] == ['2','1']



@pytest.mark.parametrize('outcome,expected', [('timeout', 'unknown'), ('cancel', 'unknown'),
                                               ('error', 'failed'), ('dry', 'filled')])
def test_worker(client, tmp_path, monkeypatch, outcome, expected):
    from threading import Event
    from storage.local import LocalStorage
    job = start(client, payload(dry=outcome == 'dry'))
    for i in range(2):
        (tmp_path / f'file{i}.mp4').write_bytes(b'test')
    (tmp_path / 'cookiesFile/a.json').write_text('{}')
    browser, context = MagicMock(), MagicMock()
    monkeypatch.setattr(runner, 'get_storage_by_type', lambda _: LocalStorage(tmp_path))
    monkeypatch.setattr(runner, 'create_browser_sync', lambda **kwargs: browser)
    make = MagicMock(return_value=context)
    monkeypatch.setattr(runner, 'create_context_sync', make)
    form = fake_form()
    form.upload_videos.return_value = UploadOutcome(uploaded={'file0.mp4':'','file1.mp4':''})
    monkeypatch.setattr(runner, 'BatchPublishPage', lambda page: form)
    if outcome == 'timeout':
        form.wait_publish_result.side_effect = TimeoutError('timeout')
    if outcome == 'error':
        form.verify_video.side_effect = runner.PageError('verification')
    if outcome == 'cancel':
        form.wait_publish_result.side_effect = interaction.RunCancelled()
    runner.run_job('test', job['id'], Event())
    make.assert_called_once_with(browser, storage_state=str(tmp_path / 'cookiesFile/a.json'))
    assert form.upload_videos.call_args.args[0] == [str(tmp_path / f'file{i}.mp4') for i in range(2)]
    assert form.click_publish.call_count == int(outcome in ('timeout','cancel'))
    with ledger.connect() as db:
        result = ledger.get_run(db, job['id'])
        assert result['status'] == 'done'
        assert [i['status'] for i in result['items']] == [expected] * 2
    browser.close.assert_called_once()


def test_unmatched_ids_not_guessed():
    rows = [dict(id='x', title='同名', body='第一条'), dict(id='y', title='同名', body='第二条')]
    assert not runner.match_ids(rows, [dict(id='123', texts=['同名'])])
    assert runner.match_ids(rows, [dict(id='123', texts=['同名', '第二条'])]) == {'y':'123'}

