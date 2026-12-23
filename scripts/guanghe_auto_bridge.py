# -*- coding: utf-8 -*-
"""剪辑成品 -> QianFan-Sync（千帆）-> 淘宝光合 自动发布桥接。

不修改 QianFan-Sync 源码，只调用它运行在 127.0.0.1:5409 的本地接口：
  POST /api/materials/upload   上传成品到千帆素材库，得到 material_id
  POST /api/taobao_guanghe/batch/preview          用内容表格组装 rows 生成分配方案与 digest
  POST /api/taobao_guanghe/batch/runs             按方案执行（演练或正式）
  GET  /api/taobao_guanghe/batch/runs/<rid>       轮询结果
  GET  /api/taobao_guanghe/batch/options          校验账号与创作者声明

信息获取沿用旧项目「创作罐头自动发布」的逻辑：
  - 内容来自内容表格（CSV/XLSX），按成品文件名 / 所在编号文件夹 / 剪辑工具
    work/state.json 的 referenceCode 匹配表格「编号」列；
  - 表格「发布ID」已有值或任意单元格为「跳过」的行不再发布；
  - 正式发布成功后回填「发布账号」「发布ID」；本地 JSON 台账防止重复上传/重复发布。

用法（在 QianFan-Sync 根目录或剪辑工具根目录）：
  python -X utf8 scripts\\guanghe_auto_bridge.py --check
  python -X utf8 scripts\\guanghe_auto_bridge.py --scan
  python -X utf8 scripts\\guanghe_auto_bridge.py --once
  python -X utf8 scripts\\guanghe_auto_bridge.py
  python -X utf8 scripts\\guanghe_auto_bridge.py --status
  python -X utf8 scripts\\guanghe_auto_bridge.py --formal

方案 A 部署（剪辑电脑跑桥接，发布电脑跑千帆）时，把 guanghe_auto_bridge.json 的
api_base 改成「发布电脑的 Tailscale IP」：http://100.x.y.z:5409。
只使用 Python 标准库；XLSX 表格需要 openpyxl（千帆后端虚拟环境已自带）。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import stat
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "guanghe_auto_bridge.json"

DEFAULT_CONFIG = {
    "api_base": "http://127.0.0.1:5409",
    "table_path": "",
    "editor_root": "",
    "watch_dirs": [],
    "publish_mode": "single",
    "account_mode": "auto",
    "dispatch_mode": "domain",
    "domain_pool": ["美妆", "家居", "服饰"],
    "account_domains": {},
    "account_id": None,
    "account_name": "",
    "declaration": "内容无需标注",
    "dry_run": True,
    "link_product": False,
    "join_topic": False,
    "products": 1,
    "videos": 1,
    "batch_size": 5,
    "title_limit": 30,
    "poll_interval": 10,
    "stable_seconds": 5,
    "max_per_cycle": 1,
    "run_timeout_seconds": 3600,
    "backfill_table": True,
    "retry_failed": False,
    "ledger_path": "guanghe_auto_bridge_ledger.json",
    "log_path": "guanghe_auto_bridge.log",
}

_NUM_SUFFIX = re.compile(r"^(.+?)_(\d+)$")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_CONFIG: dict = {}


# ------------------------------------------------------------------ 基础工具

def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message: str, cfg: dict | None = None) -> None:
    line = f"[{now_text()}] {message}"
    print(line, flush=True)
    cfg = cfg if cfg is not None else _CONFIG
    path = cfg.get("_log_path")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def normalize_code(value: str) -> str:
    """与剪辑工具一致的编号规范化：NFKC + 去空白 + 小写。"""
    return unicodedata.normalize("NFKC", value or "").strip().casefold()


def _abs_key(path: str | os.PathLike) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


# ------------------------------------------------------------------ 配置

def _default_editor_root() -> str:
    """脚本位于 <剪辑工具>/tools/guanghe/ 时自动识别剪辑工具根目录。"""
    script = Path(__file__).resolve()
    if len(script.parents) > 2:
        candidate = script.parents[2]
        if (candidate / "run.py").is_file() or (candidate / "server").is_dir():
            return str(candidate)
    return ""


def load_config(config_path: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise SystemExit(f"读取配置失败 {config_path}: {exc}")
        if not isinstance(loaded, dict):
            raise SystemExit(f"配置文件格式错误：{config_path}")
        cfg.update(loaded)
        # 兼容旧配置：account_domains 为列表时作为 domain_pool 使用
        if isinstance(loaded.get("account_domains"), list):
            if "domain_pool" not in loaded:
                cfg["domain_pool"] = loaded["account_domains"]
            cfg["account_domains"] = {}
    cfg["publish_mode"] = str(cfg.get("publish_mode") or "single").strip().lower()
    if cfg["publish_mode"] not in ("single", "batch"):
        raise SystemExit(f"publish_mode 无效：{cfg['publish_mode']}（仅支持 single / batch）")
    cfg["account_mode"] = str(cfg.get("account_mode") or "auto").strip().lower()
    if cfg["account_mode"] not in ("auto", "manual"):
        raise SystemExit(f"account_mode 无效：{cfg['account_mode']}（仅支持 auto / manual）")
    cfg["dispatch_mode"] = str(cfg.get("dispatch_mode") or "domain").strip().lower()
    if cfg["dispatch_mode"] not in ("domain", "round_robin"):
        raise SystemExit(f"dispatch_mode 无效：{cfg['dispatch_mode']}（仅支持 domain / round_robin）")
    cfg["domain_pool"] = list(dict.fromkeys(
        str(d).strip() for d in (cfg.get("domain_pool") or []) if str(d).strip()
    ))
    if not isinstance(cfg.get("account_domains"), dict):
        cfg["account_domains"] = {}
    base = config_path.resolve().parent
    if not cfg.get("editor_root"):
        cfg["editor_root"] = _default_editor_root()
    editor_root = Path(cfg["editor_root"]) if cfg.get("editor_root") else None
    # 相对路径：监听目录和内容表格相对剪辑工具根目录；台账/日志相对配置文件目录
    watch_dirs = []
    for item in cfg.get("watch_dirs") or []:
        p = Path(str(item))
        watch_dirs.append(str(p if p.is_absolute() or editor_root is None else (editor_root / p)))
    cfg["watch_dirs"] = watch_dirs
    if cfg.get("table_path"):
        tp = Path(str(cfg["table_path"]))
        if not tp.is_absolute() and editor_root is not None:
            cfg["table_path"] = str(editor_root / tp)
    for key in ("ledger_path", "log_path"):
        value = cfg.get(key) or DEFAULT_CONFIG[key]
        p = Path(value)
        cfg["_" + key] = str(p if p.is_absolute() else (base / p))
    cfg["_config_path"] = str(config_path)
    return cfg


def check_api_base(cfg: dict) -> str:
    base = str(cfg.get("api_base") or "").strip()
    if not base or "<" in base or ">" in base or not re.match(r"^https?://", base):
        raise RuntimeError(
            "api_base 尚未配置：请把 guanghe_auto_bridge.json 的 api_base 改成 "
            "http://<发布电脑的 Tailscale IP>:5409（例如 http://100.88.1.2:5409）"
        )
    return base.rstrip("/")


# ------------------------------------------------------------------ 内容表格

def read_table(path: str | os.PathLike) -> dict:
    """读取 CSV/XLSX 第一张工作表，返回 headers / rows / encoding / kind。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"表格文件不存在：{p}")
    suffix = p.suffix.lower()
    if suffix == ".csv":
        raw = p.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            encoding = "utf-8-sig"
        else:
            encoding = None
            for candidate in ("utf-8", "gb18030"):
                try:
                    raw.decode(candidate)
                    encoding = candidate
                    break
                except UnicodeDecodeError:
                    continue
            if encoding is None:
                encoding = "gb18030"
        text = raw.decode(encoding, "replace")
        parsed = list(csv.reader(io.StringIO(text, newline="")))
        if not parsed:
            return {"headers": [], "rows": [], "encoding": encoding, "kind": "csv"}
        headers = [h.strip().lstrip("\ufeff") for h in parsed[0]]
        while headers and headers[-1] == "":
            headers.pop()
        rows = []
        for raw_row in parsed[1:]:
            if not any(str(c).strip() for c in raw_row):
                continue
            rows.append({headers[i]: (raw_row[i].strip() if i < len(raw_row) else "")
                         for i in range(len(headers))})
        return {"headers": headers, "rows": rows, "encoding": encoding, "kind": "csv"}

    if suffix in (".xlsx", ".xlsm"):
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise RuntimeError("读取 XLSX 需要 openpyxl（请使用千帆 backend/.venv 的 Python 运行）") from exc
        book = load_workbook(p, read_only=True, data_only=True)
        try:
            sheet = book.worksheets[0]
            iterator = sheet.iter_rows(values_only=True)
            first = next(iterator, None)
            if first is None:
                return {"headers": [], "rows": [], "encoding": None, "kind": "xlsx"}
            headers = [("" if c is None else str(c).strip()) for c in first]
            while headers and headers[-1] == "":
                headers.pop()
            rows = []
            for raw_row in iterator:
                if raw_row is None or all(c is None or str(c).strip() == "" for c in raw_row):
                    continue
                rows.append({headers[i]: ("" if i >= len(raw_row) or raw_row[i] is None
                                          else str(raw_row[i]).strip())
                             for i in range(len(headers)) if headers[i]})
            return {"headers": headers, "rows": rows, "encoding": None, "kind": "xlsx"}
        finally:
            book.close()
    raise ValueError(f"不支持的表格格式：{p.suffix or '（无扩展名）'}（仅支持 .csv / .xlsx / .xlsm）")


