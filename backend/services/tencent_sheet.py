# -*- coding: utf-8 -*-
"""腾讯文档在线表格 L1 匿名读取、内嵌配图安全下载与文章 HTML 拼装服务。

复用指南核心能力：
- 零依赖 Protobuf Wire-Format 解码 + Zlib 解压 + 256×32 分块补拉
- 支持纯文本(kind=4)、富文本(kind=6)、数值/日期(kind=2)及单元格内嵌图(field 17)
- SSRF 白名单校验 + Pillow 校验的 docimg 匿名下载
- 适配《图文IP文案》结构（含 A 列空表头编号、改写后文案、封面标题、话题、配图1~N）
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import ipaddress
import json
import re
import socket
import struct
import urllib.parse
import zlib
from dataclasses import dataclass, field
from typing import Any

import requests
from PIL import Image

SHEET_URL_RE = re.compile(
    r"^https://docs\.qq\.com/sheet/([A-Za-z0-9_-]{4,80})\?tab=([A-Za-z0-9_-]{1,40})$"
)
OPENDOC_RE = re.compile(r'href="(//docs\.qq\.com/dop-api/opendoc\?[^"]+)"')
DOCIMG_HOST_RE = re.compile(r"^docimg\d+\.docs\.qq\.com$", re.IGNORECASE)
IMAGE_COL_RE = re.compile(r"^(?:配图|图片|图集|图片/视频)\s*(\d+)$")

MAX_ROWS = 20000
MAX_COLS = 256
MAX_DECOMPRESS_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024

DEFAULT_HEADERS = {
    "Referer": "https://docs.qq.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
}

# 各平台对应的腾讯文档回写表头（每项支持多个别名，按优先级匹配已有列）
PLATFORM_SHEET_COLUMNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "douyin": (("抖音发布账号",), ("抖音发布链接",)),
    "xiaohongshu": (("小红书发布账号",), ("小红书发布链接",)),
    "zhihu": (("知乎发布账号",), ("知乎发布链接",)),
    "baijiahao": (("百家号发布账号",), ("百家号发布链接",)),
    "kuaishou": (("快手发布账号",), ("快手发布链接",)),
    "toutiao": (("今日头条发布账号", "头条发布账号"), ("今日头条发布链接", "头条发布链接")),
    "weibo": (("新浪微博发布账号", "微博发布账号"), ("新浪微博发布链接", "微博发布链接")),
    "dayu": (("大鱼号发布账号",), ("大鱼号发布链接",)),
    "csdn": (("CSDN发布账号",), ("CSDN发布链接",)),
    "weixin_gzh": (("微信公众号发布账号", "公众号发布账号"), ("微信公众号发布链接", "公众号发布链接")),
    "alipay": (("支付宝发布账号",), ("支付宝发布链接",)),
    "channels": (("视频号发布账号",), ("视频号发布链接",)),
    "bilibili": (("B站发布账号",), ("B站发布链接",)),
    "sohu": (("搜狐号发布账号", "搜狐发布账号"), ("搜狐号发布链接", "搜狐发布链接")),
}

# 小红书外站推广/引流默认屏蔽词（命中则视为小红书禁发，仅分发至其他所选平台）
DEFAULT_XHS_BLOCK_KEYWORDS: tuple[str, ...] = (
    "淘宝",
    "天猫",
    "逛逛",
    "亲拍",
    "千牛",
    "淘客",
    "淘系",
    "京东",
    "京麦",
    "拼多多",
    "抖音",
    "抖店",
    "巨量",
    "快手",
    "微信",
    "视频号",
    "公众号",
    "小程序",
    "加V",
    "私域",
)


def normalize_xhs_keywords(
    keywords: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """规整小红书外站屏蔽词列表；传 None 时回退默认词表，传空列表则表示不屏蔽。"""
    raw = DEFAULT_XHS_BLOCK_KEYWORDS if keywords is None else keywords
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        clean = str(item or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(clean)
    return out


def evaluate_xhs_eligibility(
    title: str,
    content: str,
    topics_raw: str = "",
    keywords: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, list[str]]:
    """判断单条图文是否可发布至小红书。

    返回 (xhs_allowed, matched_keywords)。大小写不敏感子串匹配标题/正文/话题。
    """
    kw_list = normalize_xhs_keywords(keywords)
    if not kw_list:
        return True, []
    combined_lower = f"{title or ''}\n{content or ''}\n{topics_raw or ''}".lower()
    matched = [kw for kw in kw_list if kw.lower() in combined_lower]
    return (len(matched) == 0), matched


def resolve_platform_sheet_headers(
    platform_key: str,
    sheet_headers: dict[int, str] | None = None,
) -> tuple[str, str]:
    """根据腾讯文档实际表头解析某平台的 (账号列名, 链接列名)，兼容多个别名。"""
    pair = PLATFORM_SHEET_COLUMNS.get(platform_key)
    if not pair:
        return "", ""
    acc_aliases, url_aliases = pair
    if not sheet_headers:
        return acc_aliases[0], url_aliases[0]
    existing = {h.strip() for h in sheet_headers.values() if h and h.strip()}
    acc_col = next((a for a in acc_aliases if a in existing), acc_aliases[0])
    url_col = next((u for u in url_aliases if u in existing), url_aliases[0])
    return acc_col, url_col

_FORMAT_TO_EXT_MIME = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
    "BMP": (".bmp", "image/bmp"),
}


class TencentSheetError(RuntimeError):
    """腾讯文档读取或解析异常。"""


# ---------------------------------------------------------------------------
# 零依赖 Protobuf Wire-Format 解码器
# ---------------------------------------------------------------------------

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise TencentSheetError("Protobuf varint 溢出")
    raise TencentSheetError("Protobuf 数据意外截断")


def pb_fields(buf: bytes) -> list[tuple[int, Any]]:
    pos = 0
    n = len(buf)
    out: list[tuple[int, Any]] = []
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        fn = tag >> 3
        wt = tag & 7
        if wt == 0:
            v, pos = _read_varint(buf, pos)
            out.append((fn, v))
        elif wt == 1:
            if pos + 8 > n:
                raise TencentSheetError("Protobuf fixed64 截断")
            out.append((fn, buf[pos : pos + 8]))
            pos += 8
        elif wt == 2:
            ln, pos = _read_varint(buf, pos)
            if pos + ln > n:
                raise TencentSheetError("Protobuf bytes 截断")
            out.append((fn, buf[pos : pos + ln]))
            pos += ln
        elif wt == 5:
            if pos + 4 > n:
                raise TencentSheetError("Protobuf fixed32 截断")
            out.append((fn, buf[pos : pos + 4]))
            pos += 4
        else:
            raise TencentSheetError(f"不支持的 Protobuf wire type: {wt}")
    return out


def pb_get_all(buf: bytes, key: int) -> list[Any]:
    return [v for fn, v in pb_fields(buf) if fn == key]


def pb_get_one(buf: bytes, key: int, default: Any = None) -> Any:
    for fn, v in pb_fields(buf):
        if fn == key:
            return v
    return default


# ---------------------------------------------------------------------------
# URL 校验与 L1 匿名拉表
# ---------------------------------------------------------------------------

def normalize_sheet_url(url: str) -> tuple[str, str, str]:
    """校验并规范化腾讯文档表格 URL，返回 (clean_url, doc_id, tab_id)。"""
    raw = (url or "").strip()
    if not raw:
        raise TencentSheetError("请输入腾讯文档表格链接")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme != "https" or parts.hostname != "docs.qq.com":
        raise TencentSheetError("仅支持 https://docs.qq.com/sheet/... 链接")
    qs = urllib.parse.parse_qs(parts.query)
    tab = (qs.get("tab") or [""])[0].strip()
    clean = f"https://docs.qq.com{parts.path}?tab={tab}" if tab else f"https://docs.qq.com{parts.path}"
    m = SHEET_URL_RE.match(clean)
    if not m:
        raise TencentSheetError(
            "链接格式不正确，需包含工作表参数，例如 https://docs.qq.com/sheet/xxx?tab=yyy"
        )
    return clean, m.group(1), m.group(2)


def _decompress_block(b64_text: str) -> bytes:
    raw = base64.b64decode(b64_text)
    dobj = zlib.decompressobj()
    data = dobj.decompress(raw, MAX_DECOMPRESS_BYTES + 1)
    if len(data) > MAX_DECOMPRESS_BYTES:
        raise TencentSheetError("腾讯表格数据块解压超出 32MB 上限")
    tail = dobj.flush()
    if len(data) + len(tail) > MAX_DECOMPRESS_BYTES or not dobj.eof:
        raise TencentSheetError("腾讯表格数据块解压不完整")
    return data + tail


def _decode_json_prefixed(text: str) -> dict[str, Any]:
    try:
        idx = text.index("{")
    except ValueError as exc:
        raise TencentSheetError("腾讯文档返回格式异常，请确认文档已开启「任何人可查看」") from exc
    obj, _ = json.JSONDecoder().raw_decode(text[idx:])
    if not isinstance(obj, dict):
        raise TencentSheetError("腾讯文档 opendoc 响应不是有效 JSON 对象")
    return obj


def _extract_blocks(doc: dict[str, Any]) -> list[dict[str, Any]]:
    ccv = (doc.get("clientVars") or {}).get("collab_client_vars") or {}
    init_attr = ccv.get("initialAttributedText") or {}
    texts = init_attr.get("text") or []
    out: list[dict[str, Any]] = []
    if isinstance(texts, list):
        for item in texts:
            if isinstance(item, dict):
                bds = item.get("block_datas") or []
                if isinstance(bds, list):
                    for b in bds:
                        if isinstance(b, dict) and b.get("related_sheet"):
                            out.append(b)
    return out


def _decode_numeric_pool_entry(entry: bytes) -> str:
    """尽力从 pool field 3 中还原数值文本（不影响纯文本/富文本主逻辑）。"""
    for fn, v in pb_fields(entry):
        if fn == 1 and isinstance(v, bytes) and len(v) == 8:
            num = struct.unpack("<d", v)[0]
            if num.is_integer():
                return str(int(num))
            return str(num)
        if fn == 1 and isinstance(v, int):
            return str(v)
    return ""


def _decode_cell(val_buf: bytes, table1: list[bytes], table2: list[bytes], table3: list[bytes]) -> tuple[str, list[dict[str, Any]]]:
    kind = pb_get_one(val_buf, 1, 0)
    f2 = pb_get_one(val_buf, 2)
    # Proto3 中索引为 0 时 field 1 会被省略（表现为 f2 == b""），必须默认回退为 0
    idx = pb_get_one(f2, 1, 0) if isinstance(f2, bytes) else (0 if kind in (2, 4, 6) else None)
    text = ""
    images: list[dict[str, Any]] = []

    if kind == 4 and isinstance(idx, int) and 0 <= idx < len(table1):
        t = pb_get_one(table1[idx], 1)
        if isinstance(t, bytes):
            text = t.decode("utf-8", errors="replace")
    elif kind == 6 and isinstance(idx, int) and 0 <= idx < len(table2):
        rich = pb_get_one(table2[idx], 3)
        if isinstance(rich, bytes):
            parts: list[str] = []
            for f3 in pb_get_all(rich, 3):
                if isinstance(f3, bytes):
                    t = pb_get_one(f3, 1)
                    if isinstance(t, bytes):
                        parts.append(t.decode("utf-8", errors="replace"))
            text = "".join(parts)
    elif kind == 2 and isinstance(idx, int):
        if 0 <= idx < len(table3):
            text = _decode_numeric_pool_entry(table3[idx])
        else:
            text = str(idx)

    # 单元格内嵌图片：field 17 -> field 1
    for f17 in pb_get_all(val_buf, 17):
        if not isinstance(f17, bytes):
            continue
        f17_1 = pb_get_one(f17, 1)
        if not isinstance(f17_1, bytes) or b"docimg" not in f17_1:
            continue
        raw_s = f17_1.decode("utf-8", errors="replace").strip()
        try:
            arr = json.loads(raw_s)
            if isinstance(arr, list) and arr and isinstance(arr[0], str):
                url = arr[0].strip()
                w = int(arr[1]) if len(arr) > 1 and isinstance(arr[1], (int, float)) else 0
                h = int(arr[2]) if len(arr) > 2 and isinstance(arr[2], (int, float)) else 0
                if url.startswith("https://"):
                    images.append({"url": url, "width": w, "height": h})
        except (ValueError, TypeError):
            continue

    return text, images


@dataclass
class SheetSnapshot:
    url: str
    title: str
    tab_name: str
    doc_id: str
    tab_id: str
    file_id: str
    rev: int
    max_row: int
    max_col: int
    headers: dict[int, str] = field(default_factory=dict)
    cells: dict[int, dict[int, tuple[str, list[dict[str, Any]]]]] = field(default_factory=dict)


def load_sheet_snapshot(url: str, timeout: int = 25) -> SheetSnapshot:
    """匿名拉取公开腾讯文档表格全量单元格快照。"""
    clean_url, doc_id, tab_id = normalize_sheet_url(url)

    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)

    try:
        r1 = session.get(clean_url, timeout=timeout)
        r1.raise_for_status()
    except requests.RequestException as exc:
        raise TencentSheetError(f"无法访问腾讯文档页面: {exc}") from exc

    m = OPENDOC_RE.search(r1.text)
    if not m:
        raise TencentSheetError("未找到表格数据入口，请确认文档已开启「互联网获得链接的人可查看」")

    endpoint = "https:" + html.unescape(m.group(1))
    try:
        r2 = session.get(endpoint, timeout=timeout)
        r2.raise_for_status()
    except requests.RequestException as exc:
        raise TencentSheetError(f"拉取腾讯文档 opendoc 数据失败: {exc}") from exc

    doc = _decode_json_prefixed(r2.text)
    cv = doc.get("clientVars") or {}
    ccv = cv.get("collab_client_vars") or {}

    if ccv.get("padSubId") != tab_id:
        raise TencentSheetError(
            f"工作表 tab 不匹配或无权限访问（期望 {tab_id}，实际 {ccv.get('padSubId')}）"
        )

    global_pad_id = str(ccv.get("globalPadId") or "")
    file_id = global_pad_id.split("$")[-1] if global_pad_id else doc_id
    rev = int(ccv.get("rev") or 0)
    max_row = int(ccv.get("maxRow") or 0)
    max_col = int(ccv.get("maxCol") or 0)

    if not (0 < max_row <= MAX_ROWS and 0 < max_col <= MAX_COLS):
        raise TencentSheetError(f"表格尺寸异常或超限: {max_row} 行 × {max_col} 列")

    # 解析工作表名称
    tab_name = tab_id
    for h_item in ccv.get("header") or []:
        if isinstance(h_item, dict) and isinstance(h_item.get("d"), list):
            for tab_info in h_item["d"]:
                if isinstance(tab_info, dict) and tab_info.get("id") == tab_id:
                    tab_name = str(tab_info.get("name") or tab_id)
                    break

    blocks: dict[tuple[int, int], dict[str, Any]] = {}
    for b in _extract_blocks(doc):
        key = (int(b.get("start_row_index", 0)), int(b.get("start_col_index", 0)))
        blocks[key] = b

    # 按 256×32 补拉缺失分块
    ep_parts = urllib.parse.urlsplit(endpoint)
    base_qs = dict(urllib.parse.parse_qsl(ep_parts.query, keep_blank_values=True))

    for r in range(0, max_row, 256):
        for c in range(0, max_col, 32):
            need_end_r = min(max_row - 1, r + 255)
            need_end_c = min(max_col - 1, c + 31)
            existing = blocks.get((r, c))
            if (
                existing
                and int(existing.get("end_row_index", -1)) >= need_end_r
                and int(existing.get("end_col_index", -1)) >= need_end_c
            ):
                continue

            q = dict(base_qs)
            q.update(
                {
                    "startrow": str(r),
                    "endrow": str(r + 255),
                    "block_start_row": str(r),
                    "block_end_row": str(r + 255),
                    "block_start_col": str(c),
                    "block_end_col": str(c + 31),
                }
            )
            chunk_url = urllib.parse.urlunsplit(
                (ep_parts.scheme, ep_parts.netloc, ep_parts.path, urllib.parse.urlencode(q), "")
            )
            try:
                rc = session.get(chunk_url, timeout=timeout)
                rc.raise_for_status()
            except requests.RequestException as exc:
                raise TencentSheetError(f"补拉表格分块 ({r},{c}) 失败: {exc}") from exc

            cdoc = _decode_json_prefixed(rc.text)
            cccv = (cdoc.get("clientVars") or {}).get("collab_client_vars") or {}
            if int(cccv.get("rev") or -1) != rev or str(cccv.get("globalPadId") or "") != global_pad_id:
                raise TencentSheetError("拉取分块期间表格发生变更，请重试")
            for b in _extract_blocks(cdoc):
                key = (int(b.get("start_row_index", 0)), int(b.get("start_col_index", 0)))
                blocks[key] = b

            got = blocks.get((r, c))
            if (
                not got
                or int(got.get("end_row_index", -1)) < need_end_r
                or int(got.get("end_col_index", -1)) < need_end_c
            ):
                raise TencentSheetError(f"表格分块 ({r},{c}) 返回不完整")

    cells: dict[int, dict[int, tuple[str, list[dict[str, Any]]]]] = {}
    for b in blocks.values():
        raw_pb = _decompress_block(b["related_sheet"])
        for f1 in pb_get_all(raw_pb, 1):
            if not isinstance(f1, bytes):
                continue
            for f5 in pb_get_all(f1, 5):
                if not isinstance(f5, bytes):
                    continue
                for part in pb_get_all(f5, 19):
                    if not isinstance(part, bytes):
                        continue
                    pool = pb_get_one(part, 5)
                    t1 = pb_get_all(pool, 1) if isinstance(pool, bytes) else []
                    t2 = pb_get_all(pool, 2) if isinstance(pool, bytes) else []
                    t3 = pb_get_all(pool, 3) if isinstance(pool, bytes) else []
                    for c_buf in pb_get_all(part, 6):
                        if not isinstance(c_buf, bytes):
                            continue
                        row_idx = int(pb_get_one(c_buf, 1, 0))
                        col_idx = int(pb_get_one(c_buf, 2, 0))
                        val_buf = pb_get_one(c_buf, 3)
                        if not isinstance(val_buf, bytes):
                            continue
                        text, imgs = _decode_cell(val_buf, t1, t2, t3)
                        if text or imgs:
                            cells.setdefault(row_idx, {})[col_idx] = (text, imgs)

    headers: dict[int, str] = {}
    row0 = cells.get(0) or {}
    for col_idx in range(max_col):
        val = row0.get(col_idx)
        headers[col_idx] = (val[0] or "").strip() if val else ""

    return SheetSnapshot(
        url=clean_url,
        title=str(cv.get("padTitle") or cv.get("title") or doc_id),
        tab_name=tab_name,
        doc_id=doc_id,
        tab_id=tab_id,
        file_id=file_id,
        rev=rev,
        max_row=max_row,
        max_col=max_col,
        headers=headers,
        cells=cells,
    )


# ---------------------------------------------------------------------------
# 业务行解析与文章 HTML 拼装
# ---------------------------------------------------------------------------

def parse_topics(raw_topics: str) -> list[str]:
    """解析「发布的话题文案」（如 '#短视频代拍 #电商拍摄'），剥除前导 '#' 并去重。"""
    if not raw_topics:
        return []
    text = raw_topics.replace("，", " ").replace(",", " ").replace("、", " ").replace("\n", " ")
    # 兼容 '#话题1#话题2' 紧挨着的情况
    tokens = re.split(r"\s+|(?=#)", text)
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        clean = tok.strip().lstrip("#").rstrip("#").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def compute_content_hash(title: str, content: str, topics_raw: str, image_urls: list[str]) -> str:
    payload = json.dumps(
        [title.strip(), content.strip(), topics_raw.strip(), image_urls],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _find_col(headers: dict[int, str], candidates: tuple[str, ...]) -> int | None:
    for name in candidates:
        for idx, h in headers.items():
            if h == name:
                return idx
    for name in candidates:
        for idx, h in headers.items():
            if name in h:
                return idx
    return None


def parse_content_rows(
    snapshot: SheetSnapshot,
    xhs_block_keywords: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """按《图文IP文案》列结构解析所有有效图文行，并标记小红书可发/禁发队列属性。"""
    headers = snapshot.headers
    kw_list = normalize_xhs_keywords(xhs_block_keywords)

    code_col = _find_col(headers, ("素材编号", "编号", "编码", "ID"))
    if code_col is None:
        # 目标表 A 列(0)表头为空但承载 LYTW001 等编号
        code_col = 0

    title_col = _find_col(headers, ("封面标题", "标题"))
    content_col = _find_col(headers, ("改写后文案", "文案", "正文"))
    topics_col = _find_col(headers, ("发布的话题文案", "话题文案", "话题", "标签"))
    author_col = _find_col(headers, ("登记人", "填写人", "作者"))
    direction_col = _find_col(headers, ("写作方向", "方向"))
    category_col = _find_col(headers, ("内容分类", "广告类型", "分类"))
    sales_col = _find_col(headers, ("对接销售", "归属人", "销售"))
    publish_date_col = _find_col(headers, ("发布日期",))

    if content_col is None:
        raise TencentSheetError("表格中未找到「改写后文案」或「文案」列")

    # 配图列按编号排序
    image_cols_with_num: list[tuple[int, int]] = []
    for col_idx, h in headers.items():
        m = IMAGE_COL_RE.match(h)
        if m:
            image_cols_with_num.append((int(m.group(1)), col_idx))
    image_cols_with_num.sort(key=lambda x: (x[0], x[1]))
    image_cols = [col_idx for _, col_idx in image_cols_with_num]

    # 平台回填列映射（兼容表头别名，如「新浪微博发布账号」/「微博发布账号」）
    platform_cols: dict[str, dict[str, int | None]] = {}
    for pkey, (acc_aliases, url_aliases) in PLATFORM_SHEET_COLUMNS.items():
        platform_cols[pkey] = {
            "account_col": _find_col(headers, acc_aliases),
            "url_col": _find_col(headers, url_aliases),
        }

    rows: list[dict[str, Any]] = []
    skipped_empty = 0
    xhs_pool_summary: dict[str, int] = {
        "total_ok": 0,
        "total_blocked": 0,
        "personal_ok": 0,
        "personal_blocked": 0,
        "enterprise_ok": 0,
        "enterprise_blocked": 0,
        "unknown_ok": 0,
        "unknown_blocked": 0,
    }

    for row_idx in sorted(snapshot.cells.keys()):
        if row_idx == 0:
            continue
        row_cells = snapshot.cells[row_idx]

        def cell_text(col: int | None) -> str:
            if col is None:
                return ""
            val = row_cells.get(col)
            return (val[0] or "").strip() if val else ""

        code = cell_text(code_col) or f"ROW{row_idx + 1}"
        title = cell_text(title_col)
        content = cell_text(content_col)
        topics_raw = cell_text(topics_col)
        author = cell_text(author_col)
        direction = cell_text(direction_col)
        content_category = cell_text(category_col)
        sales_owner = cell_text(sales_col)
        publish_date = cell_text(publish_date_col)

        images: list[dict[str, Any]] = []
        for col in image_cols:
            val = row_cells.get(col)
            if val and val[1]:
                images.extend(val[1])

        # 跳过纯占位空行（如 LYTW026~LYTW048）
        if not title and not content and not images:
            skipped_empty += 1
            continue

        # 标题兜底：如果封面标题为空则取改写后文案首行前 20 字
        if not title and content:
            first_line = content.splitlines()[0].strip()
            title = first_line[:20]

        tags = parse_topics(topics_raw)
        img_urls = [img["url"] for img in images]

        sheet_published: dict[str, dict[str, str]] = {}
        for pkey, cols in platform_cols.items():
            sheet_published[pkey] = {
                "account": cell_text(cols["account_col"]),
                "url": cell_text(cols["url_col"]),
            }

        problems: list[str] = []
        if not content:
            problems.append("改写后文案为空")
        if not images:
            problems.append("缺少配图")

        xhs_allowed, xhs_matched = evaluate_xhs_eligibility(
            title=title,
            content=content,
            topics_raw=topics_raw,
            keywords=kw_list,
        )
        xhs_bucket = "ok" if xhs_allowed else "blocked"
        if "软广" in content_category:
            cat_bucket = "personal"
        elif "硬广" in content_category:
            cat_bucket = "enterprise"
        else:
            cat_bucket = "unknown"
        xhs_pool_summary[f"total_{xhs_bucket}"] += 1
        xhs_pool_summary[f"{cat_bucket}_{xhs_bucket}"] += 1

        rows.append(
            {
                "row_index": row_idx,
                "line": row_idx + 1,
                "code": code,
                "title": title,
                "content": content,
                "topics_raw": topics_raw,
                "tags": tags,
                "author": author,
                "direction": direction,
                "content_category": content_category,
                "sales_owner": sales_owner,
                "publish_date": publish_date,
                "images": images,
                "image_count": len(images),
                "content_hash": compute_content_hash(title, content, topics_raw, img_urls),
                "sheet_published": sheet_published,
                "xhs_allowed": xhs_allowed,
                "xhs_block_keywords": xhs_matched,
                "xhs_bucket": xhs_bucket,
                "problems": problems,
            }
        )

    return {
        "sheet": {
            "url": snapshot.url,
            "title": snapshot.title,
            "tab_name": snapshot.tab_name,
            "doc_id": snapshot.doc_id,
            "tab_id": snapshot.tab_id,
            "rev": snapshot.rev,
            "max_row": snapshot.max_row,
            "max_col": snapshot.max_col,
        },
        "rows": rows,
        "skipped_empty": skipped_empty,
        "xhs_pool_summary": xhs_pool_summary,
        "xhs_block_keywords": kw_list,
    }


def build_article_html(
    content: str,
    image_srcs: list[str],
    topics_raw: str = "",
    layout: str = "interleave",
) -> str:
    """将改写后文案 + 配图 + 话题文案拼装为标准富文本 HTML。

    layout:
        - "interleave": 正文段落与配图穿插（默认）
        - "bottom": 正文段落全部在前，配图依次放文末
    """
    paragraphs = [line.strip() for line in (content or "").splitlines() if line.strip()]
    img_blocks = [
        f'<p><img src="{html.escape(src, quote=True)}" alt="" /></p>'
        for src in image_srcs
        if src
    ]

    parts: list[str] = []
    if layout == "bottom" or not paragraphs or not img_blocks:
        for p in paragraphs:
            parts.append(f"<p>{html.escape(p)}</p>")
        parts.extend(img_blocks)
    else:
        # 将图片均匀穿插到段落之后；多余图片放在文末
        n_p = len(paragraphs)
        n_img = len(img_blocks)
        if n_p >= n_img:
            # 计算每张图插入在哪一段之后
            insert_after: dict[int, list[str]] = {}
            for i, img_html in enumerate(img_blocks):
                pos = min(n_p - 1, int(((i + 1) * n_p) / (n_img + 1)))
                insert_after.setdefault(pos, []).append(img_html)
            for idx, p in enumerate(paragraphs):
                parts.append(f"<p>{html.escape(p)}</p>")
                if idx in insert_after:
                    parts.extend(insert_after[idx])
        else:
            # 图比段落多：先逐段穿插 1 张，剩余放文末
            for idx, p in enumerate(paragraphs):
                parts.append(f"<p>{html.escape(p)}</p>")
                if idx < n_img:
                    parts.append(img_blocks[idx])
            parts.extend(img_blocks[n_p:])

    topics_clean = (topics_raw or "").strip()
    if topics_clean:
        parts.append(f"<p>{html.escape(topics_clean)}</p>")

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# SSRF 防护与 docimg 安全下载
# ---------------------------------------------------------------------------

def _validate_docimg_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean or len(clean) > 4096 or "\\" in clean or any(ord(ch) < 32 for ch in clean):
        raise TencentSheetError("图片链接非法")
    parts = urllib.parse.urlsplit(clean)
    if parts.scheme != "https" or parts.username or parts.password:
        raise TencentSheetError("仅允许 https 腾讯文档图片链接")
    if parts.port not in (None, 443):
        raise TencentSheetError("图片链接端口非法")
    host = (parts.hostname or "").lower()
    if not DOCIMG_HOST_RE.match(host):
        raise TencentSheetError(f"非允许的腾讯图片域名: {host}")
    # 解析 DNS 校验非内网回环（放行本地 TUN 代理常见的 198.18.0.0/15）
    tun_net = ipaddress.ip_network("198.18.0.0/15")
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise TencentSheetError(f"解析腾讯图片域名失败: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise TencentSheetError(f"拒绝访问非公网地址: {ip}")
        if ip.is_private and ip not in tun_net:
            raise TencentSheetError(f"拒绝访问内网地址: {ip}")
    return clean


def download_docimg(url: str, timeout: int = 30) -> tuple[bytes, str, int, int, str]:
    """安全下载腾讯文档内嵌图片并用 Pillow 校验完整性。

    返回: (image_bytes, ext, width, height, mime_type)
    """
    clean_url = _validate_docimg_url(url)
    try:
        resp = requests.get(
            clean_url,
            headers=DEFAULT_HEADERS,
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        )
        resp.raise_for_status()
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > MAX_IMAGE_BYTES:
                raise TencentSheetError("单张配图大小超过 20MB 上限")
        data = bytes(buf)
    except requests.RequestException as exc:
        raise TencentSheetError(f"下载配图失败: {exc}") from exc

    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            img.verify()
    except Exception as exc:
        raise TencentSheetError(f"配图文件损坏或不是有效图片: {exc}") from exc

    if fmt not in _FORMAT_TO_EXT_MIME:
        raise TencentSheetError(f"不支持的配图格式: {fmt}")

    ext, mime = _FORMAT_TO_EXT_MIME[fmt]
    return data, ext, int(width), int(height), mime
