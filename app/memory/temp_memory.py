"""Memory System · 临时记忆（对话流水）。

默认落在 Obsidian vault 的 3B-Memory/Temporary memory/ 下，与核心记忆
（Permanent memory/，走 MCP）分目录存放。临时记忆是高频逐行 append 的原料，
因此用本地文件直写 vault 磁盘目录，不走 MCP 握手，避免每轮对话一次 HTTP。

对齐旧平台 Memory_Temp/<用户>_<人格>_log.txt：
  - 每条消息逐行 append（格式 HH:MM:SS | [角色] 内容）
  - 满 30 行触发总结，总结后 truncate() 清空
  - 它是「核心记忆的待压缩原料」，总结后即清空，不参与长期检索

文件名用 URL-safe base64 可逆编码 用户×人格，使 60 秒轮询能反解出
真实 session_id（否则总结会落到另一个目录，导致检索找不到）。
文件用 .md 后缀以便在 Obsidian 中可见；同时兼容旧版 .txt 流水。

按机器人隔离（v0.9）
--------------------
机器人目录是 Temporary memory **下面的一层**，与 Permanent memory 对齐：

    3B-Memory/Temporary memory/<bot_id>/<enc(user)>__<enc(persona)>_log.md

bot=None 时仍是迁移前的 legacy 布局（Temporary memory/<enc>__<enc>_log.md），
旧调用 / 旧测试保持原样；scopes() 会同时扫描两种布局并带出 bot 字段。
"""
from __future__ import annotations

import base64
import re
import time
from pathlib import Path

from app import paths
from app.core.config import get_config

_BOT_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _bot_key(bot) -> str:
    s = str(bot or "").strip()
    if not s:
        return ""
    if not _BOT_SAFE.match(s):
        raise ValueError(
            f"机器人 ID 不适合做目录名：{s!r}（只允许字母、数字、_ - .）")
    return s


def _enc(s: str) -> str:
    return base64.urlsafe_b64encode((s or "").encode("utf-8")).decode("ascii").rstrip("=")


def _dec(s: str) -> str:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return s