def build_table_index(table: dict) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for row in table["rows"]:
        code = normalize_code(row.get("编号", ""))
        if code in index:
            raise ValueError(f"登记表编号重复：{code}，请先核对")
        if code:
            index[code] = row
    return index


def row_block_reason(row: dict) -> str:
    """表格行是否已被标记为不可发布。"""
    publish_id = (row.get("发布ID") or row.get("发布视频id") or "").strip()
    if publish_id:
        return f"表格已有发布ID（{publish_id}）"
    if any((str(v or "")).strip() == "跳过" for v in row.values()):
        return "表格标记了跳过"
    return ""


def backfill_table(cfg: dict, code: str, publish_id: str, account_name: str) -> bool:
    """正式发布成功后，把发布账号/发布ID 回填到表格对应「编号」行。"""
    p = Path(cfg["table_path"])
    if p.suffix.lower() != ".csv":
        log(f"表格是 {p.suffix}，未实现 XLSX 回填；发布结果已记录在台账（编号 {code}，发布ID {publish_id}）", cfg)
        return False
    raw = p.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    else:
        encoding = None
        for candidate in ("utf-8", "gb18030"):
            try:
                raw.decode(candidate)
                encoding = candidate
                break
            except UnicodeDecodeError:
                continue
        if encoding is None:
            encoding = "gb18030"
    text = raw.decode(encoding)
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        return False
    header = [h.strip().lstrip("\ufeff") for h in rows[0]]
    if "编号" not in header:
        log("表格缺少「编号」列，无法回填", cfg)
        return False
    code_col = header.index("编号")

    def ensure_col(name: str) -> int:
        current = [str(h).strip().lstrip("\ufeff") for h in rows[0]]
        if name in current:
            return current.index(name)
        rows[0].append(name)
        width = len(rows[0])
        for r in rows[1:]:
            if len(r) < width:
                r.extend([""] * (width - len(r)))
        return width - 1

    account_col = ensure_col("发布账号")
    if "发布ID" in header:
        id_col = header.index("发布ID")
    elif "发布视频id" in header:
        id_col = header.index("发布视频id")
    else:
        id_col = ensure_col("发布ID")

    target = normalize_code(code)
    changed = False
    for r in rows[1:]:
        if len(r) <= code_col:
            continue
        if normalize_code(r[code_col]) != target:
            continue
        if len(r) <= account_col:
            r.extend([""] * (account_col - len(r) + 1))
        if len(r) <= id_col:
            r.extend([""] * (id_col - len(r) + 1))
        if account_name and r[account_col] != account_name:
            r[account_col] = account_name
            changed = True
        if publish_id:
            existing = [x.strip() for x in (r[id_col] or "").split(",") if x.strip()]
            if publish_id not in existing:
                existing.append(publish_id)
                r[id_col] = ",".join(existing)
                changed = True
        break
    if not changed:
        return False
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="\r\n").writerows(rows)
    data = out.getvalue().encode(encoding)
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_bytes(data)
    except OSError as exc:
        log(f"写表格临时文件失败：{exc}", cfg)
        return False
    try:
        os.replace(tmp, p)
        return True
    except OSError as exc:
        try:
            if not (p.stat().st_mode & stat.S_IWRITE):
                os.chmod(p, p.stat().st_mode | stat.S_IWRITE)
                os.replace(tmp, p)
                return True
        except OSError:
            pass
        try:
            tmp.unlink()
        except OSError:
            pass
        log(f"表格回填失败（{p}）：{exc}。发布结果已记录在台账，可稍后手动补录或清只读后重试。", cfg)
        return False


