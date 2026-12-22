"""导入时仅匹配千帆视频素材。导出独立工作簿，不覆盖用户源文件。"""
import csv
import io
from pathlib import Path
from zipfile import ZipFile

from .code_norm import lookup_keys, normalize_code
from .plan import FIELDS

HEADERS = ('编号', '标题', '文案', '领域', '商品链接', '商品名称', '话题', '发布账号', '发布视频id', '备注')
STATES = dict(queued='排队中', running='执行中', submitting='提交中', filled='演练完成',
              success='已发布', failed='失败', cancelled='已取消', unknown='待核实', skipped='跳过')


def parse(file):
    ext = Path(file.filename).suffix.lower()
    raw = file.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError('表格大小不能超过 8 MB')
    if ext == '.csv':
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('gb18030')
        yield from csv.reader(io.StringIO(text))
    elif ext in ('.xlsx', '.xlsm'):
        import openpyxl
        stream = io.BytesIO(raw)
        with ZipFile(stream) as archive:
            if sum(info.file_size for info in archive.infolist()) > 64 * 1024**2:
                raise ValueError('工作簿解压后过大')
        book = openpyxl.load_workbook(stream, read_only=True, data_only=True)
        try:
            yield from book.worksheets[0].iter_rows(max_col=100, values_only=True)
        finally:
            book.close()
    else:
        raise ValueError('仅支持 CSV、XLSX 或 XLSM')


def match(db, file, selected):
    by_key = {}
    for mat in db.execute("SELECT id,original_filename FROM materials WHERE file_type='video'"):
        if selected and mat['id'] not in selected:
            continue
        for key in lookup_keys(mat['original_filename']):
            by_key.setdefault(key, []).append(mat)
    lines = parse(file)
    headers = [str(h or '').strip().lower() for h in next(lines, [])]
    if not set(HEADERS[:3]).issubset(headers):
        raise ValueError('表格第一行必须包含编号、标题和文案')
    if any(headers.count(h) > 1 for h in HEADERS):
        raise ValueError('表格存在重复列名')
    rows, notes, seen = [], [], set()
    for i, values in enumerate(lines, 2):
        if i > 10001:
            raise ValueError('表格不能超过 10000 行')
        data = {h: str(v).strip() if v is not None else '' for h, v in zip(headers, values)}
        if not data.get('编号') and any(data.values()):
            notes.append(f'第 {i} 行缺少编号')
        if not data:
            continue
        code = normalize_code(data.get('编号', ''))
        if not code:
            continue
        matches = by_key.get(code.lower(), [])
        if len(matches) != 1:
            notes.append(f'第 {i} 行 {code} 未匹配或有同名素材')
            continue
        mat = matches[0]
        if mat['id'] in seen:
            raise ValueError(f'第 {i} 行 {code} 重复匹配同一素材')
        seen.add(mat['id'])
        if data.get('发布视频id') or data.get('状态') in ('待核实', '已发布', '提交中') or '跳过' in data.values():
            notes.append(f'{code} 已提交或标记跳过')
            continue
        item = {k: data.get(h, '') for k, h in zip(FIELDS, HEADERS)}
        rows.append(dict(item, material_id=mat['id'], filename=mat['original_filename']))
    if len(rows) > 1000:
        raise ValueError('一次最多匹配 1000 条，请分表导入')
    return dict(rows=rows, notes=notes)


def workbook(items=None):
    import openpyxl
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = '光合批量发布'
    sheet.freeze_panes = 'A2'
    sheet.append(HEADERS + ('分配账号', '状态', '实际活动', '消息'))
    for column, width in zip('ABCDEFGHIJKLMN', (22, 32, 56, 16, 36, 24, 20, 20, 26, 14, 22, 16, 24, 44)):
        sheet.column_dimensions[column].width = width
    for i, item in enumerate(items or [], 2):
        values = [item[key] for key in FIELDS]
        values.extend([item['account'] if item['status'] == 'success' else '', item['publish_id'],
                       '跳过' if item['status'] == 'skipped' else '', item['account'],
                       STATES[item['status']], item.get('activity', ''), item['message']])
        for j, value in enumerate(values, 1):
            cell = sheet.cell(i, j, str(value or ''))
            cell.data_type = 's'  # 保留长 ID，禁止用户文案被当作公式
    buf = io.BytesIO()
    book.save(buf)
    buf.seek(0)
    return buf
