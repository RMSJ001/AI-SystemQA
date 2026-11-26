"""Memory System · 核心记忆（唯一真源 = Obsidian vault）。

映射旧平台：
  CoreMemory/<用户>_<人格>_core_memory.json
    ->  3B-Memory/Permanent memory/<bot_id>/<slug>/<ts>-i<重要度>-<id>.md
  {timestamp, summary, importance}          ->  frontmatter + 正文
  load_core_memory_from_json                ->  list()   (vault_list + vault_read)
  add_memory_to_json                        ->  add()    (vault_write)
  cleanup_json_memories                     ->  evict()  (search 排序 + vault_delete)

保留旧平台逻辑：50 条上限；淘汰评分 = 0.6×重要度 − 0.4×存在小时数。
唯一改动点：注入 prompt 由「全量拼接」改为 top-k 相关性检索。
文件名用稳定 ASCII，中文放 frontmatter，避免 Obsidian 文件名敏感问题。

按机器人隔离（v0.9）
--------------------
用户要求：机器人目录是 Permanent memory / Temporary memory **下面的一层**，
不是把机器人提到 3B-Memory 下与两个记忆目录平级。因此：

    3B-Memory/Permanent memory/<bot_id>/<slug(user)>__<slug(persona)>/*.md
    3B-Memory/Permanent memory/<bot_id>/_robot.md      # 记机器人名字/应用，便于辨认
    3B-Memory/Permanent memory/<bot_id>/_index.md      # 该机器人自己的 MOC
    3B-Memory/Permanent memory/_index.md                # 总索引（汇总所有机器人）

<bot_id> 用机器人列表里稳定的 ASCII id（微信改名不丢数据），中文昵称写在 _robot.md。
bot=None 时走迁移前的 legacy 布局（Permanent memory/<slug>__<slug>/），
所有旧调用 / 旧测试保持原样；读时「新路径优先、legacy 兜底」双查，写只写新路径。
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime

import yaml

from app.core.config import get_config
from app.core.logging import logger
from app.memory.obsidian_mcp import ObsidianError, get_mcp

NOTE_RE = re.compile(r"^(\d{8})-(\d{6})-i(\d)-([a-f0-9]{6})\.md$")
BOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def bot_key(bot) -> str:
    """把机器人 ID 规范成安全的目录名；空值 = legacy 布局。

    机器人列表里的 id 是 uuid hex（或用户自定义的简单 ASCII），直接用。
    中文昵称不做目录名（编码坑），由 _robot.md 记录。
    """
    s = str(bot or "").strip()
    if not s:
        return ""
    if not BOT_RE.match(s):
        raise ValueError(
            f"机器人 ID 不适合做目录名：{s!r}（只允许字母、数字、_ - .，且不能以符号开头）")
    return s


def slug(s: str) -> str:
    """把 用户/人格 转成稳定 ASCII 目录名（中文进 frontmatter，不进文件名）。"""
    s = (s or "").strip() or "_"
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_")[:24]
    h = hashlib.md5(s.encode("utf-8")).hexdigest()[:6]
    return f"{ascii_part}_{h}" if ascii_part else f"u_{h}"


_HASH_SUFFIX_RE = re.compile(r"_[0-9a-f]{6}$")


def _strip_hash(name: str) -> str:
    """去掉 slug 追加的 6 位十六进制哈希，还原成可比较的目录主名。"""
    return _HASH_SUFFIX_RE.sub("", name or "")


def _name_variants(s: str) -> set:
    """一个 用户/人格 在历史目录名里可能出现的所有写法。"""
    raw = (s or "").strip() or "_"
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_")[:24]
    out = {raw, slug(raw)}
    if ascii_part:
        out.add(ascii_part)
    return out


def _matches(name: str, variants: set) -> bool:
    """目录名是否对应用户/人格。

    同时比较原名和「去掉哈希后缀」的名字：用户 ID 本身可能就以 6 位十六进制结尾
    （例如 3B_2012f5），只做去哈希会误判，所以两种写法都接受。
    """
    return name in variants or _strip_hash(name) in variants


def _frontmatter(meta: dict) -> str:
    """单行 flow 风格 YAML。

    Local REST API 插件会把块序列的 `tags:\\n- x` 换行破坏成 `/n- x`，
    导致 frontmatter 解析失败。flow 风格（{k: v, tags: [a, b]}）实测无此问题，
    且 Obsidian 仍能正常识别为 frontmatter。
    """
    return yaml.safe_dump(meta, allow_unicode=True, sort_keys=False,
                          default_flow_style=True).strip()


def _parse_note(text: str) -> dict:
    """解析笔记：frontmatter 字典 + 正文。"""
    meta, body = {}, text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                meta = yaml.safe_load(parts[1]) or {}
            except yaml.YAMLError:
                meta = {}
            body = parts[2].strip()
    return {"meta": meta, "body": body}


class CoreMemory:
    def __init__(self, mcp=None):
        self.mcp = mcp or get_mcp()
        cfg = get_config().get("memory", {}) or {}
        self.max_items = int(cfg.get("core_max", 50))
        self.w_importance = float(cfg.get("importance_weight", 0.6))
        self.w_age = float(cfg.get("age_weight", 0.4))
        self._cache: dict[str, tuple[float, list]] = {}

    # ---------- 路径 ----------
    def _base_root(self) -> str:
        """两个记忆目录不变的顶层：3B-Memory/Permanent memory。"""
        perm = getattr(self.mcp, "permanent_root", "") or ""
        if perm:
            return perm
        cfg = get_config().get("obsidian", {}) or {}
        sub = (cfg.get("permanent_dir") or "Permanent memory").strip("/")
        base = str(getattr(self.mcp, "memory_root", "") or "3B-Memory").rstrip("/")
        # 兼容把 root() 结果回填给 mcp.memory_root 的假实现，避免重复拼接
        if base == sub or base.endswith("/" + sub):
            return base
        return f"{base}/{sub}"

    def root(self, bot: str | None = None) -> str:
        """核心记忆根；带 bot 时下钻一层机器人目录，不带 bot = legacy 布局。"""
        base = self._base_root()
        b = bot_key(bot)
        return f"{base}/{b}" if b else base

    def folder(self, user: str, persona: str, *, bot: str | None = None) -> str:
        return f"{self.root(bot)}/{slug(user)}__{slug(persona)}"

    def _folders(self, user: str, persona: str, bot: str | None = None) -> list:
        """读路径：新路径优先，历史命名兜底（迁移期不丢已有记忆）。写只写第一个。

        `slug()` 会给目录名追加 6 位哈希后缀，而早期迁移下来的目录名是
        `<用户原文>__<人格原文>`（无哈希）。这里额外扫描同名会话目录，
        按「剥掉哈希后是否等于用户/人格的任一写法」匹配，避免老笔记读不到。
        """
        main = self.folder(user, persona, bot=bot)
        out = [main]
        roots = [self.root(bot)]
        if bot_key(bot):
            roots.append(self.root())      # 迁移前的 legacy 根（机器人层之前）
        uvar, pvar = _name_variants(user), _name_variants(persona)
        for r in roots:
            for d in self._dirs_in(r):
                if "__" not in d:
                    continue
                left, _, right = d.partition("__")
                if _matches(left, uvar) and _matches(right, pvar):
                    p = f"{r}/{d}"
                    if p not in out:
                        out.append(p)
        return out

    def index_path(self, bot: str | None = None) -> str:
        return f"{self.root(bot)}/_index.md"

    def robot_path(self, bot: str) -> str:
        return f"{self.root(bot)}/_robot.md"

    # ---------- 读 ----------
    def _files_in(self, folder: str) -> list:
        try:
            r = self.mcp.vault_list(folder)
        except ObsidianError:
            return []
        files = r.get("files", []) if isinstance(r, dict) else []
        return [f.rstrip("/").split("/")[-1] for f in files if f.rstrip("/").endswith(".md")]

    def _list_files(self, user: str, persona: str, *, bot=None) -> list:
        out = []
        for folder in self._folders(user, persona, bot):
            out += [(folder, fn) for fn in self._files_in(folder)]
        return out

    def _dirs_in(self, folder: str) -> list:
        """列出 folder 下的子目录名（不含 .md 文件）。"""
        try:
            r = self.mcp.vault_list(folder)
        except ObsidianError:
            return []
        return [x.rstrip("/") for x in (r.get("files", []) if isinstance(r, dict) else [])
                if x.endswith("/")]

    def list_bots(self) -> list:
        """已有记忆的机器人目录（不含 legacy 的 <user>__<persona> 会话目录）。"""
        return sorted(d for d in self._dirs_in(self.root())
                      if not d.startswith("_") and "__" not in d)

    def list_scopes(self, bot: str | None = None) -> list:
        """列出已有记忆的 用户×人格 维度（目录名一定含 __，与机器人目录天然区分）。"""
        return sorted(d for d in self._dirs_in(self.root(bot))
                      if not d.startswith("_") and "__" in d)

    def _scope_entries(self, bot: str | None = None) -> list:
        """[(索引标题, folder, bot)]；bot 指定时只该机器人，否则汇总 legacy + 所有机器人。"""
        b = bot_key(bot)
        if b:
            return [(f"{b}/{sc}", f"{self.root(b)}/{sc}", b)
                    for sc in self.list_scopes(b)]
        out = [(sc, f"{self.root()}/{sc}", "") for sc in self.list_scopes()]
        for b in self.list_bots():
            for sc in self.list_scopes(b):
                out.append((f"{b}/{sc}", f"{self.root(b)}/{sc}", b))
        return out

    def all_notes(self, bot: str | None = None) -> list:
        """扫描笔记（含 frontmatter），供总控台聚合 / 迁移。"""
        out = []
        if bot_key(bot):
            entries = [(sc, f"{self.root(bot)}/{sc}", bot_key(bot))
                       for sc in self.list_scopes(bot)]
        else:
            entries = self._scope_entries()
        for label, folder, b in entries:
            for fn in self._files_in(folder):
                if not NOTE_RE.match(fn):
                    continue
                item = self._read_one(f"{folder}/{fn}", fn, "", "")
                if item:
                    item["bot"] = b
                    item["scope"] = label
                    out.append(item)
        return out

    def _list_meta(self, user: str, persona: str = "default", *, bot=None) -> list:
        """只靠 vault_list + 文件名解析元数据，不读正文（真实 MCP 下省 50 次请求）。"""
        out = []
        for folder, fn in self._list_files(user, persona, bot=bot):
            m = NOTE_RE.match(fn)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
            except ValueError:
                ts = time.time()
            out.append({
                "path": f"{folder}/{fn}",
                "file": fn,
                "importance": int(m.group(3)),
                "ts": ts,
            })
        return out

    def _read_one(self, path: str, fn: str, user: str, persona: str) -> dict | None:
        m = NOTE_RE.match(fn)
        try:
            raw = self.mcp.vault_read(path, as_text=False)
        except ObsidianError as e:
            logger.warning(f"读取记忆笔记失败 {path}: {e}")
            return None
        # 真实 MCP 返回 {content, frontmatter, ...}；兼容纯文本返回
        if isinstance(raw, dict):
            text = raw.get("content") or ""
            meta = raw.get("frontmatter") or _parse_note(text)["meta"] or {}
        else:
            text = raw if isinstance(raw, str) else ""
            meta = _parse_note(text)["meta"] or {}
        parsed = _parse_note(text)
        meta = meta or parsed["meta"] or {}
        return {
            "path": path, "file": fn,
            "summary": parsed["body"],
            "importance": int(meta.get("importance") or (int(m.group(3)) if m else 3)),
            "created": str(meta.get("created") or ""),
            "user": meta.get("user") or user,
            "persona": meta.get("persona") or persona,
            "source": meta.get("source") or "",
            "ts": _parse_ts(meta.get("created")),
        }

    def list(self, user: str, persona: str = "default", use_cache: bool = True,
             *, bot: str | None = None) -> list:
        """列出该 用户×人格×机器人 的全部核心记忆（含正文）。缓存仅加速，vault 仍是真源。"""
        ck = f"{bot_key(bot)}::{user}::{persona}"
        if use_cache and ck in self._cache and time.time() - self._cache[ck][0] < 30:
            return self._cache[ck][1]
        out = []
        for meta in self._list_meta(user, persona, bot=bot):
            item = self._read_one(meta["path"], meta["file"], user, persona)
            if item:
                out.append(item)
        out.sort(key=lambda x: x["ts"], reverse=True)
        self._cache[ck] = (time.time(), out)
        return out

    def count(self, user: str = None, persona: str = None, *, bot=None) -> int:
        """统计核心记忆条数；不指定维度时统计该机器人（或全部）目录下所有会话。"""
        if user is not None:
            return len(self._list_meta(user, persona or "default", bot=bot))
        total = 0
        for _, folder, _ in self._scope_entries(bot):
            total += sum(1 for f in self._files_in(folder) if NOTE_RE.match(f))
        return total

    # ---------- 写 ----------
    def add(self, user: str, persona: str, summary: str, importance: int = 3,
            source: str = "llm-summary", created: datetime = None,
            *, bot: str | None = None) -> dict:
        """新增一条核心记忆（一次 vault_write = 一篇笔记）。

        created 供迁移旧数据时保留原始时间戳（文件名时间也据此生成，
        保证淘汰评分里的「存在小时数」不失真）。
        """
        importance = max(1, min(5, int(importance)))
        now = created or datetime.now()
        fn = f"{now.strftime('%Y%m%d-%H%M%S')}-i{importance}-{hashlib.md5((summary + str(time.time_ns())).encode()).hexdigest()[:6]}.md"
        path = f"{self.folder(user, persona, bot=bot)}/{fn}"
        meta = {
            "type": "core-memory",
            "user": user,
            "persona": persona,
            "bot": bot_key(bot),
            "created": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "importance": importance,
            "source": source,
            "tags": ["3b-memory", "core"],
        }
        content = f"---\n{_frontmatter(meta)}\n---\n\n{summary.strip()}\n"
        self.mcp.vault_write(path, content)   # 内部会先做仓库身份校验
        self._cache.pop(f"{bot_key(bot)}::{user}::{persona}", None)
        logger.info(f"核心记忆写入 vault: {path} (importance={importance})")
        self.evict(user, persona, bot=bot)
        return {"path": path, "importance": importance, "created": meta["created"],
                "bot": bot_key(bot)}

    def delete(self, path: str):
        self.mcp.vault_delete(path)
        self._cache.clear()

    def evict(self, user: str, persona: str = "default", *, bot=None) -> dict:
        """旧平台逻辑：超过 50 条时按 0.6×重要度 − 0.4×存在小时数 淘汰最低分。

        只依赖文件名里的元数据，不读正文（避免每次写入触发 50 次 vault_read）。
        """
        metas = self._list_meta(user, persona, bot=bot)
        if len(metas) <= self.max_items:
            return {"removed": 0, "total": len(metas)}
        now = time.time()
        for it in metas:
            hours = max(0.0, (now - it["ts"]) / 3600.0)
            it["_score"] = self.w_importance * it["importance"] - self.w_age * hours
        ranked = sorted(metas, key=lambda x: x["_score"], reverse=True)
        keep, drop = ranked[:self.max_items], ranked[self.max_items:]
        for it in drop:
            try:
                self.mcp.vault_delete(it["path"])   # 身份校验已在写入路径保证
            except ObsidianError as e:
                logger.warning(f"淘汰记忆失败 {it['path']}: {e}")
        self._cache.pop(f"{bot_key(bot)}::{user}::{persona}", None)
        logger.info(f"核心记忆淘汰 {len(drop)} 条（保留 {len(keep)}/{self.max_items}）")
        return {"removed": len(drop), "total": len(keep)}

    # ---------- top-k 检索（替代旧平台全量注入） ----------
    def retrieve(self, user: str, persona: str, query: str, k: int = 5,
                 *, bot: str | None = None) -> list:
        """两阶段检索：先用元数据粗排缩小候选，再读少量正文算词面相关性。

        vault 没有向量检索；50 条以内本地排序足够。这样真实 MCP 下每轮对话
        从「读 50 篇笔记」降到「列目录 1 次 + 读 max(2k, 8) 篇」。
        后续可接 embedding 缓存提速，真源始终不变。
        """
        metas = self._list_meta(user, persona, bot=bot)
        if not metas:
            return []
        now = time.time()
        for it in metas:
            hours = max(0.0, (now - it["ts"]) / 3600.0)
            it["_pre"] = self.w_importance * it["importance"] - self.w_age * min(hours, 24)
        metas.sort(key=lambda x: x["_pre"], reverse=True)
        candidates = metas[:max(2 * k, 8)]

        q = _tokens(query)
        items = []
        for m in candidates:
            item = self._read_one(m["path"], m["file"], user, persona)
            if not item:
                continue
            overlap = len(q & _tokens(item["summary"]))
            age_days = max(0.0, (now - item["ts"]) / 86400.0)
            item["_rank"] = overlap * 3.0 + item["importance"] * 0.6 - min(age_days, 30) * 0.05
            items.append(item)
        ranked = sorted(items, key=lambda x: x["_rank"], reverse=True)
        return [x for x in ranked if x["_rank"] > 0][:k] or ranked[:min(k, len(ranked))]

    # ---------- 机器人目录身份卡 ----------
    def ensure_bot(self, bot: str, name: str = "", app: str = "") -> dict:
        """在 Permanent memory/<bot_id>/ 下写 _robot.md，记下中文昵称与应用程序。

        目录名用 ASCII bot_id 保证稳定；这篇笔记只是给人看的身份卡，不是设定真源。
        """
        b = bot_key(bot)
        if not b:
            raise ValueError("ensure_bot 需要机器人 ID")
        path = self.robot_path(b)
        meta = {"type": "robot-identity", "bot": b, "name": name, "app": app,
                "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                "tags": ["3b-memory", "robot"]}
        body = (f"# 机器人 · {name or b}\n\n"
                f"- 目录 ID：`{b}`（机器人列表里的 id，改名不会影响记忆）\n"
                f"- 应用程序：{app or '（未指定）'}\n"
                f"- 昵称：{name or '（未登记）'}\n\n"
                "> 本机器人的核心记忆在本目录下的 `<会话>__<Soul>/` 子目录；\n"
                "> 临时记忆在 `3B-Memory/Temporary memory/<bot_id>/` 下。\n"
                "> 本页由程序维护，仅用于辨认，不是设定真源。\n")
        self.mcp.vault_write(path, f"---\n{_frontmatter(meta)}\n---\n\n{body}\n")
        return {"path": path, "bot": b, "name": name, "app": app}

    # ---------- MOC 索引 ----------
    def rebuild_index(self, bot: str | None = None) -> dict:
        """bot 指定 -> 写该机器人目录下的 _index.md；不指定 -> 写全库总索引。"""
        b = bot_key(bot)
        entries = ([(sc, f"{self.root(bot)}/{sc}") for sc in self.list_scopes(bot)]
                   if b else [(label, folder) for label, folder, _ in self._scope_entries()])
        title = f"3B AI · 核心记忆索引（机器人 {b}）" if b else "3B AI · 核心记忆索引"
        lines = [
            "---",
            _frontmatter({"type": "memory-index", "bot": b,
                          "tags": ["3b-memory", "moc"],
                          "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}),
            "---",
            "",
            f"# {title}",
            "",
            "> 本页由程序自动生成。每条记忆是独立笔记；此处仅作导航，不是真源。",
            "> 每个机器人拥有 `Permanent memory/<bot_id>/` 与 `Temporary memory/<bot_id>/`。",
            "",
        ]
        total = 0
        for label, folder in entries:
            lines += [f"## {label}", ""]
            files = sorted([f for f in self._files_in(folder) if NOTE_RE.match(f)], reverse=True)
            for f in files:
                m = NOTE_RE.match(f)
                imp = int(m.group(3)) if m else 0
                lines.append(f"- [[{f[:-3]}]] · 重要度 {imp}")
                total += 1
            if not files:
                lines.append("- （空）")
            lines.append("")
        lines += ["---", f"共 {total} 条核心记忆 · 真源为各笔记的 frontmatter + 正文。", ""]
        path = self.index_path(bot)
        self.mcp.vault_write(path, "\n".join(lines))
        return {"scopes": len(entries), "notes": total, "path": path, "bot": b}


def _tokens(s: str) -> set:
    """中文按 2-gram、英文按单词切分，用于轻量词面相关性。"""
    s = (s or "").lower()
    words = set(re.findall(r"[a-z0-9]+", s))
    han = re.findall(r"[\u4e00-\u9fff]+", s)
    for seg in han:
        if len(seg) == 1:
            words.add(seg)
        for i in range(len(seg) - 1):
            words.add(seg[i:i + 2])
    return words


def _parse_ts(created) -> float:
    if isinstance(created, datetime):
        return created.timestamp()
    try:
        return datetime.strptime(str(created)[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
    except (ValueError, TypeError):
        return time.time()


core_memory = None


def get_core_memory(refresh: bool = False) -> CoreMemory:
    global core_memory
    if core_memory is None or refresh:
        core_memory = CoreMemory(get_mcp(refresh=refresh))
    return core_memory