# ------------------------------------------------------------------ 剪辑成品发现

def load_state_map(editor_root: str) -> dict:
    """读取剪辑工具 work/state.json，建立 (输出目录, 文件名) -> 任务记录 的映射。"""
    result: dict = {}
    if not editor_root:
        return result
    path = Path(editor_root) / "work" / "state.json"
    if not path.is_file():
        return result
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return result
    if not isinstance(data, dict):
        return result
    for record in data.values():
        if not isinstance(record, dict):
            continue
        if record.get("status") != "done" or not record.get("output") or not record.get("outDir"):
            continue
        key = (_abs_key(record["outDir"]), str(record["output"]).lower())
        result[key] = record
    return result


def candidate_codes(path: Path, state_map: dict) -> list[str]:
    """按优先级生成用于匹配表格编号的候选：state.referenceCode、父文件夹名、去序号的文件名。"""
    stem = path.stem
    raw: list[str] = []
    record = state_map.get((_abs_key(path.parent), path.name.lower()))
    if record:
        if record.get("referenceCode"):
            raw.append(str(record["referenceCode"]))
        if record.get("outputGroup"):
            raw.append(str(record["outputGroup"]))
    if path.parent.name:
        raw.append(path.parent.name)
    match = _NUM_SUFFIX.match(stem)
    if match:
        raw.append(match.group(1))
    raw.append(stem)
    ordered: list[str] = []
    seen: set[str] = set()
    for value in raw:
        normalized = normalize_code(value)
        if normalized and normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)
    return ordered


def is_candidate_video(name: str) -> bool:
    low = name.lower()
    if not low.endswith(".mp4"):
        return False
    if name.startswith(".") or ".partial" in low:
        return False
    return True


def ledger_skip(cfg: dict, ledger: dict, full_key: str, sig: str) -> str:
    entry = ledger["processed"].get(full_key)
    if not entry or entry.get("sig") != sig:
        return ""
    status = entry.get("status")
    if status in ("success", "submitting", "unknown"):
        return f"台账状态 {status}"
    if status == "filled" and cfg["dry_run"]:
        return "台账已有演练记录"
    if status in ("failed", "skipped") and not cfg.get("retry_failed"):
        return f"台账状态 {status}（如需重试请加 --retry-failed）"
    return ""


def scan_outputs(cfg: dict, table_index: dict, state_map: dict, ledger: dict,
                 observed: dict, *, continuous: bool) -> list[dict]:
    """扫描输出目录，返回已稳定、匹配表格、可提交的成品列表。"""
    ready: list[dict] = []
    seen_now: dict[str, str] = {}
    stable_seconds = float(cfg.get("stable_seconds", 5))
    now = time.time()
    for root in cfg.get("watch_dirs") or []:
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        for dirpath, dirs, files in os.walk(root_path):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                if not is_candidate_video(name):
                    continue
                path = Path(dirpath) / name
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                sig = f"{st.st_size}:{st.st_mtime_ns}"
                full_key = _abs_key(path)
                seen_now[full_key] = sig
                if now - st.st_mtime < stable_seconds:
                    continue
                if continuous and observed.get(full_key) != sig:
                    continue
                code = ""
                for candidate in candidate_codes(path, state_map):
                    if candidate in table_index:
                        code = candidate
                        break
                if not code:
                    continue
                row = table_index[code]
                if row_block_reason(row):
                    continue
                if ledger_skip(cfg, ledger, full_key, sig):
                    continue
                ready.append({
                    "path": str(path),
                    "full_key": full_key,
                    "sig": sig,
                    "size": st.st_size,
                    "code": (row.get("编号") or "").strip(),
                    "row": row,
                })
    if continuous:
        observed.clear()
        observed.update(seen_now)
    ready.sort(key=lambda item: item["path"].lower())
    return ready


# ------------------------------------------------------------------ 千帆 HTTP 接口

