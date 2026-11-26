"""情绪值账本 · 单机器人能力包（event: bot.replied）。

只服务于所在目录父级指定的机器人 ID：``bots/<bot_id>/emotion_ledger/``。
删除本目录即完全停用，平台核心无需改动任何文件。

边界：只搬运、不判定。
  * 数值由模型按 Rule 2 / Rule 8 / Rule 3 给出，本包不改写、不算分；
  * 累计值由本包用 SQLite 精确累加（不采信模型写的「累计」，避免编数字）；
  * 熔断 / 叫停 / 越界轮次不产生凭证，因此自然不记账；
  * 机器人自己与非真人账号排除；单行「叮」写了昵称就按昵称分账，
    旧句式没写昵称时按发言人推断，无法确认归属时不记账。

产出（2026-11-10 规范化，只留一份）：
  * ``data/bots/<bot_id>/emotion_ledger.db``  真源（SQLite，幂等）
  * ``<主目录>/情绪值账本.md``               唯一文档，只有「## 1. 每人汇总」两列表

主目录由包根 ``view_emotion.path`` 一行指定（默认 WechatBot-KB/Rule），
由 ``ledger_doc.py`` 统一渲染；每笔有效账后实时原子重写。
不再产出每人档案 / ``_情绪值账本.md`` 标记块 / ``野生系统-User.md`` 快照注入；
``野生系统-User.md`` 回归「写 User 习惯」用途，本包不再写它。
触发词刷新（report_refresh.py）只是幂等重写同一份文档。

档位（情绪类型）由 ``tiers.yaml`` 的互斥数值区间定义，只统计 delta>0 的采集凭证；
``Rule/野生系统-Rule.md`` 的 Rule 2.A 是同一份定义的「给模型看」的版本。

vault 写入失败不丢数据：SQLite 先落库，置 vault_dirty，下次事件自动补写。
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

import yaml

try:
    from app.core.logging import logger
except Exception:  # 独立跑诊断脚本时也能用
    import logging
    logger = logging.getLogger("botcap.emotion_ledger")

CAP_DIR = Path(__file__).resolve().parent
BOT_ID = CAP_DIR.parent.name
EVENT = "bot.replied"

# Rule 10 的两种凭证：普通轮存根行、播报轮整条只有一行的「叮」
_STUB_RE = re.compile(
    r"【情绪账】\s*(?P<name>.+?)\s*(?P<sign>[+-])\s*(?P<delta>\d+)"
    r"(?:\s*→\s*累计\s*(?P<total>-?\d+))?")
# 累计允许负数：模型扣减后可能写出负余额，代码不采信该值，但不能因此丢掉整笔凭证。
# 2026-11-11 起 VM 抽奖轮实际写「【情绪账】<昵称> -200负面情绪」：
# 没有「→ 累计 N」、数值后带单位，累计段改为可选；累计仍由 SQLite 精确累加。
# 纯文本抽奖结算（私聊常见，无任何存根行）单独认：
# 只匹配「抽奖扣除/消耗 N 负面情绪值」紧凑句式，不认「抽奖需200 / 余额不足」等说明句。
_LOTTERY_TEXT_RE = re.compile(
    r"(?:本次)?抽奖(?:扣除|消耗)\s*(?P<delta>\d+)\s*(?:点|分)?负面情绪值?")
#
# 单行「叮」兼容两代句式（2026-11-11 起群规则固定为「单行 + 带昵称」）：
#   旧：叮！检测到宿主“囧”发言，负面情绪+65。        → name 为空，按发言人推断
#   新：叮！检测到宿主测试用户“嘿cn”的负面情绪，负面情绪值+112。
# 昵称允许含空格 / emoji，引号允许中英文，昵称与引号之间允许空白；
# 叮行写了昵称就以昵称为准分账，不再靠 quote 猜归属。
_DING_RE = re.compile(
    r"^叮！检测到宿主(?P<name>[^“\"]*?)\s*[“\"](?P<quote>[^”\"]*)[”\"]"
    r"(?:发言|的负面情绪)[，,]\s*负面情绪值?\s*\+\s*(?P<delta>\d+)。\s*$")

_LOCK = threading.Lock()
_REPORT_LOCK = threading.Lock()
_REPORT_CACHE: dict = {}
_LEDGER_CACHE: dict = {}

TIERS_FILE = CAP_DIR / "tiers.yaml"
UNCLASSIFIED = "未分档"
_FALLBACK_TIERS = [
    {"key": "speechless", "label": "轻微无语", "min": 10, "max": 99},
    {"key": "broken", "label": "明显破防", "min": 100, "max": 600},
    {"key": "top", "label": "顶级被噎", "min": 1000, "max": 1888},
]


def _tiers() -> list[dict]:
    """每次读取：改档位配置后无需重启进程；读不到时退回内置默认，不让账本停摆。"""
    try:
        raw = yaml.safe_load(TIERS_FILE.read_text(encoding="utf-8")) or {}
        out = []
        for t in (raw.get("tiers") or []):
            if not isinstance(t, dict):
                continue
            out.append({"key": str(t.get("key") or ""),
                        "label": str(t.get("label") or ""),
                        "min": int(t["min"]), "max": int(t["max"])})
        if not out:
            raise ValueError("tiers 为空")
        return out
    except Exception as e:
        logger.warning(f"情绪账本：档位配置不可用，使用内置默认：{e}")
        return [dict(t) for t in _FALLBACK_TIERS]


def _tier_labels() -> list[str]:
    return [t["label"] for t in _tiers()] + [UNCLASSIFIED]


def _tier_of(delta: int, kind: str, tiers: list[dict] | None = None) -> str:
    """只统计负面情绪采集；抽奖扣减 / 非正数不归入任何档。"""
    if kind == "lottery" or int(delta) <= 0:
        return ""
    for t in (tiers if tiers is not None else _tiers()):
        if t["min"] <= int(delta) <= t["max"]:
            return t["label"]
    return UNCLASSIFIED


def _root() -> Path:
    try:
        from app import paths
        return Path(paths.ROOT)
    except Exception:  # 脱离平台单独跑时按目录结构回推
        return CAP_DIR.parents[2]


def _db_path() -> Path:
    return _root() / "data" / "bots" / BOT_ID / "emotion_ledger.db"


def _vault_root() -> Path | None:
    """取平台已解析好的 vault 路径；只做只读属性访问，不依赖 Obsidian REST 服务。"""
    try:
        from app import paths
        from app.core.config import get_config
        raw = (get_config().get("obsidian") or {}).get("vault_path") or ""
        v = paths.resolve_optional(raw, env="3B_VAULT_PATH")
        p = Path(v) if v else paths.resolve("vault/WechatBot-KB")
    except Exception:
        return None
    if not p.is_dir():
        return None
    # fail-closed：确认是同一个 vault，避免把档案写进错误仓库
    if not ((p / ".obsidian").is_dir()
            or (p / "Rule" / "野生系统-Rule.md").is_file()):
        return None
    return p


def _connect(p: Path) -> sqlite3.Connection:
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS entries (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               event_key TEXT NOT NULL UNIQUE,
               bot_id TEXT NOT NULL,
               user TEXT NOT NULL,
               delta INTEGER NOT NULL,
               total_after INTEGER NOT NULL,
               model_total INTEGER,
               kind TEXT NOT NULL,
               quote TEXT DEFAULT '',
               chat_name TEXT DEFAULT '',
               ts REAL NOT NULL,
               raw TEXT DEFAULT ''
           )"""
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.commit()
    return conn