class TempMemory:
    def __init__(self, base_dir: str = None):
        cfg = get_config()
        mcfg = cfg.get("memory", {}) or {}
        ocfg = cfg.get("obsidian", {}) or {}
        self.trigger = int(mcfg.get("temp_lines_trigger", 30))
        self.vault_rel = ""
        if base_dir:
            self.dir = paths.resolve(base_dir)
            self.source = "explicit"
        else:
            vp = paths.resolve_optional(ocfg.get("vault_path") or "",
                                        env="3B_VAULT_PATH")
            use_vault = (bool(mcfg.get("temp_in_vault", True)) and bool(vp)
                         and Path(vp).is_dir())
            if use_vault:
                root = (ocfg.get("memory_root") or "3B-Memory").strip("/")
                sub = (ocfg.get("temporary_dir") or "Temporary memory").strip("/")
                self.vault_rel = f"{root}/{sub}"
                self.dir = Path(vp) / root / sub
                self.source = "vault"
            else:
                self.dir = paths.resolve(mcfg.get("temp_dir") or "data/memory_temp",
                                         env="3B_TEMP_DIR")
                self.source = "local-fallback"
        self.dir.mkdir(parents=True, exist_ok=True)

    # ---------- 路径 ----------
    def bot_dir(self, bot: str | None = None) -> Path:
        b = _bot_key(bot)
        return self.dir / b if b else self.dir

    def path(self, user: str, persona: str = "default", *, bot: str | None = None) -> Path:
        return self.bot_dir(bot) / f"{_enc(user)}__{_enc(persona)}_log.md"

    def legacy_path(self, user: str, persona: str = "default",
                    *, bot: str | None = None) -> Path:
        """旧版 .txt 流水（迁移期兼容，读完总结后一并清空）。"""
        return self.bot_dir(bot) / f"{_enc(user)}__{_enc(persona)}_log.txt"

    def bot_dirs(self) -> list:
        """已有临时记忆的机器人目录（排除 legacy 的顶层 .md/.txt 文件）。"""
        return sorted(p.name for p in self.dir.iterdir()
                      if p.is_dir() and not p.name.startswith("_")) if self.dir.is_dir() else []

    def ensure_bot(self, bot: str) -> Path:
        """预建机器人目录（Start Bot 时调用，保证与 Permanent memory 一一对应）。"""
        d = self.bot_dir(bot)
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------- 读写 ----------
    def append(self, user: str, persona: str, role: str, content: str,
               *, bot: str | None = None, tag: str = ""):
        """逐行 append；tag 可选（第 2 阶段全量留档用：[replied]/[ignored]/[self]）。"""
        mark = f"[#{tag}] " if tag else ""
        line = f"{time.strftime('%H:%M:%S')} | [{role}] {mark}{str(content).strip()}"
        p = self.path(user, persona, bot=bot)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        self._trim(p)

    @staticmethod
    def _trim(p: Path, keep: int = 1000):
        """流水上限保护：全是未回复消息时不会触发总结，文件会一直长。

        超过 2000 行就只保留最近 1000 行。丢弃的是最老的噪声，不影响总结质量
        （总结本来也只用最近的一批）。
        """
        try:
            if not p.is_file():
                return
            text = p.read_text(encoding="utf-8")
            lines = text.splitlines()
            if len(lines) <= 2000:
                return
            p.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
        except OSError:
            pass

    def lines(self, user: str, persona: str = "default", *, bot=None) -> list:
        out = []
        for p in (self.legacy_path(user, persona, bot=bot),
                  self.path(user, persona, bot=bot)):
            if p.is_file():
                out += [x.rstrip("\n") for x in p.read_text(encoding="utf-8").splitlines()
                        if x.strip()]
        return out

    def count(self, user: str, persona: str = "default", *, bot=None) -> int:
        return len(self.lines(user, persona, bot=bot))

    # ---------- 全量留档下的总结取样 ----------
    @staticmethod
    def split_tags(lines: list) -> tuple[list, int, int]:
        """把流水拆成（进总结的行, 被忽略条数, 自己发的条数）。

        第 2 阶段改成「全量留档」后，临时记忆里会混进大量没被回复的群消息。
        它们对总结没有信息量，只是背景噪声（还会让 token 白花），
        所以总结只喂 `[#replied]` 与无标签的历史行，ignored 只汇成一行计数。
        """
        kept, ignored, mine = [], 0, 0
        for line in lines or []:
            if "[#ignored]" in line:
                ignored += 1
            elif "[#self]" in line:
                mine += 1
            else:
                kept.append(line)
        return kept, ignored, mine

    def summary_input(self, user: str, persona: str = "default", *, bot=None) -> dict:
        lines = self.lines(user, persona, bot=bot)
        kept, ignored, mine = self.split_tags(lines)
        return {"total": len(lines), "kept": kept, "ignored": ignored,
                "self": mine, "lines": lines}

    def should_summarize(self, user: str, persona: str = "default", *, bot=None) -> bool:
        """按「进总结的行数」判定，避免 ignored 噪声把 LLM 调用次数顶上去。"""
        info = self.summary_input(user, persona, bot=bot)
        return len(info["kept"]) >= self.trigger

    def clear(self, user: str, persona: str = "default", *, bot=None):
        """旧平台 truncate()：总结成功后清空原料（新旧两种后缀都清）。"""
        for p in (self.legacy_path(user, persona, bot=bot),
                  self.path(user, persona, bot=bot)):
            if p.is_file():
                p.write_text("", encoding="utf-8")

    def scopes(self) -> list:
        """列出所有流水，附带可反解的 bot / user / persona，供 60 秒轮询与总控台。

        同时扫描顶层 legacy 文件与 <bot_id>/ 子目录；同名维度的 .md / .txt 合并计行。
        """
        merged: dict[str, dict] = {}
        if not self.dir.is_dir():
            return []
        candidates: list[tuple[str, Path]] = [("", p) for p in self.dir.iterdir() if p.is_file()]
        for d in self.bot_dirs():
            candidates += [(d, p) for p in (self.dir / d).iterdir() if p.is_file()]
        for b, p in sorted(candidates, key=lambda x: (x[0], x[1].name)):
            if p.name.endswith("_log.md"):
                suffix = "_log.md"
            elif p.name.endswith("_log.txt"):
                suffix = "_log.txt"
            else:
                continue
            stem = p.name[:-len(suffix)]
            if "__" not in stem:
                continue
            n = len([x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()])
            key = f"{b}::{stem}"
            if key not in merged:
                u, pe = stem.split("__", 1)
                merged[key] = {"file": p.name, "dir_key": stem,
                               "bot": b, "user": _dec(u), "persona": _dec(pe),
                               "lines": 0}
            elif p.name.endswith("_log.md"):
                merged[key]["file"] = p.name  # 展示名以 .md 为准
            merged[key]["lines"] += n
        return sorted(merged.values(), key=lambda x: (x["bot"], x["dir_key"]))

    def status(self) -> dict:
        scopes = self.scopes()
        return {
            "dir": str(self.dir),
            "vault_rel": self.vault_rel,
            "source": self.source,
            "trigger": self.trigger,
            "files": len(scopes),
            "total_lines": sum(s["lines"] for s in scopes),
            "scopes": scopes,
            "bots": self.bot_dirs(),
        }


temp_memory = None


def get_temp_memory(refresh: bool = False) -> TempMemory:
    global temp_memory
    if temp_memory is None or refresh:
        temp_memory = TempMemory()
    return temp_memory
