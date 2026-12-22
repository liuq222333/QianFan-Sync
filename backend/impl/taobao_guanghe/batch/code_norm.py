"""视频编号 / 文件名 的标准化与匹配键生成。

约定：表格「编号」列填视频文件名（如 11A1003_1.mp4），程序按文件名
（含去扩展名的写法）与视频目录里的文件匹配。
"""
from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath


def normalize_code(value: str) -> str:
    """去掉首尾空白与包裹引号，路径只取文件名部分。"""
    text = (value or "").strip().strip("\"'“”")
    if not text:
        return ""
    # 表格可能填了完整路径，取文件名部分
    if "\\" in text:
        text = PureWindowsPath(text).name
    elif "/" in text:
        text = PurePosixPath(text).name
    return text.strip()


def lookup_keys(name: str) -> list[str]:
    """生成用于匹配的 key：完整文件名（小写）与去扩展名的 stem（小写）。"""
    n = normalize_code(name)
    if not n:
        return []
    keys = [n.lower()]
    stem = n.rsplit(".", 1)[0].lower() if "." in n else n.lower()
    if stem and stem not in keys:
        keys.append(stem)
    return keys