def _norm(s) -> str:
    return "".join(str(s or "").split()).casefold()


def _non_human(ctx: dict) -> set[str]:
    names = {_norm(ctx.get("bot_name"))}
    try:
        import yaml
        cfg = _root() / "config" / "chat_robots.yaml"
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        for r in (data.get("robots") or []):
            if isinstance(r, dict) and r.get("name"):
                names.add(_norm(r["name"]))
    except Exception:
        pass
    names.discard("")
    return names


def _senders(ctx: dict) -> list[str]:
    out = []
    for s in ctx.get("senders") or []:
        s = str(s or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _legacy_ding_owner(ctx: dict, quote: str,
                       humans: list[str] | None = None) -> str:
    """旧句式（叮行没写昵称）：用消息前缀发言人归属；多人且判不出来不记账。"""
    if humans is None:
        bad = _non_human(ctx)
        humans = [s for s in _senders(ctx) if _norm(s) not in bad]
    if not humans:
        return ""
    if len(humans) == 1:
        return humans[0]
    known = {_norm(h) for h in humans}
    for p in ctx.get("parts") or []:
        if not isinstance(p, dict):
            continue
        s = str(p.get("sender") or "").strip()
        t = str(p.get("text") or "").strip()
        if _norm(s) in known and quote and (quote in t or t in quote):
            return s
    return ""


def _ding_owner(ctx: dict, quote: str, name: str = "") -> str:
    """单行「叮」归属：写了昵称优先按昵称分账；旧句式回退到发言人推断。

    新句式把昵称写进叮行，是比 quote 更可靠的归属凭证：
      * 与 senders 里的规范写法对齐，避免空格 / 繁简 / emoji 拆成两个账户；
      * 多人轮 quote 对不上时不再整轮漏账；
      * 昵称确实不在本轮发言人里时，先走旧推断，仍判不出来才按昵称单独建账。
    """
    bad = _non_human(ctx)
    humans = [s for s in _senders(ctx) if _norm(s) not in bad]
    name = str(name or "").strip()
    if not name:
        return _legacy_ding_owner(ctx, quote, humans)
    if _norm(name) in bad:
        logger.warning(f"情绪账本：叮行昵称是非真人「{name}」，本轮不记账")
        return ""
    for s in humans:
        if _norm(s) == _norm(name):
            return s
    fallback = _legacy_ding_owner(ctx, quote, humans)
    if fallback:
        return fallback
    logger.warning(f"情绪账本：叮行昵称「{name}」不在本轮发言人里，按昵称单独建账")
    return name


def _parse(reply: str, ctx: dict) -> list[dict]:
    """解析凭证；不做任何业务判定，不产生凭证的轮次自然返回空。"""
    text = str(reply or "").strip()
    if not text:
        return []
    bad = _non_human(ctx)
    ding = _DING_RE.match(text)
    if ding:
        quote = str(ding.group("quote") or "")
        who = _ding_owner(ctx, quote, str(ding.group("name") or "").strip())
        if not who:
            logger.warning("情绪账本：播报轮无法确认真人归属，本轮不记账")
            return []
        return [{"user": who, "delta": int(ding.group("delta")), "kind": "ding",
                 "quote": quote, "model_total": None, "raw": text}]

    out = []
    senders_norm = {_norm(s) for s in _senders(ctx)}
    for m in _STUB_RE.finditer(text):
        name = str(m.group("name") or "").strip()
        delta = int(m.group("delta")) * (-1 if m.group("sign") == "-" else 1)
        if not name or _norm(name) in bad:
            logger.warning(f"情绪账本：跳过非真人存根「{name}」")
            continue
        if senders_norm and _norm(name) not in senders_norm:
            logger.warning(f"情绪账本：存根昵称与消息发言人不一致，跳过「{name}」")
            continue
        total = m.group("total")
        out.append({"user": name, "delta": delta,
                    "kind": "lottery" if delta < 0 else "stub",
                    "quote": "", "model_total": int(total) if total else None,
                    "raw": m.group(0)})
    if out:
        return out

    # 没有有效存根时才认纯文本抽奖结算：避免同轮既有存根又扣一次 200。
    lottery = _LOTTERY_TEXT_RE.search(text)
    if (lottery and "【情绪账】" not in text
            and not re.search(r"余额不足|抽奖需|不扣|未扣|无法抽奖|不够", text)):
        who = _legacy_ding_owner(ctx, "")
        if who:
            return [{"user": who, "delta": -int(lottery.group("delta")),
                     "kind": "lottery", "quote": "", "model_total": None,
                     "raw": lottery.group(0)}]
        logger.warning("情绪账本：抽奖扣减无法确认真人归属，本轮不记账")
        return []
    return out


def _record(conn: sqlite3.Connection, ctx: dict, rows: list[dict]) -> int:
    base_key = str(ctx.get("event_key") or "")
    inserted = 0
    for i, row in enumerate(rows):
        key = f"{base_key}#{i}" if base_key else f"{time.time_ns()}#{i}"
        prev = conn.execute(
            "SELECT total_after FROM entries WHERE bot_id=? AND user=? "
            "ORDER BY id DESC LIMIT 1", (BOT_ID, row["user"])).fetchone()
        total = (int(prev[0]) if prev else 0) + int(row["delta"])
        cur = conn.execute(
            "INSERT OR IGNORE INTO entries"
            "(event_key, bot_id, user, delta, total_after, model_total, "
            " kind, quote, chat_name, ts, raw) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (key, BOT_ID, row["user"], int(row["delta"]), total,
             row.get("model_total"), row["kind"], row.get("quote") or "",
             str(ctx.get("chat_name") or ""),
             float(ctx.get("ts") or time.time()), row.get("raw") or ""))
        inserted += max(cur.rowcount, 0)
    conn.commit()
    return inserted


