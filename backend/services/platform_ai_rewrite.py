# -*- coding: utf-8 -*-
"""平台级文案审查与 AI 大模型改写服务（含可追溯改写历史与双库兼容）。

核心设计：
- 每个平台独立配置：是否启用、专属 AI 提示词、独立违禁关键词、标题/正文字数检测阈值、失败兜底策略
- 仅当某任务发往「已启用审查改写」的目标平台，且确实命中违禁词或字数超限时才调用大模型
- 改写内容仅作用于当前平台本次发送，绝不修改腾讯文档原文，也不影响同批次其他平台
- 每次调用均执行确定性二次校验（检查违禁词残留与字数范围），未通过自动纠正重试
- 所有改写（成功/缓存复用/失败）均落库 platform_ai_rewrite_history，完整可追溯
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from typing import Any

import requests

from conf import BASE_DIR
import db as _db
from util._logger import get_channel_logger

logger = get_channel_logger("platform_ai_rewrite")

DB_PATH = BASE_DIR / "db" / "database.db"
SETTING_LLM_CONFIG_KEY = "platform_ai_llm_config"

DEFAULT_BANNED_KEYWORDS: tuple[str, ...] = (
    "刷单",
    "跟风搬运",
    "搬运",
    "抄袭拼接",
    "抄袭",
    "混剪",
)

# 平台元数据与默认字数规范（与 tencent_image_batch.SUPPORTED_PLATFORMS 对齐）
PLATFORM_META: dict[str, dict[str, Any]] = {
    "douyin": {
        "key": "douyin",
        "name": "抖音",
        "mode": "image",
        "default_min_title": 1,
        "default_max_title": 20,
        "default_max_content": 1000,
    },
    "xiaohongshu": {
        "key": "xiaohongshu",
        "name": "小红书",
        "mode": "image",
        "default_min_title": 1,
        "default_max_title": 20,
        "default_max_content": 1000,
    },
    "zhihu": {
        "key": "zhihu",
        "name": "知乎",
        "mode": "article",
        "default_min_title": 1,
        "default_max_title": 100,
        "default_max_content": 5000,
    },
    "baijiahao": {
        "key": "baijiahao",
        "name": "百家号",
        "mode": "article",
        "default_min_title": 2,
        "default_max_title": 64,
        "default_max_content": 5000,
    },
    "kuaishou": {
        "key": "kuaishou",
        "name": "快手",
        "mode": "image",
        "default_min_title": 1,
        "default_max_title": 30,
        "default_max_content": 1000,
    },
    "toutiao": {
        "key": "toutiao",
        "name": "今日头条",
        "mode": "article",
        "default_min_title": 2,
        "default_max_title": 30,
        "default_max_content": 5000,
    },
    "dayu": {
        "key": "dayu",
        "name": "大鱼号",
        "mode": "article",
        "default_min_title": 5,
        "default_max_title": 50,
        "default_max_content": 5000,
    },
    "csdn": {
        "key": "csdn",
        "name": "CSDN",
        "mode": "article",
        "default_min_title": 5,
        "default_max_title": 100,
        "default_max_content": 8000,
    },
    "weixin_gzh": {
        "key": "weixin_gzh",
        "name": "微信公众号",
        "mode": "article",
        "default_min_title": 1,
        "default_max_title": 64,
        "default_max_content": 5000,
    },
    "weibo": {
        "key": "weibo",
        "name": "微博",
        "mode": "image",
        "default_min_title": 1,
        "default_max_title": 32,
        "default_max_content": 1000,
    },
    "alipay": {
        "key": "alipay",
        "name": "支付宝",
        "mode": "image",
        "default_min_title": 1,
        "default_max_title": 30,
        "default_max_content": 1000,
    },
    "bilibili": {
        "key": "bilibili",
        "name": "B站",
        "mode": "article",
        "default_min_title": 1,
        "default_max_title": 30,
        "default_max_content": 5000,
    },
    "sohu": {
        "key": "sohu",
        "name": "搜狐号",
        "mode": "article",
        "default_min_title": 5,
        "default_max_title": 72,
        "default_max_content": 5000,
    },
}

DEFAULT_LLM_CONFIG: dict[str, Any] = {
    "api_base_url": "https://api.deepseek.com/v1",
    "api_key": "",
    "model": "deepseek-chat",
    "temperature": 0.4,
    "timeout_seconds": 45,
    "max_retries": 2,
}

_init_lock = threading.Lock()
_tables_ready = False


class AIRewriteError(RuntimeError):
    """AI 改写通用异常。"""


class AIRewriteBlockedError(AIRewriteError):
    """命中审查规则且改写失败/未通过校验，按安全策略拦截发送。"""


def default_prompt_for_platform(platform_key: str) -> str:
    meta = PLATFORM_META.get(platform_key) or {"name": platform_key, "mode": "image"}
    name = meta["name"]
    style = (
        "语言自然、口语化有网感、分段清晰，适合图文浏览"
        if meta.get("mode") == "image"
        else "逻辑清晰、表达专业自然、段落分明，适合图文文章阅读"
    )
    return (
        f"你是一名资深{name}内容合规与文案改写编辑。\n"
        f"请在保留原核心观点与业务表达的前提下，针对{name}平台合规规范改写内容：\n"
        f"1. 彻底替换或重写所有违规/敏感词，不得在正文、标题、话题中以任何形式（包括否定句）再次出现违禁词；\n"
        f"2. 严格满足标题与正文的字数上下限要求，语义完整不生硬截断；\n"
        f"3. {style}，不要编造虚假数据或夸大承诺。"
    )


def _connect():
    return _db.connect(DB_PATH, timeout=15, row_factory=sqlite3.Row)


def ensure_tables() -> None:
    """幂等创建平台 AI 配置与改写历史表（兼容 SQLite 与 PG17）。"""
    global _tables_ready
    with _init_lock:
        with _connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_ai_configs (
                    platform TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    prompt TEXT NOT NULL DEFAULT '',
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    check_title_length INTEGER NOT NULL DEFAULT 1,
                    min_title_len INTEGER NOT NULL DEFAULT 1,
                    max_title_len INTEGER NOT NULL DEFAULT 20,
                    check_content_length INTEGER NOT NULL DEFAULT 1,
                    max_content_len INTEGER NOT NULL DEFAULT 1000,
                    check_topics INTEGER NOT NULL DEFAULT 1,
                    on_failure TEXT NOT NULL DEFAULT 'block',
                    updated_at TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_ai_rewrite_history (
                    id TEXT PRIMARY KEY,
                    run_id TEXT DEFAULT '',
                    task_id TEXT DEFAULT '',
                    row_code TEXT DEFAULT '',
                    platform TEXT NOT NULL,
                    platform_name TEXT DEFAULT '',
                    account_name TEXT DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'batch_publish',
                    content_hash TEXT DEFAULT '',
                    rule_hash TEXT DEFAULT '',
                    triggers_json TEXT DEFAULT '[]',
                    original_title TEXT DEFAULT '',
                    original_content TEXT DEFAULT '',
                    original_topics TEXT DEFAULT '',
                    rewritten_title TEXT DEFAULT '',
                    rewritten_content TEXT DEFAULT '',
                    rewritten_topics TEXT DEFAULT '',
                    model TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'success',
                    error_message TEXT DEFAULT '',
                    attempts INTEGER DEFAULT 1,
                    prompt_snapshot TEXT DEFAULT '',
                    workspace_user TEXT DEFAULT '',
                    created_at TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parh_created ON platform_ai_rewrite_history(created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parh_cache ON platform_ai_rewrite_history(platform, content_hash, rule_hash, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parh_platform ON platform_ai_rewrite_history(platform)"
            )
            conn.commit()
        _tables_ready = True


def _ensure_ready() -> None:
    if not _tables_ready:
        ensure_tables()


def normalize_keywords(raw: Any) -> list[str]:
    """规整关键词列表（兼容 list 或换行/逗号/顿号分隔字符串）。"""
    if raw is None:
        return list(DEFAULT_BANNED_KEYWORDS)
    items: list[str]
    if isinstance(raw, str):
        items = re.split(r"[\n\r,，、;；]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = []

    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        clean = str(it or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low not in seen:
            seen.add(low)
            out.append(clean)
    return out


def mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}{'*' * min(12, len(k) - 8)}{k[-4:]}"


# ---------------------------------------------------------------------------
# 全局 LLM 配置与各平台配置读写
# ---------------------------------------------------------------------------

def get_llm_config(include_secret: bool = False) -> dict[str, Any]:
    _ensure_ready()
    saved: dict[str, Any] = {}
    with _connect() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (SETTING_LLM_CONFIG_KEY,)
        ).fetchone()
        if row and row["value"]:
            try:
                parsed = json.loads(row["value"])
                if isinstance(parsed, dict):
                    saved = parsed
            except Exception:
                saved = {}

    merged = dict(DEFAULT_LLM_CONFIG)
    merged.update({k: v for k, v in saved.items() if v is not None})
    api_key = str(merged.get("api_key") or "").strip()
    res = {
        "api_base_url": str(merged.get("api_base_url") or DEFAULT_LLM_CONFIG["api_base_url"]).strip(),
        "model": str(merged.get("model") or DEFAULT_LLM_CONFIG["model"]).strip(),
        "temperature": float(merged.get("temperature", 0.4)),
        "timeout_seconds": int(merged.get("timeout_seconds", 45)),
        "max_retries": int(merged.get("max_retries", 2)),
        "has_api_key": bool(api_key),
        "api_key_masked": mask_api_key(api_key),
    }
    if include_secret:
        res["api_key"] = api_key
    return res


def save_llm_config(payload: dict[str, Any]) -> dict[str, Any]:
    _ensure_ready()
    cur = get_llm_config(include_secret=True)

    api_base_url = str(payload.get("api_base_url") or cur["api_base_url"]).strip().rstrip("/")
    if not api_base_url.startswith(("http://", "https://")):
        raise ValueError("API Base URL 必须以 http:// 或 https:// 开头")

    model = str(payload.get("model") or cur["model"]).strip()
    if not model:
        raise ValueError("模型名称不能为空")

    # api_key 留空表示保留原密钥；显式传 clear_api_key=True 才清空
    if payload.get("clear_api_key"):
        api_key = ""
    else:
        incoming_key = str(payload.get("api_key") or "").strip()
        api_key = incoming_key if incoming_key else cur["api_key"]

    try:
        temperature = max(0.0, min(1.5, float(payload.get("temperature", cur["temperature"]))))
    except (TypeError, ValueError):
        temperature = 0.4
    try:
        timeout_seconds = max(10, min(180, int(payload.get("timeout_seconds", cur["timeout_seconds"]))))
    except (TypeError, ValueError):
        timeout_seconds = 45
    try:
        max_retries = max(0, min(5, int(payload.get("max_retries", cur["max_retries"]))))
    except (TypeError, ValueError):
        max_retries = 2

    to_save = {
        "api_base_url": api_base_url,
        "api_key": api_key,
        "model": model,
        "temperature": temperature,
        "timeout_seconds": timeout_seconds,
        "max_retries": max_retries,
    }
    now = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (SETTING_LLM_CONFIG_KEY, json.dumps(to_save, ensure_ascii=False), now),
        )
        conn.commit()
    return get_llm_config(include_secret=False)


def _default_platform_config(platform_key: str) -> dict[str, Any]:
    meta = PLATFORM_META[platform_key]
    return {
        "platform": platform_key,
        "platform_name": meta["name"],
        "mode": meta["mode"],
        "enabled": False,
        "prompt": default_prompt_for_platform(platform_key),
        "keywords": list(DEFAULT_BANNED_KEYWORDS),
        "check_title_length": True,
        "min_title_len": int(meta["default_min_title"]),
        "max_title_len": int(meta["default_max_title"]),
        "check_content_length": True,
        "max_content_len": int(meta["default_max_content"]),
        "check_topics": True,
        "on_failure": "block",
        "updated_at": "",
        "default_min_title": int(meta["default_min_title"]),
        "default_max_title": int(meta["default_max_title"]),
        "default_max_content": int(meta["default_max_content"]),
    }


def _row_to_platform_config(platform_key: str, row: Any) -> dict[str, Any]:
    cfg = _default_platform_config(platform_key)
    if not row:
        return cfg
    try:
        kws = json.loads(row["keywords_json"] or "[]")
        if not isinstance(kws, list):
            kws = list(DEFAULT_BANNED_KEYWORDS)
    except Exception:
        kws = list(DEFAULT_BANNED_KEYWORDS)

    cfg.update(
        {
            "enabled": bool(row["enabled"]),
            "prompt": (row["prompt"] or "").strip() or cfg["prompt"],
            "keywords": normalize_keywords(kws),
            "check_title_length": bool(row["check_title_length"]),
            "min_title_len": max(0, int(row["min_title_len"] or 0)),
            "max_title_len": max(1, int(row["max_title_len"] or cfg["default_max_title"])),
            "check_content_length": bool(row["check_content_length"]),
            "max_content_len": max(0, int(row["max_content_len"] or 0)),
            "check_topics": bool(row["check_topics"]),
            "on_failure": row["on_failure"] if row["on_failure"] in ("block", "fallback") else "block",
            "updated_at": row["updated_at"] or "",
        }
    )
    return cfg


def get_platform_config(platform_key: str) -> dict[str, Any]:
    _ensure_ready()
    if platform_key not in PLATFORM_META:
        raise ValueError(f"不支持的平台: {platform_key}")
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM platform_ai_configs WHERE platform = ?", (platform_key,)
        ).fetchone()
    return _row_to_platform_config(platform_key, row)


def list_all_platform_configs() -> list[dict[str, Any]]:
    _ensure_ready()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM platform_ai_configs").fetchall()
        counts = conn.execute(
            """
            SELECT platform, COUNT(*) AS cnt
            FROM platform_ai_rewrite_history
            GROUP BY platform
            """
        ).fetchall()
    by_plat = {r["platform"]: r for r in rows}
    cnt_map = {r["platform"]: int(r["cnt"] or 0) for r in counts}

    out: list[dict[str, Any]] = []
    for pkey in PLATFORM_META:
        cfg = _row_to_platform_config(pkey, by_plat.get(pkey))
        cfg["history_count"] = cnt_map.get(pkey, 0)
        out.append(cfg)
    return out


def save_platform_config(platform_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    _ensure_ready()
    if platform_key not in PLATFORM_META:
        raise ValueError(f"不支持的平台: {platform_key}")

    cur = get_platform_config(platform_key)
    enabled = bool(payload.get("enabled", cur["enabled"]))
    prompt = str(payload.get("prompt") if "prompt" in payload else cur["prompt"]).strip()
    if not prompt:
        prompt = default_prompt_for_platform(platform_key)

    keywords = (
        normalize_keywords(payload.get("keywords"))
        if "keywords" in payload
        else cur["keywords"]
    )
    check_title_length = bool(payload.get("check_title_length", cur["check_title_length"]))
    min_title_len = max(0, int(payload.get("min_title_len", cur["min_title_len"])))
    max_title_len = max(1, int(payload.get("max_title_len", cur["max_title_len"])))
    if min_title_len > max_title_len:
        raise ValueError("标题最小字数不能大于最大字数")

    check_content_length = bool(payload.get("check_content_length", cur["check_content_length"]))
    max_content_len = max(0, int(payload.get("max_content_len", cur["max_content_len"])))
    if check_content_length and max_content_len < 10:
        raise ValueError("开启正文字数检测时，最大字数不能小于 10")

    check_topics = bool(payload.get("check_topics", cur["check_topics"]))
    on_failure = str(payload.get("on_failure", cur["on_failure"]) or "block").strip()
    if on_failure not in ("block", "fallback"):
        on_failure = "block"

    now = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO platform_ai_configs
                (platform, enabled, prompt, keywords_json,
                 check_title_length, min_title_len, max_title_len,
                 check_content_length, max_content_len, check_topics,
                 on_failure, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform) DO UPDATE SET
                enabled = excluded.enabled,
                prompt = excluded.prompt,
                keywords_json = excluded.keywords_json,
                check_title_length = excluded.check_title_length,
                min_title_len = excluded.min_title_len,
                max_title_len = excluded.max_title_len,
                check_content_length = excluded.check_content_length,
                max_content_len = excluded.max_content_len,
                check_topics = excluded.check_topics,
                on_failure = excluded.on_failure,
                updated_at = excluded.updated_at
            """,
            (
                platform_key,
                1 if enabled else 0,
                prompt,
                json.dumps(keywords, ensure_ascii=False),
                1 if check_title_length else 0,
                min_title_len,
                max_title_len,
                1 if check_content_length else 0,
                max_content_len,
                1 if check_topics else 0,
                on_failure,
                now,
            ),
        )
        conn.commit()
    return get_platform_config(platform_key)


