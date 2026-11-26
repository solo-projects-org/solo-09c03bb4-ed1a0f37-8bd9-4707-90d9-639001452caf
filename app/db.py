"""SQLite 连接与表结构。

表 segment：一段连续采样，samples 为 float64 小端 BLOB。
表 window_spectrum：每个有效窗（256 点齐全）的预计算单边均方谱，
能量查询只允许访问这张表，不再回读 segment.samples。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS segment (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    start_sample INTEGER NOT NULL,
    n_samples    INTEGER NOT NULL,
    fs           INTEGER NOT NULL DEFAULT 256,
    name         TEXT,
    source_file  TEXT,
    samples      BLOB    NOT NULL,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    CHECK (start_sample >= 0),
    CHECK (n_samples > 0),
    CHECK (fs = 256)
);

CREATE TABLE IF NOT EXISTS window_spectrum (
    window_start INTEGER PRIMARY KEY,
    n_samples    INTEGER NOT NULL,
    fs           INTEGER NOT NULL,
    n_bins       INTEGER NOT NULL,
    power        BLOB    NOT NULL,
    total_ms     REAL    NOT NULL,
    updated_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_window_start ON window_spectrum(window_start);
"""


def connect(db_path: str) -> sqlite3.Connection:
    """打开一个配置好 row_factory / 外键 / WAL 的连接。"""
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    # 与 connect(timeout=30) 等价的显式忙等：写锁竞争时最多等 30s 而不是立刻报错。
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        # 某些受限文件系统不支持 WAL，退回默认回滚日志也能保证事务。
        pass
    return conn


@contextmanager
def immediate_transaction(conn: sqlite3.Connection):
    """以 ``BEGIN IMMEDIATE`` 开启的串行写事务。

    关键：必须在**读取任何作为定位 / 校验依据的库内状态之前**拿到写锁。
    这样并发的两笔换报 / 撤段会被 SQLite 串行化：后拿到锁的一笔读到的是
    前一笔已提交的状态，“旧范围 / 该起点是否还有段 / 是否重叠”都以本操作
    生效前的最新库内状态为准，不会再使用事务外读到的陈旧范围。

    正常退出提交；任何异常回滚，段与窗谱一起保持旧状态。

    兼容性：若调用方（常见于测试或外层批量编排）已经在该连接上开启了事务，
    不再重复发 ``BEGIN``，退出时的提交 / 回滚行为与旧的 ``with conn:`` 一致
    （等价于嵌套使用连接上下文管理器：内层成功也会提交）。
    """
    began_here = not conn.in_transaction
    if began_here:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        # 包括 ServiceError（404/409/400）与谱计算异常：全部回滚。
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        # 调用方可能已自行 commit；in_transaction 为假时不重复提交。
        if conn.in_transaction:
            conn.commit()


def init_db(db_path: str) -> None:
    """幂等建表。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
