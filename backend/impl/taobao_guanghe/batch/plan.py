"""按千帆素材 ID 和账号 ID 规划光合批次。预览和入队使用同一份校验逻辑。"""
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .page import DECLARATION_OPTIONS

FIELDS = ('code', 'title', 'body', 'domain', 'product_link', 'product_name', 'topic')


def product_id(link):
    try:
        parsed = urlparse(link if '://' in link else 'https://' + link)
        host = parsed.hostname or ''
        if any(host == d or host.endswith('.' + d) for d in ('taobao.com', 'tmall.com', 'tmall.hk', 'tb.cn')):
            value = parse_qs(parsed.query).get('id', [''])[0]
            if value.isascii() and value.isdigit():
                return value
    except ValueError:
        pass
    return ''


def number(value, label, high, low=1):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{label}应为 {low} 至 {high} 的整数')
    return value


def accounts(db):
    return [dict(r) for r in db.execute(
        "SELECT id,userName AS name,status FROM user_info WHERE type=18 ORDER BY id")]


def options(data):
    opts = {
        'batch_size': number(data.get('batch_size', 5), '每批条数', 100),
        'products': number(data.get('products', 1), '每账号商品数', 1000),
        'videos': number(data.get('videos', 5), '每品视频数', 1000),
        'title_limit': number(data.get('title_limit', 20), '标题上限', 30),
        'declaration': data.get('declaration'),
    }
    if opts['declaration'] not in DECLARATION_OPTIONS:
        raise ValueError('请选择创作者声明')
    for flag in ('dry_run', 'link_product', 'join_topic'):
        opts[flag] = data.get(flag, flag == 'dry_run')
        if type(opts[flag]) is not bool:
            raise ValueError('发布开关参数错误')
    return opts


def allocate(rows, presets, opts):
    """按领域均衡分工。同品的不同视频可以跨账号分配，每条只取一次。"""
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda r: r['filename'].casefold()):
        groups[row['domain'], row['product_id'] or row['product_link']].append(row)
    reserved = {d for domains in presets.values() for d in domains}
    free = [a for a in presets if not presets[a]]
    allowed = {a: list(domains) for a, domains in presets.items()}
    load = dict.fromkeys(free, 0)
    for domain in dict.fromkeys(r['domain'] for r in rows):
        if free and domain not in reserved:
            acc = min(free, key=load.get)
            allowed[acc].append(domain)
            load[acc] += sum(1 for d, _ in groups if d == domain)
    plan, notes, used = [], [], set()
    for acc in presets:
        keys = [k for k in groups if k[0] in allowed[acc] or (acc in free and k[0] not in reserved)]
        keys.sort(key=lambda k: (k in used, k[0] not in allowed[acc]))
        selected = []
        for key in [k for k in keys if groups[k]][:opts['products']]:
            used.add(key)
            selected.extend(groups[key][:opts['videos']])
            del groups[key][:opts['videos']]
        if not selected:
            notes.append(f'账号 {acc} 没有符合条件的剩余视频')
        for i, item in enumerate(selected):
            plan.append(dict(item, account_id=acc, batch=i // opts['batch_size'] + 1, position=i))
    if len(plan) < len(rows):
        notes.append(f'受领域或配额限制，{len(rows)-len(plan)} 条未分配')
    return plan, notes


def build(db, data):
    opts = options(data)
    roster = {a['id']: a['name'] for a in accounts(db) if a['status'] == 1}
    presets = {}
    for a in data.get('accounts', []):
        acc = a['id']
        if type(acc) is not int or acc not in roster or acc in presets:
            raise ValueError('请选择有效且不重复的淘宝光合账号')
        domains = a.get('domains', [])
        if not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
            raise ValueError('领域配置错误')
        presets[acc] = domains
    if not presets:
        raise ValueError('请先选择淘宝光合账号')
    raw = data.get('rows')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 1000:
        raise ValueError('请选择 1 至 1000 个视频素材')
    blocked = {r[0] for r in db.execute("""
        SELECT material_id FROM guanghe_items WHERE status IN ('success','submitting','unknown')
        UNION SELECT b.video_material_id FROM publish_batches b JOIN publish_details d ON d.batch_id=b.id
        WHERE d.platform IN ('淘宝光合','taobao_guanghe') AND d.status IN ('success','unknown','running','queued','pending')
        AND b.video_material_id!=''""")}
    seen, rows, excluded = set(), [], []
    for item in raw:
        mid = item['material_id']
        if not isinstance(mid, str) or not mid:
            raise ValueError('素材 ID 无效')
        mat = db.execute("SELECT * FROM materials WHERE id=? AND file_type='video'", (mid,)).fetchone()
        if not mat or mid in seen:
            raise ValueError('素材已删除、重复或类型不正确，请重新选择')
        seen.add(mid)
        name = mat['original_filename']
        row = {k: str(item.get(k) or '').strip() for k in FIELDS}
        if '\n' in row['title'] or '\r' in row['title']:
            raise ValueError(f'{name} 标题不能包含换行')
        row['code'] = row['code'] or Path(name).stem
        row['domain'] = row['domain'] or '未分类'
        row.update(material_id=mid, filename=name, product_id=product_id(row['product_link']))
        if mid in blocked:
            excluded.append(f'{name} 已发布、已排队或待核实')
            continue
        if not row['title'] or len(row['title']) > opts['title_limit']:
            raise ValueError(f"{name} 标题须为 1 至 {opts['title_limit']} 字")
        if not row['body'] or len(row['body']) > 1000:
            raise ValueError(f'{name} 文案须为 1 至 1000 字')
        duration = mat['duration'] or 0
        if (mat['file_size'] or 0) > 1.5 * 1024**3 or duration > 1800 or 0 < duration < 5:
            raise ValueError(f'{name} 超出光合视频限制（5 至 1800 秒，最大 1.5 GB）')
        if opts['join_topic'] and not topics(row['topic']):
            raise ValueError(f'{name} 缺少官方话题活动名称')
        if opts['link_product'] and not row['product_id']:
            raise ValueError(f'{name} 缺少可识别商品 ID 的淘宝或天猫链接')
        rows.append(row)
    plan, notes = allocate(rows, presets, opts)
    for item in plan:
        item['account'] = roster[item['account_id']]
    result = dict(options=opts, items=plan, notes=excluded + notes)
    result['digest'] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def topics(text):
    # 官方活动名可包含逗号、空格，例如“亲子出游，看大大的世界”。
    names = (s.strip() for s in re.split(r'[#＃\r\n]+', text))
    return list(dict.fromkeys(filter(None, names)))