# ---------------------------------------------------------------------------
# 确定性审查引擎
# ---------------------------------------------------------------------------

def inspect_content(
    title: str,
    content: str,
    topics_raw: str,
    platform_cfg: dict[str, Any],
) -> dict[str, Any]:
    """按平台配置审查标题/正文/话题，返回是否需要改写及精确命中原因。"""
    t = (title or "").strip()
    c = (content or "").strip()
    tp = (topics_raw or "").strip()

    keywords = platform_cfg.get("keywords") or []
    check_topics = bool(platform_cfg.get("check_topics", True))

    matched_title_kw: list[str] = []
    matched_content_kw: list[str] = []
    matched_topics_kw: list[str] = []

    t_low = t.lower()
    c_low = c.lower()
    tp_low = tp.lower()

    for kw in keywords:
        kl = kw.lower()
        if not kl:
            continue
        if kl in t_low:
            matched_title_kw.append(kw)
        if kl in c_low:
            matched_content_kw.append(kw)
        if check_topics and kl in tp_low:
            matched_topics_kw.append(kw)

    all_matched_kw: list[str] = []
    for kw in matched_title_kw + matched_content_kw + matched_topics_kw:
        if kw not in all_matched_kw:
            all_matched_kw.append(kw)

    triggers: list[str] = []
    if all_matched_kw:
        triggers.append(f"违禁词:{','.join(all_matched_kw)}")

    title_issue = ""
    if platform_cfg.get("check_title_length", True) and t:
        min_t = int(platform_cfg.get("min_title_len") or 0)
        max_t = int(platform_cfg.get("max_title_len") or 100)
        if len(t) > max_t:
            title_issue = f"标题超长({len(t)}>{max_t})"
            triggers.append(title_issue)
        elif min_t > 0 and len(t) < min_t:
            title_issue = f"标题过短({len(t)}<{min_t})"
            triggers.append(title_issue)

    content_issue = ""
    if platform_cfg.get("check_content_length", True) and c:
        max_c = int(platform_cfg.get("max_content_len") or 0)
        if max_c > 0 and len(c) > max_c:
            content_issue = f"正文超长({len(c)}>{max_c})"
            triggers.append(content_issue)

    return {
        "needs_rewrite": bool(triggers),
        "triggers": triggers,
        "matched_keywords": all_matched_kw,
        "matched_title_keywords": matched_title_kw,
        "matched_content_keywords": matched_content_kw,
        "matched_topics_keywords": matched_topics_kw,
        "title_issue": title_issue,
        "content_issue": content_issue,
    }


