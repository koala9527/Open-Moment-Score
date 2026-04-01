from __future__ import annotations

import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "open_moment_score.db"

DEFAULT_CONFIG = {
    "api_key": "",
    "base_url": "https://api.siliconflow.cn/v1",
    "model": "deepseek-ai/DeepSeek-V3",
    "prompt": (
        "你是一个内容冷启动运营助手，需要为社交产品的帖子标题做0到100分的质量评分。\n"
        "评分目标：帮助产品筛出适合首页热启动分发、容易产生互动、表达自然的标题。\n"
        "请重点考虑：吸引力、真实感、互动潜力、表达清晰度。\n\n"
        "参考人工样本：\n{samples}\n\n"
        "你会收到一个JSON数组，里面有最多100条待评分数据，每条包含id和title。\n"
        "请返回纯JSON对象，不要Markdown，不要解释。格式必须是：\n"
        "{\"results\":[{\"id\":1,\"score\":82,\"reason\":\"互动感强，表达自然\",\"matched_sample\":\"今晚有人吗\"}]}\n"
        "要求：\n"
        "1. 必须覆盖输入中的每个id，不能遗漏、不能新增。\n"
        "2. score必须是0-100整数。\n"
        "3. reason控制在20字以内。\n"
        "4. matched_sample从人工样本里挑最像的一条；如果没有明显相似项就返回空字符串。\n"
        "5. 请只输出JSON对象。"
    ),
    "pass_score": "70",
    "batch_size": "100",
}

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS app_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sample_titles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL UNIQUE,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS raw_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    city TEXT,
    city_id INTEGER,
    created_at TEXT,
    thumbnail TEXT,
    image_links TEXT NOT NULL DEFAULT '[]',
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS score_results (
    item_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'success',
    score REAL,
    passed INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    matched_sample TEXT,
    model TEXT,
    prompt_version TEXT,
    raw_response TEXT,
    error_text TEXT,
    scored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(item_id) REFERENCES raw_items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    error TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE VIRTUAL TABLE IF NOT EXISTS raw_items_fts USING fts5(
    title,
    content='raw_items',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS raw_items_ai AFTER INSERT ON raw_items BEGIN
    INSERT INTO raw_items_fts(rowid, title) VALUES (new.id, new.title);
END;

CREATE TRIGGER IF NOT EXISTS raw_items_ad AFTER DELETE ON raw_items BEGIN
    INSERT INTO raw_items_fts(raw_items_fts, rowid, title) VALUES('delete', old.id, old.title);
END;

CREATE TRIGGER IF NOT EXISTS raw_items_au AFTER UPDATE ON raw_items BEGIN
    INSERT INTO raw_items_fts(raw_items_fts, rowid, title) VALUES('delete', old.id, old.title);
    INSERT INTO raw_items_fts(rowid, title) VALUES (new.id, new.title);
END;
"""


def get_conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(SCHEMA_SQL)
        for key, value in DEFAULT_CONFIG.items():
            conn.execute(
                """
                INSERT INTO app_config (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()
