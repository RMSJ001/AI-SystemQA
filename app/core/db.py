"""数据访问层：SQLite 连接助手（记忆持久化使用）。"""
import sqlite3

from app import paths


def get_conn(db_path: str) -> sqlite3.Connection:
    p = paths.resolve(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    return conn
