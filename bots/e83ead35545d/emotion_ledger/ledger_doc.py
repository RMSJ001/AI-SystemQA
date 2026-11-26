"""情绪值账本 · 唯一文档渲染器（2026-11-10 规范化）。

账本功能现在只维护**一份**文件：

    <主目录>/情绪值账本.md

内容 = frontmatter + 「## 1. 每人汇总（按累计值降序）」两列表
（用户 / 累计负面情绪值），供《3B群回复》按提问者昵称查「累计负面情绪值」列。

主目录由包根 ``view_emotion.path`` 一行指定，默认
``D:\\Obsdian Vault\\WechatBot-KB\\Rule``；手动 bat 与触发词自动刷新共用它。

本模块被两处复用，保证任何入口写出来的内容完全一致：
  * 能力包 ``handler.py``：每笔有效账后**实时**原子重写（主写入点）；
  * 包根 ``view_emotion.py``：手动双击 bat / 群里发触发词时幂等刷新。

不再产出：每人档案、``_情绪值账本.md`` 标记块、``野生系统-User.md`` 快照注入。
``野生系统-User.md`` 回归「写 User 习惯」的用途，代码不再碰它。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

BOT_ID = "e83ead35545d"
DOC_NAME = "情绪值账本.md"
TITLE = "## 1. 每人汇总（按累计值降序）"
HINT_NAME = "view_emotion.path"
DEFAULT_DIR = r"D:\Obsdian Vault\WechatBot-KB\Rule"


def hint_dir(root: Path) -> str:
    """读包根 view_emotion.path：跳过注释/空行，取第一行路径。"""
    hint = Path(root) / HINT_NAME
    try:
        if hint.is_file():
            for ln in hint.read_text(encoding="utf-8",
                                     errors="ignore").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    return ln.strip('"').strip("'")
    except OSError:
        pass
    return ""


def target_dir(root: Path, ctx: dict | None = None) -> Path:
    """账本主目录：包根 view_emotion.path ＞ ctx.vault_root/Rule ＞ 默认值。"""
    raw = hint_dir(root)
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else Path(root) / p
    vr = str((ctx or {}).get("vault_root") or "").strip()
    if vr:
        p = Path(vr)
        return p if p.name == "Rule" else p / "Rule"
    return Path(DEFAULT_DIR)


def _rows(conn: sqlite3.Connection | None, db_path: Path) -> list[tuple]:
    if conn is None:
        if not db_path.is_file():
            return []
        conn = sqlite3.connect(str(db_path), timeout=10)
        close = True
    else:
        close = False
    try:
        try:
            return conn.execute(
                "SELECT user, total_after FROM entries "
                "WHERE bot_id=? ORDER BY id ASC", (BOT_ID,)).fetchall()
        except sqlite3.OperationalError:
            return conn.execute(
                "SELECT user, total_after FROM entries "
                "ORDER BY id ASC").fetchall()
    finally:
        if close:
            conn.close()


def render(db_path: Path | None = None,
           conn: sqlite3.Connection | None = None) -> str:
    """整篇文档文本；只含汇总表，没有其它章节。"""
    if db_path is None:
        db_path = Path("data") / "bots" / BOT_ID / "emotion_ledger.db"
    latest: dict[str, int] = {}
    for name, total in _rows(conn, Path(db_path)):
        latest[str(name)] = int(total)
    rows = sorted(latest.items(), key=lambda x: -x[1])

    lines = [
        "---",
        "{type: rule, name: 情绪报告, bots: [" + BOT_ID + "]}",
        "---",
        "",
        TITLE,
        "",
        "| 用户 | 累计负面情绪值 |",
        "|---|---|",
    ]
    if rows:
        for name, total in rows:
            lines.append(f"| {name.replace('|', '/')} | {total} |")
    else:
        lines.append("| （暂无账目） | 0 |")
    lines.append("")
    return "\n".join(lines)


def write_text(target: Path, text: str) -> Path:
    """原子写入；目标目录不存在时自动创建。"""
    target.mkdir(parents=True, exist_ok=True)
    p = target / DOC_NAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)
    return p


def write(root: Path, ctx: dict | None = None,
          conn: sqlite3.Connection | None = None) -> Path:
    """能力包入口：从 SQLite 实时渲染并写主目录里的那一份文档。"""
    db = Path(root) / "data" / "bots" / BOT_ID / "emotion_ledger.db"
    return write_text(target_dir(root, ctx), render(db, conn))
