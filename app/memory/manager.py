"""Memory System · 编排层：把旧平台的记忆生命周期接到 Obsidian 唯一真源上。

  对话 -> 临时记忆 append（本地流水，按机器人分目录）
       -> 满 30 行 / 60 秒轮询 / 「/总结」命令 触发 summarize
       -> LLM 总结 + 1~5 打分 -> 核心记忆笔记（vault，按机器人分目录）
       -> truncate 清空临时记忆 -> 50 条淘汰 + MOC 索引
  检索 -> 核心记忆 top-k 注入（唯一改动点，替代旧平台全量注入）

所有 vault 写入走 ObsidianMCP 的 fail-closed 身份校验；连错仓库时
只记录警告、不静默退化到本地 SQLite（避免破坏「唯一真源」语义）。

v0.9：全链路方法新增可选关键字 bot（机器人 ID）。不传 = 迁移前的 legacy 布局，
旧调用 / 旧测试行为不变；传了则读写 3B-Memory/{Permanent,Temporary} memory/<bot_id>/。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from app.core.config import get_config
from app.core.logging import logger
from app.memory.core_memory import bot_key, get_core_memory
from app.memory.obsidian_mcp import ObsidianError, VaultMismatch, get_mcp
from app.memory.summarizer import format_memories_for_prompt, summarize_logs
from app.memory.temp_memory import get_temp_memory


class MemoryManager:
    def __init__(self, core=None, temp=None, mcp=None):
        self.core = core or get_core_memory()
        self.temp = temp or get_temp_memory()
        self.mcp = mcp or get_mcp()
        cfg = get_config().get("memory", {}) or {}
        self.top_k = int(cfg.get("inject_top_k", 5))
        self.poll_sec = int(cfg.get("poll_interval_sec", 60))
        self._task = None
        self._locks: dict[str, asyncio.Lock] = {}

    # ---------- 对话写入 ----------
    def record(self, session_id: str, role: str, content: str, persona: str = "default",
               *, bot=None, tag: str = ""):
        """旧平台 log_user_message_to_memory()：逐行 append 到临时记忆。"""
        self.temp.append(session_id, persona, role, content, bot=bot, tag=tag)

    def _lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    # ---------- 检索（top-k 注入） ----------
    def retrieve(self, session_id: str, query: str, k: int = None,
                 persona: str = "default", *, bot=None) -> list:
        """返回可直接拼进 prompt 的 system 消息列表。"""
        k = k or self.top_k
        try:
            hits = self.core.retrieve(session_id, persona, query, k=k, bot=bot)
        except ObsidianError as e:
            logger.warning(f"核心记忆检索不可用（{e}），本轮对话不注入长期记忆")
            return []
        if not hits:
            return []
        text = format_memories_for_prompt(hits)
        return [{"role": "system", "content": "以下是相关的长期记忆（按相关性检索）：\n\n" + text}]

    # ---------- 总结 ----------
    async def summarize(self, user: str, persona: str = "default",
                        force: bool = False, provider: str = None, *, bot=None) -> dict:
        """总结临时记忆 -> 写入核心记忆 -> 清空流水。force=True 用于 /总结 命令。"""
        b = bot_key(bot)
        key = f"{b}::{user}::{persona}"
        async with self._lock(key):
            info = self.temp.summary_input(user, persona, bot=bot)
            logs = info["kept"]
            if not info["total"]:
                return {"ok": False, "reason": "临时记忆为空，无需总结"}
            if not logs:
                # 全是未回复 / 自己发的消息：没有可总结的内容，清空噪声即可
                self.temp.clear(user, persona, bot=bot)
                return {"ok": False, "reason": (
                    f"只有未回复或自己发送的消息（{info['total']} 行，"
                    f"其中未回复 {info['ignored']} 行），已清空，不生成核心记忆"),
                    "ignored": info["ignored"], "self": info["self"]}
            if not force and not self.temp.should_summarize(user, persona, bot=bot):
                return {"ok": False, "reason": (
                    f"未达触发阈值（{len(logs)}/{self.temp.trigger} 行可总结内容）")}
            if info["ignored"]:
                # 背景一行带过，不把噪声逐条塞给模型
                logs = logs + [f"[背景] 同期另有 {info['ignored']} 条消息未被回复（已省略）"]
            try:
                result = await summarize_logs(user, persona, logs, provider=provider)
                self.core.add(user, persona, result["summary"], result["importance"],
                              source="llm-summary" if result["llm"] else "offline-mock",
                              bot=bot)
                self.temp.clear(user, persona, bot=bot)
                try:
                    if b:
                        self.core.rebuild_index(bot)     # 机器人自己的 MOC
                    self.core.rebuild_index()            # 总索引
                except ObsidianError as e:
                    logger.warning(f"MOC 索引更新失败（不影响核心记忆）: {e}")
                return {"ok": True, "lines": len(logs), "bot": b, **result}
            except VaultMismatch as e:
                logger.error(f"记忆写入被拒绝（仓库身份不符）: {e}")
                return {"ok": False, "reason": str(e), "vault_blocked": True}
            except ObsidianError as e:
                logger.error(f"总结写入 vault 失败: {e}")
                return {"ok": False, "reason": str(e)}
            except Exception as e:  # noqa: BLE001
                logger.error(f"总结流程异常: {type(e).__name__}: {e}")
                return {"ok": False, "reason": f"{type(e).__name__}: {e}"}

    async def on_message(self, session_id: str, role: str, content: str,
                         persona: str = "default", *, bot=None, tag: str = ""):
        """每轮对话后调用：记录流水 + 达到阈值则后台总结（不阻塞回复）。"""
        self.record(session_id, role, content, persona, bot=bot, tag=tag)
        if self.temp.should_summarize(session_id, persona, bot=bot):
            asyncio.create_task(self.summarize(session_id, persona, bot=bot))

    # ---------- 60 秒定时轮询（旧平台 memory_manager） ----------
    async def _poll_loop(self):
        while True:
            await asyncio.sleep(self.poll_sec)
            for s in self.temp.scopes():
                if s["lines"] < self.temp.trigger:
                    continue
                await self.summarize(s["user"], s["persona"], bot=s.get("bot") or None)

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._poll_loop())
            logger.info(f"记忆定时轮询已启动（每 {self.poll_sec} 秒）")

    def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()

    # ---------- 机器人记忆目录 ----------
    def robots(self) -> list:
        """已有记忆的机器人（核心记忆 ∪ 临时记忆目录的并集）。"""
        try:
            cores = set(self.core.list_bots())
        except Exception:  # noqa: BLE001 - Obsidian 离线时仍返回本地流水目录
            cores = set()
        return sorted(cores | set(self.temp.bot_dirs()))

    def ensure_bot(self, bot: str, name: str = "", app: str = "") -> dict:
        """Start Bot 时给机器人建好两套目录 + 身份卡（幂等）。"""
        b = bot_key(bot)
        if not b:
            raise ValueError("ensure_bot 需要机器人 ID")
        identity = self.core.ensure_bot(b, name, app)
        temp_dir = self.temp.ensure_bot(b)
        return {"bot": b, "identity": identity["path"],
                "permanent": self.core.root(b), "temporary": str(temp_dir)}

    # ---------- 状态（总控台用） ----------
    def status(self, bot=None) -> dict:
        cfg = get_config().get("memory", {}) or {}
        try:
            identity = self.mcp.verify_vault()   # 含真实握手 + 仓库身份校验
            core_ok = bool(identity.get("ok"))
            core_count = self.core.count(bot=bot) if core_ok else 0
        except Exception as e:  # noqa: BLE001 - Obsidian 未启动时状态页仍应可用
            core_count, core_ok = 0, False
            logger.warning(f"核心记忆统计失败: {type(e).__name__}: {e}")
        return {
            "source": cfg.get("long_term_source", "obsidian"),
            "bot": bot_key(bot),
            "core_count": core_count,
            "core_reachable": core_ok,
            "core_max": int(cfg.get("core_max", 50)),
            "inject_top_k": self.top_k,
            "temp": self.temp.status(),
            "robots": self.robots(),
            "paths": {
                "soul": getattr(self.mcp, "soul_root", "") or f"{getattr(self.mcp, 'memory_root', '3B-Memory')}/Soul",
                "users": getattr(self.mcp, "users_root", "") or f"{getattr(self.mcp, 'memory_root', '3B-Memory')}/Users",
                "rule": getattr(self.mcp, "rule_root", "") or "Rule",
                "permanent": self.core.root(bot),
                "temporary": str(self.temp.bot_dir(bot)),
                "temporary_vault_rel": self.temp.vault_rel,
                "temporary_source": self.temp.source,
            },
            "rules": {
                "temp_lines_trigger": self.temp.trigger,
                "poll_interval_sec": self.poll_sec,
                "eviction": f"{cfg.get('importance_weight', 0.6)}×重要度 − {cfg.get('age_weight', 0.4)}×小时数",
                "injection": "top-k 相关性检索（旧平台为全量注入）",
                "per_robot_memory": bool(cfg.get("per_robot_memory", True)),
            },
        }

    def entities(self) -> dict:
        """Soul / Users 框架页：聚合真实的用户与人格维度（不编造数据）。

        Soul  = 人格维度（persona，旧平台 prompts/<人格>.md）
        Users = 用户维度（user，旧平台按 <用户>_<人格> 分目录）
        数据源只来自 Permanent memory 笔记的 frontmatter + Temporary memory 流水。
        """
        error = ""
        try:
            notes = self.core.all_notes()
        except Exception as e:  # noqa: BLE001
            notes, error = [], f"{type(e).__name__}: {e}"
        temp_scopes = self.temp.scopes()

        def blank(name):
            return {"name": name, "core": 0, "temp_lines": 0, "peers": set(),
                    "bots": set(), "last": ""}

        users: dict[str, dict] = {}
        souls: dict[str, dict] = {}
        for n in notes:
            u = str(n.get("user") or "（未标注）")
            p = str(n.get("persona") or "default")
            created = str(n.get("created") or "")
            b = str(n.get("bot") or "（legacy）")
            ud = users.setdefault(u, blank(u))
            ud["core"] += 1
            ud["peers"].add(p)
            ud["bots"].add(b)
            if created > ud["last"]:
                ud["last"] = created
            sd = souls.setdefault(p, blank(p))
            sd["core"] += 1
            sd["peers"].add(u)
            sd["bots"].add(b)
            if created > sd["last"]:
                sd["last"] = created
        for s in temp_scopes:
            u, p = str(s.get("user") or "（未标注）"), str(s.get("persona") or "default")
            b = str(s.get("bot") or "（legacy）")
            ud = users.setdefault(u, blank(u))
            ud["temp_lines"] += int(s.get("lines") or 0)
            ud["peers"].add(p)
            ud["bots"].add(b)
            sd = souls.setdefault(p, blank(p))
            sd["temp_lines"] += int(s.get("lines") or 0)
            sd["peers"].add(u)
            sd["bots"].add(b)

        def finish(d):
            out = []
            for k in sorted(d):
                v = dict(d[k])
                v["peers"] = sorted(v["peers"])
                v["bots"] = sorted(v["bots"])
                out.append(v)
            return out

        return {
            "users": finish(users),
            "souls": finish(souls),
            "core_notes": len(notes),
            "temp_scopes": len(temp_scopes),
            "bots": self.robots(),
            "paths": {
                "permanent": self.core.root(),
                "temporary_vault_rel": self.temp.vault_rel or str(self.temp.dir),
            },
            "error": error,
        }

    # ---------- 旧平台数据一次性迁移 ----------
    def migrate_old_platform(self, root: str, *, bot=None) -> dict:
        """把旧平台 CoreMemory/*.json 的核心记忆导入 vault（唯一真源）。

        旧平台文件名格式 {用户}_{人格}_core_memory.json，人格名取自 prompts/*.md。
        用「以 _<人格名> 结尾」来精确切分，避免 rsplit 把 test_1to2 错拆成 1to2。
        bot 指定时写入该机器人的 Permanent memory/<bot_id>/ 目录。
        """
        from datetime import datetime

        p = Path(root)
        out = {"imported": 0, "skipped": 0, "files": [], "errors": [], "bot": bot_key(bot)}
        core_dir = p / "CoreMemory"
        if not core_dir.is_dir():
            out["errors"].append(f"未找到 {core_dir}")
            return out
        # 收集旧平台人格名（来自 prompts/*.md），按长度倒序优先匹配更长的名字
        personas = []
        prompts_dir = p / "prompts"
        if prompts_dir.is_dir():
            personas = sorted((x.stem for x in prompts_dir.glob("*.md")),
                              key=len, reverse=True)
        for f in sorted(core_dir.glob("*_core_memory.json")):
            stem = f.name.replace("_core_memory.json", "")
            user, persona = stem, "default"
            for name in personas:
                suffix = "_" + name
                if stem.endswith(suffix) and len(stem) > len(suffix):
                    user, persona = stem[:-len(suffix)], name
                    break
            else:
                parts = stem.rsplit("_", 1)
                if len(parts) == 2:
                    user, persona = parts
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else (data.get("memories") or data.get("items") or [])
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    summary = str(it.get("summary") or "").strip()
                    if not summary:
                        out["skipped"] += 1
                        continue
                    imp = int(it.get("importance") or 3)
                    created = None
                    ts = str(it.get("timestamp") or "")
                    for fmt in ("%Y-%m-%d %A %H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
                        try:
                            created = datetime.strptime(ts, fmt)
                            break
                        except ValueError:
                            continue
                    self.core.add(user, persona, summary, imp,
                                  source="migration-5000", created=created, bot=bot)
                    out["imported"] += 1
                out["files"].append(f.name)
            except Exception as e:  # noqa: BLE001
                out["errors"].append(f"{f.name}: {type(e).__name__}: {e}")
        try:
            self.core.rebuild_index(bot)
            if bot_key(bot):
                self.core.rebuild_index()
        except ObsidianError as e:
            out["errors"].append(f"MOC: {e}")
        return out


manager = None


def get_manager(refresh: bool = False) -> MemoryManager:
    global manager
    if manager is None or refresh:
        if manager:
            manager.stop()
        get_mcp(refresh=refresh)
        get_core_memory(refresh=refresh)
        get_temp_memory(refresh=refresh)
        manager = MemoryManager()
    return manager