def _compute_content_hash(title: str, content: str, topics_raw: str) -> str:
    payload = json.dumps(
        [(title or "").strip(), (content or "").strip(), (topics_raw or "").strip()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _compute_rule_hash(platform_cfg: dict[str, Any], llm_cfg: dict[str, Any]) -> str:
    payload = json.dumps(
        [
            platform_cfg.get("prompt", ""),
            platform_cfg.get("keywords", []),
            bool(platform_cfg.get("check_title_length", True)),
            int(platform_cfg.get("min_title_len") or 0),
            int(platform_cfg.get("max_title_len") or 0),
            bool(platform_cfg.get("check_content_length", True)),
            int(platform_cfg.get("max_content_len") or 0),
            bool(platform_cfg.get("check_topics", True)),
            llm_cfg.get("model", ""),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


# ---------------------------------------------------------------------------
# OpenAI 兼容大模型调用
# ---------------------------------------------------------------------------

def _build_chat_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _call_llm_chat(
    messages: list[dict[str, str]],
    llm_cfg: dict[str, Any],
) -> str:
    api_key = str(llm_cfg.get("api_key") or "").strip()
    if not api_key:
        raise AIRewriteError("尚未配置大模型 API Key，请先在「平台配置 → 大模型接入配置」中填写")
    url = _build_chat_url(llm_cfg.get("api_base_url") or "")
    model = str(llm_cfg.get("model") or "").strip()
    if not model:
        raise AIRewriteError("尚未配置大模型名称（model）")

    timeout = max(10, int(llm_cfg.get("timeout_seconds") or 45))
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": float(llm_cfg.get("temperature", 0.4)),
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(url, headers=headers, json=body, timeout=timeout)
    except requests.RequestException as exc:
        raise AIRewriteError(f"请求大模型接口失败: {exc}") from exc

    if resp.status_code >= 400:
        detail = (resp.text or "").strip()[:300]
        raise AIRewriteError(f"大模型接口返回 HTTP {resp.status_code}: {detail}")

    try:
        data = resp.json()
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        text = str(msg.get("content") or "").strip()
    except Exception as exc:
        raise AIRewriteError(f"解析大模型响应 JSON 失败: {exc}") from exc

    if not text:
        raise AIRewriteError("大模型返回内容为空")
    return text


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """从大模型输出中健壮提取 JSON 对象（兼容 ```json 代码块包裹）。"""
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    start = s.find("{")
    if start >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(s[start:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    raise AIRewriteError(f"大模型未按要求返回合法 JSON: {s[:200]}")


def test_llm_connection(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """测试大模型连通性（支持前端传入未保存的表单参数）。"""
    cfg = get_llm_config(include_secret=True)
    if override:
        if override.get("api_base_url"):
            cfg["api_base_url"] = str(override["api_base_url"]).strip().rstrip("/")
        if override.get("api_key"):
            cfg["api_key"] = str(override["api_key"]).strip()
        if override.get("model"):
            cfg["model"] = str(override["model"]).strip()
        if override.get("timeout_seconds"):
            cfg["timeout_seconds"] = int(override["timeout_seconds"])

    t0 = time.time()
    reply = _call_llm_chat(
        [
            {"role": "system", "content": "你是一个连通性测试助手，只需简短回复 OK。"},
            {"role": "user", "content": "请回复 OK"},
        ],
        cfg,
    )
    elapsed_ms = int((time.time() - t0) * 1000)
    return {
        "ok": True,
        "model": cfg["model"],
        "elapsed_ms": elapsed_ms,
        "reply": reply[:120],
    }


def _record_history(
    *,
    run_id: str,
    task_id: str,
    row_code: str,
    platform_key: str,
    account_name: str,
    source: str,
    content_hash: str,
    rule_hash: str,
    triggers: list[str],
    original_title: str,
    original_content: str,
    original_topics: str,
    rewritten_title: str,
    rewritten_content: str,
    rewritten_topics: str,
    model: str,
    status: str,
    error_message: str,
    attempts: int,
    prompt_snapshot: str,
    workspace_user: str,
) -> str:
    rec_id = str(uuid.uuid4())
    plat_name = (PLATFORM_META.get(platform_key) or {}).get("name", platform_key)
    now = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO platform_ai_rewrite_history
                (id, run_id, task_id, row_code, platform, platform_name, account_name,
                 source, content_hash, rule_hash, triggers_json,
                 original_title, original_content, original_topics,
                 rewritten_title, rewritten_content, rewritten_topics,
                 model, status, error_message, attempts, prompt_snapshot,
                 workspace_user, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec_id,
                run_id,
                task_id,
                row_code,
                platform_key,
                plat_name,
                account_name,
                source,
                content_hash,
                rule_hash,
                json.dumps(triggers, ensure_ascii=False),
                original_title,
                original_content,
                original_topics,
                rewritten_title,
                rewritten_content,
                rewritten_topics,
                model,
                status,
                error_message,
                int(attempts),
                prompt_snapshot,
                workspace_user,
                now,
            ),
        )
        conn.commit()
    return rec_id


# ---------------------------------------------------------------------------
# 核心入口：按平台审查 + AI 改写 + 二次校验 + 历史落库
# ---------------------------------------------------------------------------

def review_and_rewrite_for_platform(
    platform_key: str,
    title: str,
    content: str,
    topics_raw: str = "",
    *,
    run_id: str = "",
    task_id: str = "",
    row_code: str = "",
    account_name: str = "",
    source: str = "batch_publish",
    workspace_user: str = "",
    allow_cache: bool = True,
    force_enabled: bool = False,
    override_platform_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """针对指定平台审查并按需 AI 改写内容。

    返回 dict:
        {
            "rewritten": bool,
            "cache_hit": bool,
            "history_id": str,
            "triggers": list[str],
            "title": str,
            "content": str,
            "topics_raw": str,
            "model": str,
            "attempts": int,
        }
    """
    _ensure_ready()
    orig_title = (title or "").strip()
    orig_content = (content or "").strip()
    orig_topics = (topics_raw or "").strip()

    if platform_key not in PLATFORM_META:
        return {
            "rewritten": False,
            "cache_hit": False,
            "history_id": "",
            "triggers": [],
            "title": orig_title,
            "content": orig_content,
            "topics_raw": orig_topics,
            "model": "",
            "attempts": 0,
        }

    pcfg = get_platform_config(platform_key)
    if override_platform_cfg:
        pcfg = {**pcfg, **override_platform_cfg}
        if "keywords" in override_platform_cfg:
            pcfg["keywords"] = normalize_keywords(override_platform_cfg["keywords"])

    if not force_enabled and not pcfg.get("enabled"):
        return {
            "rewritten": False,
            "cache_hit": False,
            "history_id": "",
            "triggers": [],
            "title": orig_title,
            "content": orig_content,
            "topics_raw": orig_topics,
            "model": "",
            "attempts": 0,
        }

    check = inspect_content(orig_title, orig_content, orig_topics, pcfg)
    if not check["needs_rewrite"]:
        return {
            "rewritten": False,
            "cache_hit": False,
            "history_id": "",
            "triggers": [],
            "title": orig_title,
            "content": orig_content,
            "topics_raw": orig_topics,
            "model": "",
            "attempts": 0,
        }

    llm_cfg = get_llm_config(include_secret=True)
    content_hash = _compute_content_hash(orig_title, orig_content, orig_topics)
    rule_hash = _compute_rule_hash(pcfg, llm_cfg)
    triggers = check["triggers"]

    # 1) 命中同平台同规则缓存（避免失败重试/同平台多号重复消耗大模型费用）
    if allow_cache:
        with _connect() as conn:
            cached = conn.execute(
                """
                SELECT rewritten_title, rewritten_content, rewritten_topics, model
                FROM platform_ai_rewrite_history
                WHERE platform = ? AND content_hash = ? AND rule_hash = ? AND status = 'success'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (platform_key, content_hash, rule_hash),
            ).fetchone()
        if cached:
            ct = (cached["rewritten_title"] or "").strip()
            cc = (cached["rewritten_content"] or "").strip()
            ctp = (cached["rewritten_topics"] or "").strip()
            recheck = inspect_content(ct, cc, ctp, pcfg)
            if not recheck["needs_rewrite"]:
                hist_id = _record_history(
                    run_id=run_id,
                    task_id=task_id,
                    row_code=row_code,
                    platform_key=platform_key,
                    account_name=account_name,
                    source=source,
                    content_hash=content_hash,
                    rule_hash=rule_hash,
                    triggers=triggers,
                    original_title=orig_title,
                    original_content=orig_content,
                    original_topics=orig_topics,
                    rewritten_title=ct,
                    rewritten_content=cc,
                    rewritten_topics=ctp,
                    model=cached["model"] or llm_cfg["model"],
                    status="cache_hit",
                    error_message="",
                    attempts=0,
                    prompt_snapshot=pcfg["prompt"],
                    workspace_user=workspace_user,
                )
                return {
                    "rewritten": True,
                    "cache_hit": True,
                    "history_id": hist_id,
                    "triggers": triggers,
                    "title": ct,
                    "content": cc,
                    "topics_raw": ctp,
                    "model": cached["model"] or llm_cfg["model"],
                    "attempts": 0,
                }

    # 2) 组装提示词并调用大模型，带安全字数余量 + 确定性二次校验强纠偏重试
    min_t = int(pcfg.get("min_title_len") or 0)
    max_t = int(pcfg.get("max_title_len") or 100)
    max_c = int(pcfg.get("max_content_len") or 0)
    check_title_len = bool(pcfg.get("check_title_length", True))
    check_content_len = bool(pcfg.get("check_content_length", True)) and max_c > 0

    # 为对冲大模型对中文字数计数偏大（常超 10%~20%），提前给出更紧的安全目标字数
    safe_title_target = max(min_t, int(max_t * 0.85)) if max_t >= 10 else max_t
    safe_content_target = max(20, int(max_c * 0.80)) if max_c > 0 else 0

    constraints: list[str] = []
    if pcfg.get("keywords"):
        constraints.append(f"- 严禁出现以下任何违禁关键词（包含大小写变体及否定句中出现）：{', '.join(pcfg['keywords'])}")
    if check_title_len:
        if check["title_issue"].startswith("标题超长"):
            constraints.append(
                f"- 标题字数必须严格控制在 {min_t} ~ {max_t} 个字之间（含标点符号），建议直接精简到 {safe_title_target} 字以内"
            )
        else:
            constraints.append(
                f"- 标题字数必须严格控制在 {min_t} ~ {max_t} 个字之间（含标点符号）"
            )
    if check_content_len:
        if check["content_issue"]:
            need_cut_init = max(20, len(orig_content) - safe_content_target)
            constraints.append(
                f"- 正文字数硬上限为 {max_c} 字（含标点与换行）。当前原文共 {len(orig_content)} 字，"
                f"请直接精简压缩至约 {safe_content_target} 字以内（至少删减 {need_cut_init} 字）"
            )
            constraints.append(
                "- 压缩正文时允许合并相近要点、精简并列举例、删除过渡废话并重组句式，不要只在原句上抠删几个虚词；宁可精炼简短，也绝不能超过硬上限"
            )
        else:
            constraints.append(
                f"- 正文字数必须严格不超过 {max_c} 个字（含标点与换行），建议控制在 {safe_content_target} 字以内"
            )
    if pcfg.get("check_topics", True):
        constraints.append("- 话题文案保留以 # 开头、空格分隔的格式，若某个话题含违禁词请替换为合规同义话题或删除")

    system_msg = (
        f"{pcfg['prompt']}\n\n"
        "【强制输出规范（优先级高于一切，任何与此处冲突的字数说明均以本规范为准）】\n"
        + "\n".join(constraints)
        + '\n- 必须且仅返回一个合法的 JSON 对象，不要输出任何额外解释文字或 Markdown 代码块，格式为：\n'
        '{"title": "改写后的标题", "content": "改写后的正文（保留合理换行）", "topics_raw": "改写后的话题文案"}'
    )
    user_msg = (
        f"目标平台：{pcfg['platform_name']}\n"
        f"本次触发改写的原因：{'；'.join(triggers)}\n\n"
        f"【原标题（{len(orig_title)}字）】\n{orig_title}\n\n"
        f"【原正文（{len(orig_content)}字）】\n{orig_content}\n\n"
        f"【原话题文案】\n{orig_topics}\n\n"
        "请严格按要求改写并返回 JSON。"
    )

    base_messages: list[dict[str, str]] = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]
    messages: list[dict[str, str]] = list(base_messages)

    max_attempts = 1 + max(0, int(llm_cfg.get("max_retries", 2)))
    base_temp = float(llm_cfg.get("temperature", 0.4))
    last_err = ""
    cand_title = orig_title
    cand_content = orig_content
    cand_topics = orig_topics

    for attempt in range(1, max_attempts + 1):
        try:
            # 重试轮适度提高温度打破低温度复读惯性
            attempt_temp = min(0.85, round(base_temp + (attempt - 1) * 0.15, 2))
            attempt_llm_cfg = {**llm_cfg, "temperature": attempt_temp} if attempt > 1 else llm_cfg
            raw_reply = _call_llm_chat(messages, attempt_llm_cfg)
            parsed = _extract_json_object(raw_reply)
            cand_title = str(parsed.get("title") if parsed.get("title") is not None else orig_title).strip()
            cand_content = str(parsed.get("content") if parsed.get("content") is not None else orig_content).strip()
            cand_topics = str(parsed.get("topics_raw") if parsed.get("topics_raw") is not None else orig_topics).strip()

            if not cand_title or not cand_content:
                raise AIRewriteError("大模型返回的标题或正文为空")

            recheck = inspect_content(cand_title, cand_content, cand_topics, pcfg)
            if not recheck["needs_rewrite"]:
                hist_id = _record_history(
                    run_id=run_id,
                    task_id=task_id,
                    row_code=row_code,
                    platform_key=platform_key,
                    account_name=account_name,
                    source=source,
                    content_hash=content_hash,
                    rule_hash=rule_hash,
                    triggers=triggers,
                    original_title=orig_title,
                    original_content=orig_content,
                    original_topics=orig_topics,
                    rewritten_title=cand_title,
                    rewritten_content=cand_content,
                    rewritten_topics=cand_topics,
                    model=llm_cfg["model"],
                    status="success",
                    error_message="",
                    attempts=attempt,
                    prompt_snapshot=pcfg["prompt"],
                    workspace_user=workspace_user,
                )
                logger.info(
                    "[platform_ai_rewrite] 改写成功 platform=%s code=%s attempts=%d triggers=%s",
                    platform_key,
                    row_code,
                    attempt,
                    triggers,
                )
                return {
                    "rewritten": True,
                    "cache_hit": False,
                    "history_id": hist_id,
                    "triggers": triggers,
                    "title": cand_title,
                    "content": cand_content,
                    "topics_raw": cand_topics,
                    "model": llm_cfg["model"],
                    "attempts": attempt,
                }

            # 二次校验未通过：计算精确超额并逐轮压紧安全目标，强制大幅压缩/重写
            last_err = f"AI 改写结果未通过合规校验: {'；'.join(recheck['triggers'])}"
            logger.warning(
                "[platform_ai_rewrite] 第 %d/%d 次改写未通过复检 platform=%s code=%s: %s",
                attempt,
                max_attempts,
                platform_key,
                row_code,
                last_err,
            )
            correction_lines: list[str] = [
                f"第 {attempt} 版改写未通过系统硬校验：{'；'.join(recheck['triggers'])}。",
                f"上一版实际字数：标题={len(cand_title)}字，正文={len(cand_content)}字。",
            ]
            if recheck["matched_keywords"]:
                correction_lines.append(
                    f"- 仍残留违禁词：{', '.join(recheck['matched_keywords'])}，必须彻底删除或换用完全不含这些字眼的表达。"
                )
            if check_content_len and len(cand_content) > max_c:
                # 逐轮压紧压缩比例：第 1 次失败后目标 0.72*max_c，第 2 次及以后 0.62*max_c
                ratio = 0.72 if attempt == 1 else 0.62
                retry_target = max(20, int(max_c * ratio))
                over_by = len(cand_content) - max_c
                cut_need = max(over_by + 30, len(cand_content) - retry_target)
                correction_lines.append(
                    f"- 正文仍超出硬上限 {over_by} 字！禁止只在上一版上小修小补，必须大刀阔斧删减至少 {cut_need} 字，"
                    f"直接重写为不超过 {retry_target} 字的精炼版本（请合并多条编号清单、删去冗余举例与铺垫，宁短勿超）。"
                )
            if check_title_len and len(cand_title) > max_t:
                retry_t_target = max(min_t, int(max_t * 0.80))
                correction_lines.append(
                    f"- 标题仍超出上限 {len(cand_title) - max_t} 字，请直接压缩至 {retry_t_target} 字以内（绝不超过 {max_t} 字）。"
                )
            elif check_title_len and min_t > 0 and len(cand_title) < min_t:
                correction_lines.append(
                    f"- 标题不足 {min_t} 字，请补充完整至 {min_t} ~ {max_t} 字之间。"
                )
            correction_lines.append("请严格修正后，仅输出合规的 JSON 对象。")

            # 仅因超字数失败时基于原始上下文重置纠偏，避免旧长稿锚定导致模型反复复读
            if recheck["content_issue"] and not recheck["matched_keywords"]:
                messages = [
                    *base_messages,
                    {"role": "user", "content": "\n".join(correction_lines)},
                ]
            else:
                messages.append({"role": "assistant", "content": raw_reply})
                messages.append({"role": "user", "content": "\n".join(correction_lines)})
        except Exception as exc:
            last_err = str(exc)
            logger.warning(
                "[platform_ai_rewrite] 第 %d/%d 次调用异常 platform=%s code=%s: %s",
                attempt,
                max_attempts,
                platform_key,
                row_code,
                last_err,
            )
            if "API Key" in last_err or "HTTP 401" in last_err or "HTTP 403" in last_err:
                break

    # 全部重试均失败：记录失败历史并按 on_failure 策略拦截或降级
    hist_id = _record_history(
        run_id=run_id,
        task_id=task_id,
        row_code=row_code,
        platform_key=platform_key,
        account_name=account_name,
        source=source,
        content_hash=content_hash,
        rule_hash=rule_hash,
        triggers=triggers,
        original_title=orig_title,
        original_content=orig_content,
        original_topics=orig_topics,
        rewritten_title=cand_title if cand_title != orig_title else "",
        rewritten_content=cand_content if cand_content != orig_content else "",
        rewritten_topics=cand_topics if cand_topics != orig_topics else "",
        model=llm_cfg["model"],
        status="failed",
        error_message=last_err,
        attempts=max_attempts,
        prompt_snapshot=pcfg["prompt"],
        workspace_user=workspace_user,
    )

    if pcfg.get("on_failure", "block") == "fallback":
        logger.warning(
            "[platform_ai_rewrite] 改写失败但策略为 fallback，降级使用原文继续发送 platform=%s code=%s: %s",
            platform_key,
            row_code,
            last_err,
        )
        return {
            "rewritten": False,
            "cache_hit": False,
            "history_id": hist_id,
            "triggers": triggers,
            "title": orig_title,
            "content": orig_content,
            "topics_raw": orig_topics,
            "model": llm_cfg["model"],
            "attempts": max_attempts,
            "fallback_error": last_err,
        }

    raise AIRewriteBlockedError(
        f"[{pcfg['platform_name']}] 触发审查({'；'.join(triggers)})但 AI 改写失败，已拦截发布: {last_err}"
    )


# ---------------------------------------------------------------------------
# 改写历史查询与清理
# ---------------------------------------------------------------------------

def list_rewrite_history(
    *,
    platform: str = "",
    status: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    _ensure_ready()
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    offset = (page - 1) * page_size

    conds: list[str] = []
    params: list[Any] = []
    if platform and platform in PLATFORM_META:
        conds.append("platform = ?")
        params.append(platform)
    if status in ("success", "cache_hit", "failed"):
        conds.append("status = ?")
        params.append(status)
    kw = (keyword or "").strip()
    if kw:
        like = f"%{kw}%"
        conds.append(
            "(row_code LIKE ? OR original_title LIKE ? OR rewritten_title LIKE ? OR triggers_json LIKE ? OR account_name LIKE ?)"
        )
        params.extend([like, like, like, like, like])

    where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""

    with _connect() as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS cnt FROM platform_ai_rewrite_history{where_sql}",
                params,
            ).fetchone()["cnt"]
            or 0
        )
        rows = conn.execute(
            f"""
            SELECT * FROM platform_ai_rewrite_history
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["triggers"] = json.loads(d.get("triggers_json") or "[]")
        except Exception:
            d["triggers"] = []
        items.append(d)

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
    }


def delete_rewrite_history(record_id: str) -> bool:
    _ensure_ready()
    with _connect() as conn:
        cnt = conn.execute(
            "DELETE FROM platform_ai_rewrite_history WHERE id = ?", (record_id,)
        ).rowcount
        conn.commit()
    return cnt > 0