def _http_json(method: str, url: str, payload: dict | None = None, timeout: float = 60.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            msg = json.loads(body).get("msg") or body
        except Exception:
            msg = body
        raise RuntimeError(f"HTTP {exc.code}: {str(msg)[:400]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"无法连接千帆后端 {url}（{exc.reason}）。请确认：发布电脑已运行 QianFan-Sync 并允许远程访问"
            "（scripts\\start-local-tailscale.bat 或 start.bat，监听 0.0.0.0:5409）；Windows 防火墙已放行 TCP 5409；"
            "两台电脑 Tailscale 都在线（tailscale status / tailscale ping）"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"请求千帆后端失败 {url}: {exc}") from exc
    try:
        obj = json.loads(body)
    except ValueError as exc:
        raise RuntimeError(f"千帆返回不是 JSON：{body[:300]}") from exc
    if isinstance(obj, dict):
        if "code" in obj and obj.get("code") not in (None, 200):
            raise RuntimeError(str(obj.get("msg") or obj)[:400])
        if "data" in obj and "code" in obj:
            return obj["data"]
    return obj


def upload_material(api_base: str, file_path: str, timeout: float = 900.0) -> tuple[str, str]:
    """multipart 上传成品到千帆素材库，返回 (material_id, stored_path)。"""
    path = Path(file_path)
    boundary = "----GuangheBridge" + uuid.uuid4().hex
    filename = path.name.replace('"', "_")
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: video/mp4\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = head + path.read_bytes() + tail
    request = urllib.request.Request(
        # 光合自行生成智能封面，桥接任务不需要素材库预览图。
        api_base.rstrip("/") + "/api/materials/upload?skip_thumbnail=1",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Accept": "application/json"},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"上传素材失败 HTTP {exc.code}: {raw[:400]}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"上传素材失败：{exc}") from exc
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"上传素材返回不是 JSON：{raw[:300]}") from exc
    if not isinstance(obj, dict) or obj.get("code") != 200:
        raise RuntimeError(f"上传素材被拒绝：{str(obj)[:400]}")
    data = obj.get("data") or {}
    material_id = data.get("id")
    stored_path = str(data.get("stored_path") or "")
    if not material_id:
        raise RuntimeError(f"上传素材未返回素材 ID：{str(obj)[:400]}")
    return str(material_id), stored_path


def _attach_cookie_files(api_base: str, accounts: list[dict]) -> None:
    """从 /getAccounts 补充每个淘宝光合账号的 cookie 文件名（单发 /postVideo 必填）。"""
    rows = _http_json("GET", api_base + "/getAccounts") or []
    by_id: dict[int, str] = {}
    for row in rows:
        if isinstance(row, list) and len(row) >= 3 and row[1] == 18:
            by_id[int(row[0])] = str(row[2] or "")
    for acc in accounts:
        fp = by_id.get(int(acc["id"]), "")
        if fp:
            acc["file_path"] = fp


def check_backend(cfg: dict) -> tuple[dict, list[dict]]:
    """校验发布端连通性、创作者声明并返回当前可用的在线淘宝光合账号列表。"""
    api_base = check_api_base(cfg)
    options = _http_json("GET", api_base + "/api/taobao_guanghe/batch/options")
    accounts = options.get("accounts") or []
    declarations = options.get("declarations") or []
    if cfg["declaration"] not in declarations:
        raise RuntimeError(f"创作者声明「{cfg['declaration']}」不在千帆可选范围：{declarations}")

    if cfg.get("account_mode") == "manual":
        acc_id = cfg.get("account_id")
        account = next((a for a in accounts if a.get("id") == acc_id), None)
        if not account:
            raise RuntimeError(
                f"千帆里找不到账号 id={acc_id}（可用：{[(a.get('id'), a.get('name'), a.get('status')) for a in accounts]}）"
            )
        if account.get("status") != 1:
            raise RuntimeError(f"千帆账号 {account.get('name')}（id={account.get('id')}）登录失效或不可用")
        if cfg.get("account_name") and account.get("name") != cfg["account_name"]:
            raise RuntimeError(f"账号名称不匹配：配置为 {cfg['account_name']}，当前账号为 {account.get('name')}，已停止任务")
        online = [dict(account)]
    else:
        online = [
            dict(a)
            for a in sorted(
                (a for a in accounts if a.get("status") == 1),
                key=lambda a: int(a.get("id", 0)),
            )
        ]
        if not online:
            raise RuntimeError(
                f"发布端没有已登录且有效的淘宝光合账号（当前账号：{[(a.get('id'), a.get('name'), a.get('status')) for a in accounts]}）"
            )

    if cfg.get("publish_mode") == "single":
        _attach_cookie_files(api_base, online)
        missing = [a.get("name") for a in online if not a.get("file_path")]
        if missing:
            raise RuntimeError(f"单发模式缺少账号 cookie 文件路径：{missing}")
    return options, online


def assign_domains_to_accounts(online_accounts: list[dict], cfg: dict) -> tuple[dict[int, list[str]], dict[str, list[dict]]]:
    """将领域池分配给在线账号。

    规则（领域池 + 共享/兜底轮询）：
    1. 先应用 account_domains 中手动固定的账号领域；
    2. 未分配的领域池条目依次均分给未固定领域的在线账号；
       - 领域数 >= 空闲账号数：每账号获得 1 个或多个不重复领域；
       - 账号数 > 领域数：多出来的在线账号按轮询共享领域池，避免账号闲置；
    3. 若所有账号都手动固定了领域，剩余未分配领域按负载最少依次分配给在线账号。
    """
    pool = list(cfg.get("domain_pool") or [])
    pinned_cfg = cfg.get("account_domains") or {}

    acc_domains: dict[int, list[str]] = {int(a["id"]): [] for a in online_accounts}
    pinned_domains: set[str] = set()
    for acc in online_accounts:
        aid = int(acc["id"])
        aname = str(acc.get("name") or "")
        raw = pinned_cfg.get(str(aid))
        if raw is None and aname:
            raw = pinned_cfg.get(aname)
        if isinstance(raw, list):
            cleaned = list(dict.fromkeys(str(d).strip() for d in raw if str(d).strip()))
            acc_domains[aid] = cleaned
            pinned_domains.update(cleaned)

    unassigned = [d for d in pool if d not in pinned_domains]
    free_accounts = [a for a in online_accounts if not acc_domains[int(a["id"])]]

    if free_accounts:
        if unassigned:
            for idx, domain in enumerate(unassigned):
                target = free_accounts[idx % len(free_accounts)]
                acc_domains[int(target["id"])].append(domain)
            # 账号数 > 未分配领域数：剩余空闲账号共享领域池
            still_free = [a for a in free_accounts if not acc_domains[int(a["id"])]]
            if still_free and pool:
                for idx, acc in enumerate(still_free):
                    acc_domains[int(acc["id"])].append(pool[idx % len(pool)])
        elif pool:
            for idx, acc in enumerate(free_accounts):
                acc_domains[int(acc["id"])].append(pool[idx % len(pool)])
    elif unassigned and online_accounts:
        for domain in unassigned:
            target = min(online_accounts, key=lambda a: (len(acc_domains[int(a["id"])]), int(a["id"])))
            acc_domains[int(target["id"])].append(domain)

    domain_to_accounts: dict[str, list[dict]] = {}
    for acc in online_accounts:
        for domain in acc_domains[int(acc["id"])]:
            domain_to_accounts.setdefault(domain, []).append(acc)
    return acc_domains, domain_to_accounts


