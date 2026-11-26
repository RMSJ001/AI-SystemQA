"""Memory System · 存储：短期（内存）+ 长期（SQLite 持久化）。"""
import time
from app import paths
from app.core.config import get_config
from app.core.db import get_conn
from app.core.logging import logger


class MemoryStore:
    def __init__(self):
        cfg = get_config().get("memory", {})
        self.db_path = str(paths.resolve(cfg.get("db_path") or "data/memory.db"))
        self.short_max = cfg.get("short_term_max", 20)
        self.short: dict = {}  # session_id -> [ {role, content} ]
        self._init_db()

    def _init_db(self):
        conn = get_conn(self.db_path)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS long_term (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   session_id TEXT,
                   role TEXT,
                   content TEXT,
                   ts REAL
               )"""
        )
        conn.commit()
        conn.close()

    def add_short(self, session_id: str, role: str, content: str):
        lst = self.short.setdefault(session_id, [])
        lst.append({"role": role, "content": content})
        if len(lst) > self.short_max:
            lst.pop(0)

    def add_long(self, session_id: str, role: str, content: str):
        conn = get_conn(self.db_path)
        conn.execute(
            "INSERT INTO long_term(session_id, role, content, ts) VALUES(?,?,?,?)",
            (session_id, role, content, time.time()),
        )
        conn.commit()
        conn.close()

    def get_short(self, session_id: str) -> list:
        return list(self.short.get(session_id, []))

    def get_recent_long(self, session_id: str, limit: int = 10) -> list:
        conn = get_conn(self.db_path)
        rows = conn.execute(
            "SELECT role, content FROM long_term WHERE session_id=? ORDER BY ts DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        conn.close()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def count_long(self, session_id: str = None) -> int:
        conn = get_conn(self.db_path)
        if session_id:
            n = conn.execute(
                "SELECT COUNT(*) FROM long_term WHERE session_id=?", (session_id,)
            ).fetchone()[0]
        else:
            n = conn.execute("SELECT COUNT(*) FROM long_term").fetchone()[0]
        conn.close()
        return n

    def clear_long(self, session_id: str = None):
        conn = get_conn(self.db_path)
        if session_id:
            conn.execute("DELETE FROM long_term WHERE session_id=?", (session_id,))
        else:
            conn.execute("DELETE FROM long_term")
        conn.commit()
        conn.close()

    def list_sessions(self, limit: int = 20) -> list:
        conn = get_conn(self.db_path)
        rows = conn.execute(
            "SELECT DISTINCT session_id FROM long_term ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        return [r["session_id"] for r in rows]


logger.info("MemoryStore 就绪")
