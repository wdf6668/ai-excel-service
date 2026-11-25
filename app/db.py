"""SQLite 数据层：每请求开连接，WAL + busy_timeout，user_version 迁移。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import BASE_DIR

DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "app.db"

SCHEMA_VERSION = 11

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',      -- user | admin
    disabled INTEGER NOT NULL DEFAULT 0,    -- 1=被停用（登录与已有会话都被拒绝）
    llm_mode TEXT NOT NULL DEFAULT 'none',  -- AI 开通：none=未开通 | global=统一API | custom=单独API
    llm_config TEXT NOT NULL DEFAULT '',    -- JSON，custom 模式该客户的单独 {api_base_url,model_name,api_key}
    protected INTEGER NOT NULL DEFAULT 0,    -- 1=受保护账号（任何管理员都不能停用/删除/重置密码/降级）
    tokens_used INTEGER NOT NULL DEFAULT 0,  -- 累计 TOKEN 用量（LLM 响应 usage 求和累加）
    token_limit INTEGER NOT NULL DEFAULT 0,  -- TOKEN 限额，0=不限；用满后自动停用该用户的 AI
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '新会话',
    closed INTEGER NOT NULL DEFAULT 0,   -- 1=已手动关闭（不再出现在标签恢复，历史仍可在使用记录查到）
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id INTEGER NOT NULL,
    role TEXT NOT NULL,               -- user | assistant | error
    content TEXT NOT NULL,
    file_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (conv_id) REFERENCES conversations(id)
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conv_id);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,               -- input | output
    original_name TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    parent_id INTEGER,
    status TEXT NOT NULL DEFAULT 'ok',
    meta_json TEXT NOT NULL DEFAULT '{}',
    conv_id INTEGER,                  -- 归属会话（NULL=未归属/历史全局文件）
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_files_user ON files(user_id);
CREATE INDEX IF NOT EXISTS idx_files_conv ON files(conv_id);

CREATE TABLE IF NOT EXISTS usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_usage_user ON usage_logs(user_id);

-- v8：长期记忆（v10 起按会话隔离：conv_id=归属会话，NULL=旧版跨会话记忆·不再注入）
CREATE TABLE IF NOT EXISTS user_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    content TEXT NOT NULL,               -- 一条记忆（一行一个确定口径）
    conv_id INTEGER,                     -- 归属会话（NULL=旧版全局记忆，不注入任何会话）
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_mem_user ON user_memories(user_id);
CREATE INDEX IF NOT EXISTS idx_mem_conv ON user_memories(conv_id);

-- v9：处理任务运行状态（客户关掉网页后任务仍在后台跑，重开会话能看到「处理中/已完成」）
CREATE TABLE IF NOT EXISTS job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    conv_id INTEGER,
    status TEXT NOT NULL DEFAULT 'running',  -- running | done | failed
    instruction TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_job_conv ON job_runs(conv_id);

-- v11：记事提醒（站内提醒；时间一律存北京时间 'YYYY-MM-DD HH:MM'，与服务器时区无关）
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    conv_id INTEGER,
    content TEXT NOT NULL,               -- 要提醒的事（如「12月1日朋友结婚」）
    remind_at TEXT NOT NULL,             -- 提醒时刻（北京时间）
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | done
    created_at TEXT NOT NULL,
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_remind_due ON reminders(user_id, status, remind_at);
"""


def init_db() -> None:
    DATA_DIR.mkdir(exist_ok=True)
    (DATA_DIR / "jobs").mkdir(exist_ok=True)
    with get_db() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            # v2 迁移：旧库已有 files 表则先补 conv_id 列（否则下面 schema 里的
            # CREATE INDEX ... (conv_id) 会因缺列失败；新库 files 表尚不存在，直接由 schema 创建）
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            if cols and "conv_id" not in cols:
                conn.execute("ALTER TABLE files ADD COLUMN conv_id INTEGER")
            # v3 迁移：旧库 conversations 表补 closed 列（同上，schema 里含该列，先补齐）
            conv_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)")}
            if conv_cols and "closed" not in conv_cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN closed INTEGER NOT NULL DEFAULT 0")
            # v4 迁移：旧库 users 表补 role/disabled 列（管理后台：角色 + 停用）
            user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            if user_cols and "role" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
            if user_cols and "disabled" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
            # v5 迁移：AI 按客户开通（统一API/单独API/未开通）
            if user_cols and "llm_mode" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN llm_mode TEXT NOT NULL DEFAULT 'none'")
            if user_cols and "llm_config" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN llm_config TEXT NOT NULL DEFAULT ''")
            # v6 迁移：受保护账号列，并把 gggige 标为受保护（迁移一次，之后改名不失效）
            if user_cols and "protected" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN protected INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE users SET protected = 1 WHERE username = 'gggige'")
            # v7 迁移：TOKEN 计数与限额（管理单独API客户的用量，用满自动停）
            if user_cols and "tokens_used" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN tokens_used INTEGER NOT NULL DEFAULT 0")
            if user_cols and "token_limit" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN token_limit INTEGER NOT NULL DEFAULT 0")
            # v10 迁移：记忆按会话隔离（新会话不继承旧会话记忆；旧记忆 conv_id=NULL 不再注入）
            mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_memories)")}
            if mem_cols and "conv_id" not in mem_cols:
                conn.execute("ALTER TABLE user_memories ADD COLUMN conv_id INTEGER")
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_one(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    with get_db() as conn:
        return conn.execute(sql, params).fetchone()


def query_all(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with get_db() as conn:
        return conn.execute(sql, params).fetchall()


def execute(sql: str, params: tuple = ()) -> int:
    """执行写语句，返回 lastrowid（自增主键）或 rowcount。"""
    with get_db() as conn:
        cur = conn.execute(sql, params)
        return cur.lastrowid


def get_setting(k: str, default: str = "") -> str:
    """读设置表（k/v），不存在返回 default。"""
    row = query_one("SELECT v FROM settings WHERE k = ?", (k,))
    return row["v"] if row else default


def set_setting(k: str, v: str) -> None:
    """写设置表（upsert）。"""
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (k, v),
        )


def delete_parent_keep_orphans(sql: str, params: tuple = ()) -> int:
    """删除父行但保留子行（孤儿）：独立连接临时关闭外键检查。

    用于「删除账号但保留其数据」——外键 ON 时父行被子行引用会 IntegrityError。
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