def pick_round_robin(candidates: list[dict], rr_state: dict, bucket_key: str, *, advance: bool = True) -> dict:
    """按账号 id 升序做持久化轮询，增删在线账号时游标依然稳定。"""
    ordered = sorted(candidates, key=lambda a: int(a["id"]))
    last_id = rr_state.get(bucket_key)
    chosen = None
    if last_id is not None:
        for acc in ordered:
            if int(acc["id"]) > int(last_id):
                chosen = acc
                break
    if chosen is None:
        chosen = ordered[0]
    if advance:
        rr_state[bucket_key] = int(chosen["id"])
    return chosen


def select_account_for_row(
    row: dict,
    online_accounts: list[dict],
    domain_to_accounts: dict[str, list[dict]],
    cfg: dict,
    rr_state: dict,
    *,
    advance: bool = True,
) -> tuple[dict, str]:
    """为单条视频选择发布账号，返回 (account, 分配说明)。"""
    domain = (row.get("领域") or "").strip()
    if cfg.get("dispatch_mode") == "round_robin" or not domain_to_accounts:
        chosen = pick_round_robin(online_accounts, rr_state, "__all__", advance=advance)
        return chosen, "全局轮询均分"

    matched = domain_to_accounts.get(domain)
    if matched:
        chosen = pick_round_robin(matched, rr_state, f"domain:{domain}", advance=advance)
        if len(matched) > 1:
            return chosen, f"领域「{domain}」共享轮询"
        return chosen, f"领域「{domain}」专属"

    chosen = pick_round_robin(online_accounts, rr_state, "__fallback__", advance=advance)
    return chosen, f"兜底轮询（池外领域：{domain or '未分类'}）"


def format_domain_assignment(online_accounts: list[dict], acc_domains: dict[int, list[str]]) -> str:
    parts = []
    for acc in online_accounts:
        aid = int(acc["id"])
        domains = acc_domains.get(aid) or []
        d_text = "/".join(domains) if domains else "全领域(兜底)"
        parts.append(f"{acc.get('name')}(id={aid})→[{d_text}]")
    return "，".join(parts)


def build_payload(cfg: dict, material_id: str, row: dict, account: dict) -> dict:
    body = (row.get("文案") or "").strip()
    tags = (row.get("话题") or "").strip()
    # 登记表中的 #标签 是正文内容，官方征稿活动使用独立列。
    if cfg.get("append_hashtags") and tags and body:
        missing = [tag for tag in dict.fromkeys(tags.split())
                   if tag.startswith(("#", "＃")) and len(tag) > 1 and tag not in body.split()]
        if missing:
            body += " " + " ".join(missing)
    item = {
        "material_id": material_id,
        "code": (row.get("编号") or "").strip(),
        "title": (row.get("标题") or "").strip(),
        "body": body,
        "domain": (row.get("领域") or "").strip(),
        "product_link": (row.get("商品链接") or "").strip(),
        "product_name": (row.get("商品名称") or "").strip(),
        "topic": (row.get("话题活动") or ("" if cfg.get("append_hashtags") else tags)).strip(),
    }
    return {
        "products": int(cfg["products"]),
        "videos": int(cfg["videos"]),
        "batch_size": int(cfg["batch_size"]),
        "title_limit": int(cfg["title_limit"]),
        "dry_run": bool(cfg["dry_run"]),
        "link_product": bool(cfg["link_product"]),
        "join_topic": bool(cfg["join_topic"]),
        "declaration": cfg["declaration"],
        # 桥接端已完成领域池/轮询路由，此处传空 domains 确保单条直达目标账号
        "accounts": [{"id": int(account["id"]), "domains": []}],
        "rows": [item],
    }


def build_single_payload(cfg: dict, stored_path: str, row: dict, account: dict) -> dict:
    """组装千帆单条发布接口 POST /postVideo 的请求体。"""
    body = (row.get("文案") or "").strip()
    tags = (row.get("话题") or "").strip()
    if cfg.get("append_hashtags") and tags and body:
        missing = [tag for tag in dict.fromkeys(tags.split())
                   if tag.startswith(("#", "＃")) and len(tag) > 1 and tag not in body.split()]
        if missing:
            body += " " + " ".join(missing)
    title = (row.get("标题") or "").strip()[: int(cfg["title_limit"])]
    return {
        "type": 18,
        "title": title,
        "description": body,
        "tags": [],
        "fileList": [stored_path],
        "accountList": [account["file_path"]],
        "guangheClaim": cfg["declaration"],
        "enableTimer": False,
    }


def wait_single_task(cfg: dict, api_base: str, task_id: str) -> dict:
    deadline = time.time() + float(cfg.get("run_timeout_seconds", 3600))
    last_note = ""
    while True:
        detail = _http_json("GET", f"{api_base}/postVideo/status/{task_id}")
        status = str(detail.get("status") or "")
        msg = str(detail.get("msg") or detail.get("error") or "")
        note = f"{status}|{msg}"
        if note != last_note:
            log(f"千帆单发任务 {task_id}：{status}" + (f"({msg})" if msg else ""), cfg)
            last_note = note
        if status in ("success", "failed"):
            return detail
        if time.time() > deadline:
            raise RuntimeError(f"等待千帆单发任务 {task_id} 超时，请到千帆页面查看")
        time.sleep(3)


