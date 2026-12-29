"""
统一数据库适配层 — 同时支持 PostgreSQL 17（默认连服务器）与本地 SQLite 单机模式。

配置方式（支持根目录 .env 或环境变量）：
- SAU_DB_MODE=postgres | sqlite（未设置时，若存在 DATABASE_URL 则默认 postgres，否则 sqlite）
- DATABASE_URL=postgresql://user:pass@host:5432/dbname
- 可选内置加密 SSH 隧道（无需在云服务器公网开放 5432）：
    SAU_DB_SSH_HOST=59.110.52.123
    SAU_DB_SSH_PORT=22
    SAU_DB_SSH_USER=qianfan_tunnel
    SAU_DB_SSH_KEY=data/db/qianfan_tunnel.key
    SAU_DB_SSH_REMOTE_HOST=127.0.0.1
    SAU_DB_SSH_REMOTE_PORT=5432
- SAU_NODE_ID：本机节点标识（多机共享 PG 时用于隔离任务归属，默认取主机名）
- SAU_ENABLE_SCHEDULER：是否启用后台定时任务（默认 1，并配合 PG Advisory Lock 防重）
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
import logging
import os
from pathlib import Path
import re
import select
import socket
import socketserver
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlparse, urlunparse

from conf import BASE_DIR
from util._logger import get_channel_logger

logger = get_channel_logger("db")

# 避免 paramiko 握手 DEBUG 日志刷屏
logging.getLogger("paramiko").setLevel(logging.WARNING)
logging.getLogger("psycopg.pool").setLevel(logging.WARNING)

REPO_ROOT = Path(__file__).resolve().parent.parent

try:
    import psycopg
    from psycopg_pool import ConnectionPool
    _HAS_PSYCOPG = True
except ImportError:  # pragma: no cover
    psycopg = None
    ConnectionPool = None
    _HAS_PSYCOPG = False


# ──────────── 统一异常类型 ────────────

if _HAS_PSYCOPG:
    IntegrityError: tuple[type[BaseException], ...] = (
        sqlite3.IntegrityError,
        psycopg.IntegrityError,
    )
    OperationalError: tuple[type[BaseException], ...] = (
        sqlite3.OperationalError,
        psycopg.OperationalError,
        psycopg.errors.UndefinedColumn,
        psycopg.errors.UndefinedTable,
        psycopg.errors.DuplicateColumn,
    )
    DatabaseError: tuple[type[BaseException], ...] = (
        sqlite3.Error,
        psycopg.Error,
    )
else:  # pragma: no cover
    IntegrityError = (sqlite3.IntegrityError,)
    OperationalError = (sqlite3.OperationalError,)
    DatabaseError = (sqlite3.Error,)


# ──────────── 环境变量 / .env 读取 ────────────

def load_dotenv_files() -> None:
    """轻量加载项目根目录 .env（不覆盖已有环境变量）。"""
    candidates = [REPO_ROOT / ".env", BASE_DIR / ".env"]
    for env_path in candidates:
        if not env_path.is_file():
            continue
        try:
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
        except Exception as exc:
            logger.warning("[db] 读取 %s 失败: %s", env_path, exc)


load_dotenv_files()


def get_db_mode() -> str:
    mode = (os.environ.get("SAU_DB_MODE") or "").strip().lower()
    if mode in ("sqlite", "sqlite3", "local"):
        return "sqlite"
    if mode in ("pg", "postgres", "postgresql", "server"):
        return "postgres"
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    if dsn.startswith(("postgres://", "postgresql://")):
        return "postgres"
    return "sqlite"


def is_postgres() -> bool:
    return get_db_mode() == "postgres"


def get_node_id() -> str:
    return (os.environ.get("SAU_NODE_ID") or "").strip() or socket.gethostname()


def is_scheduler_enabled() -> bool:
    val = (os.environ.get("SAU_ENABLE_SCHEDULER", "1") or "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def get_sqlite_path() -> Path:
    return BASE_DIR / "db" / "database.db"


# ──────────── 内置加密 SSH 隧道（仅端口转发） ────────────

class _SSHTunnelManager:
    """线程安全的本地 TCP → SSH 远程端口转发器，带断线自动重连。"""

    def __init__(
        self,
        ssh_host: str,
        ssh_port: int,
        ssh_user: str,
        ssh_key_path: Path,
        remote_host: str,
        remote_port: int,
    ):
        self.ssh_host = ssh_host
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_key_path = ssh_key_path
        self.remote_host = remote_host
        self.remote_port = remote_port

        self._lock = threading.Lock()
        self._client = None
        self._server = None
        self._thread = None
        self.local_port: int | None = None

    def _load_pkey(self):
        import paramiko
        key_str = str(self.ssh_key_path)
        for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
            try:
                return cls.from_private_key_file(key_str)
            except Exception:
                continue
        raise RuntimeError(f"无法加载 SSH 私钥文件: {key_str}")

    def _ensure_transport(self):
        import paramiko
        with self._lock:
            if self._client is not None:
                tr = self._client.get_transport()
                if tr is not None and tr.is_active():
                    return tr
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None

            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            pkey = self._load_pkey()
            client.connect(
                hostname=self.ssh_host,
                port=self.ssh_port,
                username=self.ssh_user,
                pkey=pkey,
                timeout=10,
                banner_timeout=10,
                auth_timeout=10,
                allow_agent=False,
                look_for_keys=False,
            )
            tr = client.get_transport()
            if tr is not None:
                tr.set_keepalive(20)
            self._client = client
            logger.info(
                "[db] SSH 隧道已连接 %s@%s:%s -> %s:%s",
                self.ssh_user, self.ssh_host, self.ssh_port,
                self.remote_host, self.remote_port,
            )
            return tr

    def start(self) -> int:
        if self.local_port is not None:
            return self.local_port

        # 启动前先验证一次 SSH 连接，快速暴露配置问题
        self._ensure_transport()
        manager = self

        class _ForwardHandler(socketserver.BaseRequestHandler):
            def handle(self):
                chan = None
                try:
                    tr = manager._ensure_transport()
                    chan = tr.open_channel(
                        "direct-tcpip",
                        (manager.remote_host, manager.remote_port),
                        self.request.getpeername(),
                        timeout=10,
                    )
                except Exception as exc:
                    logger.warning("[db] SSH 隧道转发通道打开失败: %s", exc)
                    return

                try:
                    while True:
                        r, _, _ = select.select([self.request, chan], [], [], 30)
                        if not r:
                            continue
                        if self.request in r:
                            data = self.request.recv(65536)
                            if not data:
                                break
                            chan.sendall(data)
                        if chan in r:
                            data = chan.recv(65536)
                            if not data:
                                break
                            self.request.sendall(data)
                except Exception:
                    pass
                finally:
                    try:
                        if chan is not None:
                            chan.close()
                    except Exception:
                        pass

        class _ThreadingForwardServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _ThreadingForwardServer(("127.0.0.1", 0), _ForwardHandler)
        self.local_port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="pg-ssh-tunnel",
            daemon=True,
        )
        self._thread.start()
        logger.info("[db] 本地 PG 加密隧道监听 127.0.0.1:%d", self.local_port)
        return self.local_port

    def stop(self):
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
        self.local_port = None


_tunnel_lock = threading.Lock()
_tunnel_instance: _SSHTunnelManager | None = None
_pool_lock = threading.Lock()
_pg_pool: Any = None


def _resolve_ssh_key_path(raw_path: str) -> Path:
    p = Path(raw_path)
    if p.is_absolute():
        return p
    for base in (REPO_ROOT, BASE_DIR):
        candidate = base / p
        if candidate.is_file():
            return candidate
    return REPO_ROOT / p


def _effective_pg_dsn() -> str:
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    if not dsn:
        raise RuntimeError(
            "当前为 PostgreSQL 模式（SAU_DB_MODE=postgres），但未配置 DATABASE_URL。"
            "请在根目录 .env 中配置 DATABASE_URL，或设置 SAU_DB_MODE=sqlite 切回本地单机模式。"
        )
    ssh_host = (os.environ.get("SAU_DB_SSH_HOST") or "").strip()
    if not ssh_host:
        return dsn

    global _tunnel_instance
    with _tunnel_lock:
        if _tunnel_instance is None:
            ssh_port = int(os.environ.get("SAU_DB_SSH_PORT") or "22")
            ssh_user = (os.environ.get("SAU_DB_SSH_USER") or "qianfan_tunnel").strip()
            ssh_key = _resolve_ssh_key_path(
                (os.environ.get("SAU_DB_SSH_KEY") or "data/db/qianfan_tunnel.key").strip()
            )
            remote_host = (os.environ.get("SAU_DB_SSH_REMOTE_HOST") or "127.0.0.1").strip()
            remote_port = int(os.environ.get("SAU_DB_SSH_REMOTE_PORT") or "5432")
            _tunnel_instance = _SSHTunnelManager(
                ssh_host=ssh_host,
                ssh_port=ssh_port,
                ssh_user=ssh_user,
                ssh_key_path=ssh_key,
                remote_host=remote_host,
                remote_port=remote_port,
            )
            _tunnel_instance.start()
        local_port = _tunnel_instance.local_port

    parsed = urlparse(dsn)
    userinfo = ""
    if parsed.username:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    new_netloc = f"{userinfo}127.0.0.1:{local_port}"
    return urlunparse(parsed._replace(netloc=new_netloc))


def _get_pg_pool():
    global _pg_pool
    if _pg_pool is not None:
        return _pg_pool
    if not _HAS_PSYCOPG:
        raise RuntimeError(
            "缺少 psycopg / psycopg_pool 依赖，请执行 pip install -r backend/requirements.txt"
        )
    with _pool_lock:
        if _pg_pool is None:
            dsn = _effective_pg_dsn()
            _pg_pool = ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=int(os.environ.get("SAU_DB_POOL_MAX", "12")),
                timeout=15.0,
                max_idle=180.0,
                kwargs={
                    "options": "-c timezone=UTC",
                },
                open=True,
            )
            logger.info("[db] PostgreSQL 17 连接池已就绪")
    return _pg_pool


def _shutdown_resources():
    global _pg_pool, _tunnel_instance
    if _pg_pool is not None:
        try:
            _pg_pool.close()
        except Exception:
            pass
        _pg_pool = None
    if _tunnel_instance is not None:
        try:
            _tunnel_instance.stop()
        except Exception:
            pass
        _tunnel_instance = None


atexit.register(_shutdown_resources)


# ──────────── DualRow（兼容 sqlite3.Row 的下标 + 字典 + 解包 + camelCase） ────────────

# PostgreSQL 未加双引号的列名会折叠为小写，而前端与历史代码依赖以下驼峰键名
_CANONICAL_COL_NAMES = {
    "filepath": "filePath",
    "username": "userName",
}


def _normalize_pg_value(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, Decimal):
        if val == val.to_integral_value():
            return int(val)
        return float(val)
    return val


class DualRow:
    """与 sqlite3.Row 行为一致的行对象：
    - 支持下标访问 row[0] / 切片 row[:2]
    - 支持按列名访问 row['filePath'] / row['filepath']（大小写不敏感）
    - 支持 dict(row)（通过 keys() 返回与 SQLite 一致的列名）
    - 支持解包 a, b = row（__iter__ 迭代值）
    """

    __slots__ = ("_keys", "_values", "_index_map")

    def __init__(self, columns: list[str], raw_values: tuple[Any, ...]):
        norm_keys = [_CANONICAL_COL_NAMES.get(c.lower(), c) for c in columns]
        norm_vals = tuple(_normalize_pg_value(v) for v in raw_values)
        self._keys = norm_keys
        self._values = norm_vals
        idx: dict[str, int] = {}
        for i, k in enumerate(norm_keys):
            idx[k] = i
            idx[k.lower()] = i
        self._index_map = idx

    def keys(self) -> list[str]:
        return list(self._keys)

    def get(self, key: str, default: Any = None) -> Any:
        i = self._index_map.get(key)
        if i is None:
            i = self._index_map.get(key.lower())
        return self._values[i] if i is not None else default

    def __getitem__(self, key: int | slice | str) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        i = self._index_map.get(key)
        if i is None:
            i = self._index_map.get(key.lower())
        if i is None:
            raise KeyError(key)
        return self._values[i]

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            return key in self._index_map or key.lower() in self._index_map
        return False

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"DualRow({dict(zip(self._keys, self._values))!r})"


# ──────────── SQL 方言转换（SQLite 风格 → PostgreSQL 17） ────────────

_RE_INSERT_OR_IGNORE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_RE_BEGIN_IMMEDIATE = re.compile(r"^\s*BEGIN\s+(?:IMMEDIATE|EXCLUSIVE|DEFERRED)\s*;?\s*$", re.IGNORECASE)


def translate_sql_for_pg(sql: str, has_params: bool = False) -> str:
    """将项目内标准 SQLite 风格 SQL 转为 PostgreSQL 17 兼容语句。

    - 词法跳过单引号/双引号字面量，安全地把 `?` 转为 `%s`
    - 有参数时把 SQL 中的字面 `%` 转义为 `%%`（避免 LIKE '%x%' 被 psycopg 误判）
    - 处理 `BEGIN IMMEDIATE` 与 `INSERT OR IGNORE INTO ...`
    """
    stripped = sql.strip()
    if _RE_BEGIN_IMMEDIATE.match(stripped):
        return "BEGIN"

    # 若存在 INSERT OR IGNORE INTO，转为 INSERT INTO ... ON CONFLICT DO NOTHING
    add_conflict_nothing = False
    if _RE_INSERT_OR_IGNORE.search(sql):
        sql = _RE_INSERT_OR_IGNORE.sub("INSERT INTO", sql, count=1)
        if "ON CONFLICT" not in sql.upper():
            add_conflict_nothing = True

    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    while i < n:
        ch = sql[i]
        if in_single:
            out.append("%%" if (ch == "%" and has_params) else ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
        elif in_double:
            out.append("%%" if (ch == "%" and has_params) else ch)
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                in_double = False
            i += 1
        else:
            if ch == "'":
                in_single = True
                out.append(ch)
            elif ch == '"':
                in_double = True
                out.append(ch)
            elif ch == "?":
                out.append("%s")
            elif ch == "%" and has_params:
                out.append("%%")
            else:
                out.append(ch)
            i += 1

    result = "".join(out)
    if add_conflict_nothing:
        r_strip = result.rstrip()
        if r_strip.endswith(";"):
            result = r_strip[:-1] + " ON CONFLICT DO NOTHING;"
        else:
            result = r_strip + " ON CONFLICT DO NOTHING"
    return result


# ──────────── PostgreSQL Cursor / Connection 包装器 ────────────

class PgCursor:
    def __init__(self, raw_cursor, use_row_object: bool = True):
        self._cur = raw_cursor
        self._use_row_object = use_row_object
        self._cols: list[str] | None = None
        self.lastrowid: int | None = None

    def _refresh_cols(self):
        if self._cur.description:
            self._cols = [d.name for d in self._cur.description]
        else:
            self._cols = None

    def _wrap_row(self, row):
        if row is None:
            return None
        if self._cols is None:
            return row
        return DualRow(self._cols, row)

    def execute(self, sql: str, params: Any = None):
        has_params = params is not None and (not isinstance(params, (tuple, list)) or len(params) > 0)
        pg_sql = translate_sql_for_pg(sql, has_params=has_params)
        if has_params:
            self._cur.execute(pg_sql, params)
        else:
            self._cur.execute(pg_sql)
        self._refresh_cols()
        return self

    def executemany(self, sql: str, seq_of_params):
        pg_sql = translate_sql_for_pg(sql, has_params=True)
        self._cur.executemany(pg_sql, seq_of_params)
        self._refresh_cols()
        return self

    def fetchone(self):
        return self._wrap_row(self._cur.fetchone())

    def fetchall(self):
        rows = self._cur.fetchall()
        if self._cols is None:
            return rows
        return [DualRow(self._cols, r) for r in rows]

    def fetchmany(self, size: int = 1):
        rows = self._cur.fetchmany(size)
        if self._cols is None:
            return rows
        return [DualRow(self._cols, r) for r in rows]

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    @property
    def description(self):
        return self._cur.description

    def __iter__(self):
        for r in self._cur:
            yield self._wrap_row(r)

    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass


class PgConnection:
    """兼容 sqlite3.Connection 常用 API 的连接包装器，关闭时自动归还连接池。"""

    is_postgres = True

    def __init__(self, pool, raw_conn):
        self._pool = pool
        self._conn = raw_conn
        self._closed = False
        self.row_factory: Any = None

    def cursor(self) -> PgCursor:
        return PgCursor(self._conn.cursor(), use_row_object=True)

    def execute(self, sql: str, params: Any = None) -> PgCursor:
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def executemany(self, sql: str, seq_of_params) -> PgCursor:
        cur = self.cursor()
        cur.executemany(sql, seq_of_params)
        return cur

    def executescript(self, script: str):
        for stmt in script.split(";"):
            s = stmt.strip()
            if s:
                self.execute(s)

    def commit(self):
        if not self._closed:
            self._conn.commit()

    def rollback(self):
        if not self._closed:
            self._conn.rollback()

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                if self._conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    self._conn.rollback()
            except Exception:
                pass
            try:
                self._pool.putconn(self._conn)
            except Exception:
                pass

    def __enter__(self) -> "PgConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


# ──────────── 统一连接入口与辅助方法 ────────────

def connect(db_path: str | Path | None = None, *, timeout: float = 15.0, row_factory: Any = None):
    """获取数据库连接。
    - PostgreSQL 模式：从 PG17 连接池借出连接（忽略默认 db_path）。
    - SQLite 模式：连接本地 database.db（支持测试传入自定义 db_path）。
    """
    if is_postgres():
        pool = _get_pg_pool()
        raw_conn = pool.getconn()
        conn = PgConnection(pool, raw_conn)
        if row_factory is not None:
            conn.row_factory = row_factory
        return conn

    target = Path(db_path) if db_path is not None else get_sqlite_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=timeout)
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


def table_exists(conn, table_name: str) -> bool:
    if getattr(conn, "is_postgres", False):
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = ?",
            (table_name.lower(),),
        ).fetchone()
        return row is not None
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def get_table_columns(conn, table_name: str) -> set[str]:
    if getattr(conn, "is_postgres", False):
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = ?",
            (table_name.lower(),),
        ).fetchall()
        return {_CANONICAL_COL_NAMES.get(r[0].lower(), r[0]) for r in rows}
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r[1] for r in rows}


def add_column_if_missing(conn, table_name: str, col_name: str, col_def: str) -> bool:
    """幂等加列：兼容 SQLite 与 PG17，避免 PG 在事务中抛 DuplicateColumn 导致事务中止。"""
    if getattr(conn, "is_postgres", False):
        existing = get_table_columns(conn, table_name)
        if col_name in existing or col_name.lower() in {c.lower() for c in existing}:
            return False
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {col_name} {col_def}")
        return True
    existing = get_table_columns(conn, table_name)
    if col_name in existing or col_name.lower() in {c.lower() for c in existing}:
        return False
    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
    return True


def json_field_not_null_expr(column: str, field_name: str) -> str:
    """返回兼容 SQLite 与 PG17 的 JSON 字段非空判定表达式。"""
    if is_postgres():
        return (
            f"(CASE WHEN {column} IS NOT NULL AND TRIM({column}) LIKE '{{%' "
            f"THEN ({column}::jsonb ->> '{field_name}') ELSE NULL END) IS NOT NULL"
        )
    return f"json_extract({column}, '$.{field_name}') IS NOT NULL"


@contextmanager
def advisory_lock(lock_name: str):
    """多机防重分布式锁：
    - PG17 模式：使用 pg_try_advisory_lock(hashtext(...))，未抢到锁返回 False，不阻塞。
    - SQLite 单机模式：始终返回 True。
    """
    if not is_postgres():
        yield True
        return

    pool = _get_pg_pool()
    raw_conn = pool.getconn()
    acquired = False
    try:
        raw_conn.autocommit = True
        with raw_conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (f"qianfan:{lock_name}",))
            row = cur.fetchone()
            acquired = bool(row and row[0])
        yield acquired
    finally:
        if acquired:
            try:
                with raw_conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (f"qianfan:{lock_name}",))
            except Exception:
                pass
        try:
            raw_conn.autocommit = False
        except Exception:
            pass
        pool.putconn(raw_conn)


def advisory_xact_lock(conn, lock_name: str) -> None:
    """事务级阻塞分布式锁（自动随当前事务 commit/rollback 释放）：
    - PG17 模式：执行 pg_advisory_xact_lock(hashtext(...))，适合毫秒级领稿/状态变更事务。
    - SQLite 单机模式：无操作。
    """
    if not getattr(conn, "is_postgres", False):
        return
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (f"qianfan:{lock_name}",))


# ──────────── 多机 Cookie 同步（独立表 account_cookies，不修改 user_info 列布局） ────────────

def _ensure_account_cookies_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_cookies (
            file_path TEXT PRIMARY KEY,
            account_id INTEGER,
            cookie_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def save_cookie_to_db(cookie_filename: str, account_id: int | None = None, db_path: str | Path | None = None) -> None:
    """将本地 cookiesFile/<cookie_filename> 内容同步写入 account_cookies，供多台电脑共享。"""
    if not cookie_filename:
        return
    cookie_path = Path(BASE_DIR / "cookiesFile" / cookie_filename)
    if not cookie_path.is_file():
        return
    try:
        content = cookie_path.read_text(encoding="utf-8")
    except Exception as exc:
        logger.warning("[db] 读取 Cookie 文件失败 (%s): %s", cookie_filename, exc)
        return
    now_str = datetime.now().isoformat()
    try:
        with connect(db_path) as conn:
            _ensure_account_cookies_table(conn)
            conn.execute(
                """
                INSERT INTO account_cookies (file_path, account_id, cookie_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    account_id = COALESCE(excluded.account_id, account_cookies.account_id),
                    cookie_json = excluded.cookie_json,
                    updated_at = excluded.updated_at
                """,
                (cookie_filename, account_id, content, now_str),
            )
    except Exception as exc:
        logger.warning("[db] 同步 Cookie 到数据库失败 (%s): %s", cookie_filename, exc)


def ensure_cookie_file(cookie_filename: str, db_path: str | Path | None = None) -> Path:
    """确保本地存在最新版本的 cookiesFile/<cookie_filename>。

    - SQLite 模式：直接返回本地路径。
    - PostgreSQL 模式：若本地文件不存在，或数据库中的 updated_at 更新，
      自动从 PG 的 account_cookies 表拉取落盘到本地 cookiesFile/。
    """
    cookies_dir = Path(BASE_DIR / "cookiesFile")
    cookies_dir.mkdir(parents=True, exist_ok=True)
    local_path = cookies_dir / cookie_filename
    if not cookie_filename or not is_postgres():
        return local_path

    try:
        with connect(db_path, row_factory=sqlite3.Row) as conn:
            if not table_exists(conn, "account_cookies"):
                return local_path
            row = conn.execute(
                "SELECT cookie_json, updated_at FROM account_cookies WHERE file_path = ?",
                (cookie_filename,),
            ).fetchone()
        if not row:
            return local_path
        cookie_json = row["cookie_json"] or ""
        updated_at = row["updated_at"] or ""
        if not cookie_json:
            return local_path

        need_write = not local_path.is_file()
        if not need_write and updated_at:
            try:
                remote_ts = datetime.fromisoformat(updated_at).timestamp()
                local_ts = local_path.stat().st_mtime
                if remote_ts > local_ts + 1.0:
                    need_write = True
            except Exception:
                try:
                    if local_path.read_text(encoding="utf-8") != cookie_json:
                        need_write = True
                except Exception:
                    need_write = True

        if need_write:
            tmp_path = local_path.with_suffix(local_path.suffix + ".tmp")
            tmp_path.write_text(cookie_json, encoding="utf-8")
            tmp_path.replace(local_path)
            logger.info("[db] 已从服务器同步账号 Cookie 到本地: %s", cookie_filename)
    except Exception as exc:
        logger.warning("[db] 从服务器拉取 Cookie 失败 (%s): %s", cookie_filename, exc)

    return local_path


def get_db_status_summary() -> dict[str, Any]:
    """返回当前数据库模式与连接状态摘要（不含密码）。"""
    mode = get_db_mode()
    if mode == "postgres":
        dsn = os.environ.get("DATABASE_URL") or ""
        parsed = urlparse(dsn)
        ssh_host = (os.environ.get("SAU_DB_SSH_HOST") or "").strip()
        return {
            "mode": "postgres",
            "host": ssh_host or parsed.hostname or "",
            "database": parsed.path.lstrip("/") if parsed.path else "",
            "user": parsed.username or "",
            "via_ssh_tunnel": bool(ssh_host),
            "node_id": get_node_id(),
            "scheduler_enabled": is_scheduler_enabled(),
            "workspace_user": get_saved_workspace_user(),
        }
    return {
        "mode": "sqlite",
        "path": str(get_sqlite_path()),
        "node_id": get_node_id(),
        "scheduler_enabled": is_scheduler_enabled(),
        "workspace_user": get_saved_workspace_user(),
    }


# ──────────── 轻量用户名工作区隔离（按登录用户名隔离各电脑数据） ────────────

_workspace_ctx = threading.local()


def _workspace_file() -> Path:
    return BASE_DIR / "db" / "workspace_user.json"


def set_workspace_user(username: str | None) -> None:
    _workspace_ctx.user = (username or "").strip()


def clear_workspace_user() -> None:
    _workspace_ctx.user = ""


def get_workspace_user() -> str:
    """获取当前线程（请求/后台任务）绑定的用户名；空串表示未指定（兼容单测/CLI）。"""
    return (getattr(_workspace_ctx, "user", "") or "").strip()


def get_saved_workspace_user() -> str:
    """读取本机持久化的默认登录用户名（供首次打开自动登录与后台保活线程使用）。"""
    import json as _json
    p = _workspace_file()
    if not p.is_file():
        return ""
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
        return str(data.get("username") or "").strip()
    except Exception:
        return ""


def save_local_workspace_user(username: str) -> None:
    """将当前电脑登录的用户名持久化到本地 data/db/workspace_user.json。"""
    import json as _json
    p = _workspace_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    clean = (username or "").strip()
    if not clean:
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
        return
    p.write_text(_json.dumps({"username": clean}, ensure_ascii=False), encoding="utf-8")


def ensure_workspace_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_users (
            username TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            last_login_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_workspaces (
            account_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_aw_user ON account_workspaces(username)"
    )


def bind_account_workspace(
    account_id: int,
    username: str | None = None,
    db_path: str | Path | None = None,
) -> None:
    """将新登录/导入的平台账号绑定到指定用户名（默认取当前上下文用户名）。"""
    user = (username if username is not None else get_workspace_user()).strip()
    if not user or not account_id:
        return
    try:
        with connect(db_path) as conn:
            ensure_workspace_tables(conn)
            conn.execute(
                """
                INSERT INTO account_workspaces (account_id, username)
                VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET username = excluded.username
                """,
                (int(account_id), user),
            )
    except Exception as exc:
        logger.warning("[db] 绑定账号工作区失败 (account=%s, user=%s): %s", account_id, user, exc)


def upsert_app_user(username: str, db_path: str | Path | None = None) -> bool:
    """登记/更新用户名，返回 True 表示首次新建，False 表示已有用户登录。"""
    clean = (username or "").strip()
    if not clean:
        raise ValueError("用户名不能为空")
    now = datetime.now().isoformat()
    with connect(db_path) as conn:
        ensure_workspace_tables(conn)
        existing = conn.execute(
            "SELECT username FROM app_users WHERE username = ?", (clean,)
        ).fetchone()
        is_new = existing is None
        conn.execute(
            """
            INSERT INTO app_users (username, created_at, last_login_at)
            VALUES (?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET last_login_at = excluded.last_login_at
            """,
            (clean, now, now),
        )
    return is_new


def list_app_users(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    try:
        with connect(db_path, row_factory=sqlite3.Row) as conn:
            ensure_workspace_tables(conn)
            rows = conn.execute(
                """
                SELECT u.username, u.created_at, u.last_login_at,
                       COUNT(w.account_id) AS account_count
                FROM app_users u
                LEFT JOIN account_workspaces w ON w.username = u.username
                GROUP BY u.username, u.created_at, u.last_login_at
                ORDER BY u.last_login_at DESC, u.username ASC
                """
            ).fetchall()
            return [
                {
                    "username": r["username"],
                    "created_at": r["created_at"],
                    "last_login_at": r["last_login_at"],
                    "account_count": int(r["account_count"] or 0),
                }
                for r in rows
            ]
    except Exception as exc:
        logger.warning("[db] 查询 app_users 失败: %s", exc)
        return []