def _all_stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT user, delta, total_after, kind, ts, chat_name, raw "
        "FROM entries WHERE bot_id=? ORDER BY id ASC", (BOT_ID,)).fetchall()
    tiers = _tiers()
    labels = [t["label"] for t in tiers] + [UNCLASSIFIED]
    out: dict = {}
    for r in rows:
        d = out.setdefault(r["user"], {
            "total": 0, "count": 0, "spent": 0, "updated": 0.0,
            "tiers": {lbl: {"count": 0, "sum": 0} for lbl in labels},
            "rows": []})
        d["total"] = int(r["total_after"])
        d["count"] += 1
        if int(r["delta"]) < 0:
            d["spent"] += -int(r["delta"])
        tier = _tier_of(int(r["delta"]), r["kind"], tiers)
        if tier:
            d["tiers"].setdefault(tier, {"count": 0, "sum": 0})
            d["tiers"][tier]["count"] += 1
            d["tiers"][tier]["sum"] += int(r["delta"])
        d["updated"] = float(r["ts"])
        d["rows"].append(r)
    return out


def _ledger_module():
    """按文件路径加载同目录 ledger_doc.py 并缓存（能力包无 __package__）。"""
    mod = _LEDGER_CACHE.get("mod")
    if mod is not None:
        return mod
    with _REPORT_LOCK:
        mod = _LEDGER_CACHE.get("mod")
        if mod is not None:
            return mod
        p = CAP_DIR / "ledger_doc.py"
        if not p.is_file():
            return None
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            f"_botcap_{BOT_ID}_emotion_ledger_doc", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LEDGER_CACHE["mod"] = mod
        return mod


