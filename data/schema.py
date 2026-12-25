"""SQLite の接続・スキーマ定義・マイグレーション（詳細設計書 第2章・第9章・第12章）。

既存の仮データ（sample_data/baito_sample.db）を壊さずに、
不足している運用テーブル・インデックス用テーブル・検索用仮想テーブル（FTS5）を補完する。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {
    "store.open_time": "09:00",
    "store.close_time": "21:00",
    "store.closed_weekdays": [],
    "rules.max_consecutive_days": 6,
    "rules.max_patterns_per_day": 1,
    "attendance.late_grace_min": 1,
    "attendance.absence_after_min": 10,
    "attendance.face_enabled": True,
    "attendance.face_threshold": 0.45,
    "support.sales_per_staff": 20000,
    "support.rush_ratio": 1.5,
    "support.rush_check_min": 15,
    "health.enabled": True,
    "health.temp_threshold": 37.5,
    "health.keep_days": 30,
    "index.top_k": 5,
    "index.chunk_chars": 500,
}

# 詳細設計書 第2章（基本テーブル：空DBから作成する場合用）
BASE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS task (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY,
    staff_no TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    available_weekdays TEXT DEFAULT '0,1,2,3,4,5,6',
    available_from TEXT DEFAULT '08:30',
    available_to TEXT DEFAULT '21:30',
    weekly_max_minutes INTEGER DEFAULT 1800,
    is_minor INTEGER DEFAULT 0,
    joined_on TEXT DEFAULT '',
    left_on TEXT DEFAULT '',
    active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS staff_skill (
    staff_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL,
    UNIQUE(staff_id, task_id)
);

CREATE TABLE IF NOT EXISTS shift_pattern (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    break_minutes INTEGER DEFAULT 45
);

CREATE TABLE IF NOT EXISTS staffing_requirement (
    weekday INTEGER NOT NULL,
    pattern_id INTEGER NOT NULL,
    task_id INTEGER,
    required INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS day_off (
    staff_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    kind TEXT NOT NULL,
    memo TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS shift (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    staff_id INTEGER NOT NULL,
    pattern_id INTEGER NOT NULL,
    task_id INTEGER,
    status TEXT DEFAULT 'published'
);

CREATE TABLE IF NOT EXISTS punch (
    id INTEGER PRIMARY KEY,
    staff_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    method TEXT DEFAULT 'face',
    voided INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS product_category (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS product (
    id INTEGER PRIMARY KEY,
    code TEXT,
    name TEXT NOT NULL,
    category_id INTEGER NOT NULL,
    price INTEGER NOT NULL,
    active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS sale_line (
    id INTEGER PRIMARY KEY,
    sold_at TEXT NOT NULL,
    sold_date TEXT NOT NULL,
    sold_hour INTEGER,
    product_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    amount INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS hourly_checkouts (
    sold_date TEXT NOT NULL,
    sold_hour INTEGER NOT NULL,
    checkouts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS health_check (
    staff_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    temp_c REAL,
    retried INTEGER DEFAULT 0,
    self_report TEXT DEFAULT '',
    result TEXT NOT NULL
);
"""

# 詳細設計書 第2章・第12章（運用・AI・インデックス用テーブル）
EXTRA_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    source TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS punch_revision (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    punch_id INTEGER,
    staff_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS support_forecast (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    hour INTEGER NOT NULL,
    predicted_staff INTEGER NOT NULL,
    scheduled_staff INTEGER NOT NULL,
    basis TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(date, hour)
);

CREATE TABLE IF NOT EXISTS support_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    hour INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT 'forecast',
    staff_names TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    message_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_action (
    id TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkout_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS index_doc (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    ref_date TEXT,
    title TEXT NOT NULL,
    path TEXT,
    content_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS index_chunk (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES index_doc(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    tokens TEXT NOT NULL DEFAULT '',
    embedding BLOB,
    embedding_model TEXT DEFAULT '',
    embedding_dim INTEGER DEFAULT 0
);

CREATE VIRTUAL TABLE IF NOT EXISTS index_fts USING fts5(
    chunk_id UNINDEXED,
    title,
    tokens,
    tokenize='unicode61'
);
"""

INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS ix_shift_date ON shift(date);
CREATE INDEX IF NOT EXISTS ix_shift_staff_date ON shift(staff_id, date);
CREATE INDEX IF NOT EXISTS ix_punch_staff_at ON punch(staff_id, at);
CREATE INDEX IF NOT EXISTS ix_punch_at ON punch(at);
CREATE INDEX IF NOT EXISTS ix_sale_date_hour ON sale_line(sold_date, sold_hour);
CREATE INDEX IF NOT EXISTS ix_sale_product_date ON sale_line(product_id, sold_date);
CREATE INDEX IF NOT EXISTS ix_day_off_date ON day_off(date);
CREATE INDEX IF NOT EXISTS ix_health_at ON health_check(at);
CREATE INDEX IF NOT EXISTS ix_hourly_checkouts_date ON hourly_checkouts(sold_date, sold_hour);
CREATE INDEX IF NOT EXISTS ix_checkout_event_at ON checkout_event(at);
CREATE INDEX IF NOT EXISTS ix_index_doc_source_date ON index_doc(source, ref_date);
CREATE UNIQUE INDEX IF NOT EXISTS ux_index_doc_identity
    ON index_doc(source, COALESCE(ref_date, ''), title);
CREATE INDEX IF NOT EXISTS ix_index_chunk_doc ON index_chunk(doc_id);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """WAL モード・外部キー有効で SQLite に接続する。"""
    path = Path(db_path)
    if str(db_path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    if str(db_path) != ":memory:":
        con.execute("PRAGMA journal_mode = WAL")
    return con


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")').fetchall()}


def ensure_schema(con: sqlite3.Connection) -> None:
    """不足テーブル・列・インデックス・既定設定を冪等に作成する。"""
    con.executescript(BASE_TABLES_SQL)
    con.executescript(EXTRA_TABLES_SQL)

    # 既存の仮データ DB の punch テーブルに voided 列が無ければ追加（物理削除せず無効化するため）
    if "voided" not in _table_columns(con, "punch"):
        con.execute("ALTER TABLE punch ADD COLUMN voided INTEGER DEFAULT 0")

    con.executescript(INDEXES_SQL)

    now = datetime.now().isoformat(timespec="seconds")
    for key, val in DEFAULT_SETTINGS.items():
        con.execute(
            "INSERT OR IGNORE INTO setting(key, value, updated_at) VALUES (?, ?, ?)",
            (key, json.dumps(val, ensure_ascii=False), now),
        )
    con.commit()


def get_setting(con: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = con.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return json.loads(row["value"])


def set_setting(con: sqlite3.Connection, key: str, value: Any) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    con.execute(
        """
        INSERT INTO setting(key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, json.dumps(value, ensure_ascii=False), now),
    )
    con.commit()