def wait_run(cfg: dict, api_base: str, rid: str) -> dict:
    deadline = time.time() + float(cfg.get("run_timeout_seconds", 3600))
    last_note = ""
    while True:
        detail = _http_json("GET", f"{api_base}/api/taobao_guanghe/batch/runs/{rid}")
        status = detail.get("status")
        items = detail.get("items") or []
        summary = "，".join(
            f"{item.get('filename') or item.get('code')}:{item.get('status')}"
            + (f"({item.get('message')})" if item.get("message") else "")
            for item in items
        )
        note = f"{status}|{summary}"
        if note != last_note:
            log(f"千帆任务 {rid}：{status} {summary}", cfg)
            last_note = note
        if status == "done":
            return detail
        if time.time() > deadline:
            raise RuntimeError(f"等待千帆任务 {rid} 超时，任务可能仍在运行，请到千帆页面查看")
        time.sleep(3)


# ------------------------------------------------------------------ 台账

def load_ledger(path: str | os.PathLike) -> dict:
    p = Path(path)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    else:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("processed", {})
    if not isinstance(data.get("rr_last_id"), dict):
        data["rr_last_id"] = {}
    return data


def save_ledger(path: str | os.PathLike, ledger: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(_json_dumps(ledger), encoding="utf-8")
    os.replace(tmp, p)


def record_entry(cfg: dict, ledger: dict, cand: dict, **fields) -> None:
    entry = {
        "file": cand["path"],
        "sig": cand["sig"],
        "code": cand["code"],
        "account": fields.get("account", ""),
        "updated_at": now_text(),
    }
    entry.update(fields)
    ledger["processed"][cand["full_key"]] = entry
    save_ledger(cfg["_ledger_path"], ledger)


# ------------------------------------------------------------------ 单条处理

def process_candidate(cfg: dict, cand: dict, ledger: dict, account: dict, route_reason: str = "") -> bool:
    api_base = cfg["api_base"].rstrip("/")
    row = cand["row"]
    name = Path(cand["path"]).name
    acc_id = int(account["id"])
    acc_name = str(account.get("name") or "")
    reason_text = f" [{route_reason}]" if route_reason else ""
    log(
        f"开始处理 {name}（编号 {cand['code']}，{cand['size'] / 1024 / 1024:.1f} MB）"
        f" -> 账号 {acc_name}(id={acc_id}){reason_text}",
        cfg,
    )

    material_id = ""
    stored_path = ""
    rid = ""
    if cfg.get("publish_mode") == "single":
        if cfg["dry_run"]:
            raise RuntimeError("single 单发模式不支持 dry_run 演练，请将 dry_run 设为 false 或加 --formal")
        try:
            material_id, stored_path = upload_material(api_base, cand["path"])
            if not stored_path:
                raise RuntimeError("上传素材未返回 stored_path，无法调用单发接口")
            log(f"已上传千帆素材库：material_id={material_id} ({stored_path})", cfg)

            payload = build_single_payload(cfg, stored_path, row, account)
            started = _http_json("POST", api_base + "/postVideo", payload)
            rid = str((started or {}).get("taskId") or "")
            if not rid:
                raise RuntimeError("千帆单发接口未返回 taskId")
            log(f"已提交千帆单发任务 task_id={rid}（账号 {acc_name}，正式发布）", cfg)

            detail = wait_single_task(cfg, api_base, rid)
        except Exception as exc:
            status = "unknown" if rid else "failed"
            message = str(exc)[:500]
            log(f"{name} 单发处理失败（{status}）：{message}", cfg)
            record_entry(cfg, ledger, cand, status=status, message=message,
                         account=acc_name, account_id=acc_id, route_reason=route_reason,
                         material_id=material_id, run_id=rid, dry_run=False, publish_id="")
            return False

        status = str(detail.get("status") or "failed")
        message = str(detail.get("msg") or detail.get("error") or "")[:500]
        record_entry(cfg, ledger, cand, status=status, message=message,
                     account=acc_name, account_id=acc_id, route_reason=route_reason,
                     material_id=material_id, run_id=rid, dry_run=False, publish_id="")
        if status == "success":
            log(f"{name} 单发成功，账号={acc_name}", cfg)
            if cfg.get("backfill_table", True):
                if backfill_table(cfg, cand["code"], "", acc_name):
                    log(f"已回填表格发布账号：编号 {cand['code']} -> {acc_name}", cfg)
            return True
        log(f"{name} 单发未成功：账号 {acc_name}，状态 {status}，{message or '无附加信息'}", cfg)
        return False

    try:
        material_id, _ = upload_material(api_base, cand["path"])
        log(f"已上传千帆素材库：material_id={material_id}", cfg)

        payload = build_payload(cfg, material_id, row, account)
        preview = _http_json("POST", api_base + "/api/taobao_guanghe/batch/preview", payload)
        notes = preview.get("notes") or []
        if notes:
            log("千帆预览提示：" + "；".join(str(n) for n in notes), cfg)
        items = preview.get("items") or []
        if not items:
            raise RuntimeError("千帆预览没有可分配的条目（请检查领域、账号配额、表格字段）")
        if not any(str(i.get("material_id")) == material_id for i in items):
            raise RuntimeError("千帆预览结果未包含本次上传的素材")
        digest = preview.get("digest")
        if not digest:
            raise RuntimeError("千帆预览未返回 digest")

        run_payload = dict(payload, digest=digest, confirm=(not cfg["dry_run"]))
        started = _http_json("POST", api_base + "/api/taobao_guanghe/batch/runs", run_payload)
        rid = str((started or {}).get("id") or "")
        if not rid:
            raise RuntimeError("千帆未返回运行 ID")
        log(
            f"已提交千帆批量任务 run_id={rid}（账号 {acc_name}，{'演练模式，不点击发布' if cfg['dry_run'] else '正式发布'}）",
            cfg,
        )

        detail = wait_run(cfg, api_base, rid)
    except Exception as exc:
        status = "unknown" if rid else "failed"
        message = str(exc)[:500]
        log(f"{name} 处理失败（{status}）：{message}", cfg)
        record_entry(cfg, ledger, cand, status=status, message=message,
                     account=acc_name, account_id=acc_id, route_reason=route_reason,
                     material_id=material_id, run_id=rid, dry_run=bool(cfg["dry_run"]),
                     publish_id="")
        return False

    items = detail.get("items") or []
    mine = next((i for i in items if str(i.get("material_id")) == material_id),
                items[0] if items else {})
    status = str(mine.get("status") or "failed")
    publish_id = str(mine.get("publish_id") or "").strip()
    message = str(mine.get("message") or detail.get("message") or "")[:500]

    record_entry(cfg, ledger, cand, status=status, message=message,
                 account=acc_name, account_id=acc_id, route_reason=route_reason,
                 material_id=material_id, run_id=rid, dry_run=bool(cfg["dry_run"]),
                 publish_id=publish_id)

    if status == "filled":
        log(f"{name} 演练完成（账号 {acc_name}，已上传并填写表单，未点击发布）", cfg)
        return True
    if status == "success":
        log(f"{name} 发布成功，账号={acc_name}，视频ID={publish_id or '（未取到）'}", cfg)
        if not cfg["dry_run"] and cfg.get("backfill_table", True):
            if publish_id:
                if backfill_table(cfg, cand["code"], publish_id, acc_name):
                    log(f"已回填表格：编号 {cand['code']} -> 发布账号 {acc_name}，发布ID {publish_id}", cfg)
            else:
                log(f"发布成功但未取到视频ID，未回填表格（编号 {cand['code']}，请到光合后台核实）", cfg)
        return True
    log(f"{name} 未成功：账号 {acc_name}，状态 {status}，{message or '无附加信息'}", cfg)
    return False


# ------------------------------------------------------------------ 入口

def resolve_watch_dirs(cfg: dict, override: list[str] | None) -> None:
    if override:
        cfg["watch_dirs"] = [str(Path(p).resolve()) for p in override]


def cmd_status(cfg: dict) -> int:
    ledger = load_ledger(cfg["_ledger_path"])
    entries = list(ledger["processed"].values())
    print(f"台账：{cfg['_ledger_path']}")
    print(f"共 {len(entries)} 条记录")
    counts: dict[str, int] = {}
    for e in entries:
        counts[str(e.get("status"))] = counts.get(str(e.get("status")), 0) + 1
    for key, value in sorted(counts.items()):
        print(f"  {key}: {value}")
    recent = sorted(entries, key=lambda e: str(e.get("updated_at") or ""), reverse=True)[:10]
    for e in recent:
        print(f"  [{e.get('updated_at')}] {e.get('code')} {Path(str(e.get('file') or '')).name} "
              f"{e.get('status')} run={e.get('run_id') or '-'} id={e.get('publish_id') or '-'}")
    return 0


def cmd_check(cfg: dict) -> int:
    """部署自检：配置/表格/输出目录/千帆连通性与账号声明。"""
    problems: list[str] = []
    print(f"配置文件：{cfg['_config_path']}")
    print(f"千帆地址：{cfg.get('api_base')}")
    print(f"剪辑工具：{cfg.get('editor_root') or '（未设置）'}")
    print(f"运行模式：{'演练（只填写不发布）' if cfg['dry_run'] else '正式发布'} | "
          f"发布通道：{cfg['publish_mode']} | 账号模式：{cfg['account_mode']} | 分配策略：{cfg['dispatch_mode']} | "
          f"领域池：{cfg['domain_pool']} | 声明：{cfg['declaration']} | 标题上限：{cfg['title_limit']}")

    try:
        table = read_table(cfg["table_path"])
        index = build_table_index(table)
        print(f"[OK] 内容表格：{cfg['table_path']}（{len(table['rows'])} 行，{len(index)} 个编号）")
        headers = set(table["headers"])
        for required in ("编号", "标题", "文案", "领域"):
            if required not in headers:
                problems.append(f"内容表格缺少列：{required}")
    except Exception as exc:
        problems.append(f"内容表格不可用：{exc}")
        print(f"[X] 内容表格：{exc}")

    watch = cfg.get("watch_dirs") or []
    if not watch:
        problems.append("watch_dirs 为空")
    for root in watch:
        p = Path(root)
        if p.is_dir():
            count = sum(1 for f in p.rglob("*.mp4") if f.is_file() and not f.name.startswith(".") and ".partial" not in f.name.lower())
            print(f"[OK] 监听目录：{p}（{count} 个 mp4）")
        else:
            print(f"[!] 监听目录不存在（对应模板未使用可忽略）：{p}")

    state_json = Path(cfg["editor_root"]) / "work" / "state.json" if cfg.get("editor_root") else None
    if state_json and state_json.is_file():
        print(f"[OK] 剪辑任务记录：{state_json}（{len(load_state_map(cfg['editor_root']))} 条 done 记录）")
    else:
        print("[!] 未找到剪辑工具 work/state.json（仍可按编号文件夹名/文件名匹配）")

    try:
        api_base = check_api_base(cfg)
        options, online = check_backend(cfg)
        accounts = options.get("accounts") or []
        offline = [a for a in accounts if a.get("status") != 1]
        print(f"[OK] 千帆后端可达：{api_base}")
        print(f"     在线淘宝光合账号({len(online)})：{[(a.get('id'), a.get('name')) for a in online]}")
        if offline:
            print(f"     [!] 离线/失效账号({len(offline)})：{[(a.get('id'), a.get('name'), a.get('status')) for a in offline]}")
        acc_domains, _ = assign_domains_to_accounts(online, cfg)
        if cfg["dispatch_mode"] == "domain":
            print(f"[OK] 领域池分配方案：{format_domain_assignment(online, acc_domains)}（池外领域兜底轮询）")
        else:
            print(f"[OK] 分配方案：不按领域，{len(online)} 个在线账号全局轮询均分")
        print(f"[OK] 创作者声明可用：{cfg['declaration']}")
    except Exception as exc:
        problems.append(str(exc))
        print(f"[X] 千帆后端检查失败：{exc}")

    if problems:
        print("\n检查未通过：")
        for item in problems:
            print(f"  - {item}")
        return 1
    print("\n全部检查通过，可执行 --scan / --once 或双击启动脚本。")
    return 0


def cmd_scan(cfg: dict) -> int:
    table = read_table(cfg["table_path"])
    index = build_table_index(table)
    ledger = load_ledger(cfg["_ledger_path"])
    state_map = load_state_map(cfg.get("editor_root", ""))
    ready = scan_outputs(cfg, index, state_map, ledger, {}, continuous=False)
    print(f"表格：{cfg['table_path']}（{len(table['rows'])} 行，{len(index)} 个编号）")
    print(f"输出目录：{cfg.get('watch_dirs')}")
    online: list[dict] = []
    domain_to_accounts: dict[str, list[dict]] = {}
    try:
        _, online = check_backend(cfg)
        acc_domains, domain_to_accounts = assign_domains_to_accounts(online, cfg)
        print(f"在线账号({len(online)})：{format_domain_assignment(online, acc_domains)}")
    except Exception as exc:
        print(f"[!] 未拉取到发布端在线账号（仅预览成品）：{exc}")

    if not ready:
        print("没有发现可发布的成品（需文件名/编号文件夹能匹配表格编号，且表格未标记已发布或跳过）")
        return 0
    sim_rr = dict(ledger.get("rr_last_id") or {})
    for c in ready:
        row = c["row"]
        title = " ".join((row.get("标题") or "").split())
        route_text = ""
        if online:
            acc, reason = select_account_for_row(row, online, domain_to_accounts, cfg, sim_rr, advance=True)
            route_text = f" | 预计分配: {acc.get('name')}(id={acc.get('id')})[{reason}]"
        print(f"  {c['path']}  ->  编号 {c['code']} | 标题({len(title)}字): {title[:30]} | "
              f"领域: {row.get('领域')} | 文案({len((row.get('文案') or '').strip())}字){route_text}")
    print(f"共 {len(ready)} 条可提交（当前模式：{'演练' if cfg['dry_run'] else '正式发布'}，"
          f"策略：{cfg['dispatch_mode']}，标题上限 {cfg['title_limit']}）")
    return 0


def cmd_run(cfg: dict, once: bool) -> int:
    observed: dict[str, str] = {}
    last_plan_sig = ""
    while True:
        try:
            api_base = check_api_base(cfg)
            _, online = check_backend(cfg)
            acc_domains, domain_to_accounts = assign_domains_to_accounts(online, cfg)
            plan_sig = format_domain_assignment(online, acc_domains)
            if plan_sig != last_plan_sig:
                log(
                    f"千帆后端就绪：{api_base}，在线账号({len(online)})：{plan_sig}，"
                    f"策略「{cfg['dispatch_mode']}」，声明「{cfg['declaration']}」，"
                    f"模式：{'演练' if cfg['dry_run'] else '正式发布'}",
                    cfg,
                )
                last_plan_sig = plan_sig

            table = read_table(cfg["table_path"])
            index = build_table_index(table)
            ledger = load_ledger(cfg["_ledger_path"])
            state_map = load_state_map(cfg.get("editor_root", ""))
            ready = scan_outputs(cfg, index, state_map, ledger, observed, continuous=not once)
            limit = max(1, int(cfg.get("max_per_cycle", 1)))
            for cand in ready[:limit]:
                account, reason = select_account_for_row(
                    cand["row"], online, domain_to_accounts, cfg, ledger["rr_last_id"], advance=True
                )
                ok = process_candidate(cfg, cand, ledger, account, reason)
                if not ok:
                    break
            if once:
                if not ready:
                    log("没有发现待处理的成品", cfg)
                return 0
        except KeyboardInterrupt:
            log("已停止监听", cfg)
            return 0
        except Exception as exc:
            log(f"本轮异常：{exc}", cfg)
            if once:
                return 1
        try:
            time.sleep(max(1.0, float(cfg.get("poll_interval", 10))))
        except KeyboardInterrupt:
            log("已停止监听", cfg)
            return 0


def main() -> int:
    global _CONFIG
    parser = argparse.ArgumentParser(description="剪辑成品 -> 千帆 -> 淘宝光合 自动发布桥接")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument("--table", help="覆盖内容表格路径")
    parser.add_argument("--watch-dir", action="append", help="覆盖监听目录（可多次指定）")
    parser.add_argument("--formal", action="store_true", help="本次强制正式发布（覆盖配置 dry_run）")
    parser.add_argument("--dry-run", action="store_true", help="本次强制演练模式（覆盖配置 dry_run）")
    parser.add_argument("--retry-failed", action="store_true", help="允许重试台账里 failed/skipped 的成品")
    parser.add_argument("--once", action="store_true", help="只扫描并处理一轮后退出")
    parser.add_argument("--scan", action="store_true", help="只列出匹配到的待发布成品，不调用千帆")
    parser.add_argument("--check", action="store_true", help="检查配置、表格、目录与千帆连通性")
    parser.add_argument("--api-base", help="覆盖千帆后端地址，如 http://100.88.1.2:5409")
    parser.add_argument("--status", action="store_true", help="查看本地台账")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    if args.table:
        cfg["table_path"] = args.table
    if args.api_base:
        cfg["api_base"] = args.api_base
    resolve_watch_dirs(cfg, args.watch_dir)
    if args.formal and args.dry_run:
        raise SystemExit("--formal 与 --dry-run 不能同时使用")
    if args.formal:
        cfg["dry_run"] = False
    if args.dry_run:
        cfg["dry_run"] = True
    if args.retry_failed:
        cfg["retry_failed"] = True
    _CONFIG = cfg

    if not cfg.get("table_path"):
        raise SystemExit("配置缺少 table_path（内容表格路径）")
    if args.status:
        return cmd_status(cfg)
    if args.check:
        return cmd_check(cfg)
    if args.scan:
        return cmd_scan(cfg)
    return cmd_run(cfg, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