def _sync_vault(conn: sqlite3.Connection, ctx: dict) -> bool:
    """把 SQLite 结果写成唯一一份 情绪值账本.md（主目录见 view_emotion.path）。

    失败返回 False，置 vault_dirty，下一轮事件自动补写；SQLite 真源不受影响。
    """
    try:
        mod = _ledger_module()
        if mod is None:
            logger.warning("情绪账本：ledger_doc.py 缺失，本次只落 SQLite")
            return False
        path = mod.write(_root(), ctx, conn=conn)
        logger.info(f"情绪账本：已更新 {path}")
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"情绪账本：写账本文档失败：{type(e).__name__}: {e}")
        return False


def _report_module():
    """按文件路径加载同目录的 report_refresh.py 并缓存。

    能力包是通用层用 spec_from_file_location 按路径加载的，没有 __package__，
    不能用相对导入；缓存也保证防抖状态（模块内 _LAST_RUN）跨事件保留。
    文件不存在时返回 None —— 老包没带这个模块时账本照常工作。
    """
    mod = _REPORT_CACHE.get("mod")
    if mod is not None:
        return mod
    with _REPORT_LOCK:
        mod = _REPORT_CACHE.get("mod")
        if mod is not None:
            return mod
        p = CAP_DIR / "report_refresh.py"
        if not p.is_file():
            return None
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            f"_botcap_{BOT_ID}_emotion_report", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _REPORT_CACHE["mod"] = mod
        return mod


def _maybe_refresh_report(ctx: dict, entry_recorded: bool) -> None:
    """触发词 / 新账目 → 后台幂等刷新账本文档；异常不影响记账主链路。"""
    try:
        mod = _report_module()
        if mod is not None:
            mod.maybe_refresh(ctx, entry_recorded=entry_recorded)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"情绪值报告：自动刷新未执行：{type(e).__name__}: {e}")


def on_event(ctx: dict) -> None:
    """能力包入口：由通用层的 bot.replied 事件调用（后台线程）。"""
    if str(ctx.get("event") or "") != EVENT:
        return
    if str(ctx.get("bot_id") or "") != BOT_ID:
        return
    entry_recorded = False
    with _LOCK:
        conn = _connect(_db_path())
        try:
            rows = _parse(str(ctx.get("reply") or ""), ctx)
            if rows:
                n = _record(conn, ctx, rows)
                entry_recorded = n > 0
                for r in rows:
                    logger.info(f"情绪账本 {r['user']} {r['delta']:+d} "
                                f"({r['kind']}) · 新增 {n} 笔")
            dirty = conn.execute(
                "SELECT v FROM meta WHERE k='vault_dirty'").fetchone()
            need_sync = bool(rows) or (dirty is not None and str(dirty[0]) == "1")
            if need_sync:
                ok = _sync_vault(conn, ctx)
                conn.execute(
                    "INSERT OR REPLACE INTO meta(k, v) VALUES('vault_dirty', ?)",
                    ("0" if ok else "1",))
                conn.commit()
        finally:
            conn.close()
    # 排在记账 / 写账本文档之后；由 refresh 模块自己起后台线程，不阻塞后续事件。
    _maybe_refresh_report(ctx, entry_recorded)
