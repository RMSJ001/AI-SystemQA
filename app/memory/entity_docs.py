"""Memory System / Chat Bot Rule · 人工设定文档库（真源 = Obsidian vault 的 MD 文件）。

与「核心记忆」的区别：
  - 核心记忆：程序按对话自动生成，一条记忆一篇笔记，文件名是时间戳；
  - Soul / Users / Rule：**人工维护的设定文档**，一篇 MD = 一个条目，
    文件名就是名称，可直接在 Obsidian 里阅读与修改。

目录：
  3B-Memory/Soul/<名称>.md     人格设定
  3B-Memory/Users/<名称>.md    用户画像 / 偏好
  Rule/<名称>.md               回复规则知识库（vault 根级，不在 3B-Memory 下）

frontmatter（单行 flow 风格，规避 Local REST API 插件破坏多行 YAML）：
  {type: soul|user|rule, name: ..., bots: [机器人ID...], description: ...,
   created: ..., updated: ..., tags: [3b-memory, soul|users|rule]}
  bots 为空 / 缺省 = 全局通用（对所有机器人可见）；
  填写后仅这些机器人可用 —— 不同机器人因此可对应不同的 Soul / Users / Rule，
  同时一份设定也能复用给多个机器人，无需复制文件。

Rule 文档额外支持可选字段 `keywords: [触发词...]`（单行 flow）：群消息列表选中这篇
Rule 作为触发条件时，消息正文命中任一触发词才算「命中规则」。也可在正文写
`## 触发词` 段落代替 frontmatter。

所有写操作走 ObsidianMCP.vault_write / vault_delete 的 fail-closed 仓库身份校验。
用户手工在 Obsidian 里添加的自定义 frontmatter 字段在编辑时会被保留。
"""
from __future__ import annotations

import re
from datetime import datetime

import yaml

from app.core.config import get_config
from app.core.logging import logger
from app.memory.obsidian_mcp import ObsidianError, get_mcp


KINDS = {
    "soul": {"dir_key": "soul_dir", "root_attr": "soul_root", "default_dir": "Soul",
             "type": "soul", "tag": "soul", "label": "Soul（人格设定）", "scope": "memory"},
    "users": {"dir_key": "users_dir", "root_attr": "users_root", "default_dir": "Users",
              "type": "user", "tag": "users", "label": "Users（用户设定）", "scope": "memory"},
    # Rule 是 vault 根级目录（WechatBot-KB/Rule/），与 3B-Memory 平级
    "rule": {"dir_key": "rule_dir", "root_attr": "rule_root", "default_dir": "Rule",
             "type": "rule", "tag": "rule", "label": "Rule（回复规则）", "scope": "vault"},
}

_BAD_NAME = re.compile(r"[/\\:*?\"<>|\x00-\x1f]")
_BOT_ID = re.compile(r"^[\w\u4e00-\u9fff.-]{1,40}$")


class EntityDocError(ValueError):
    """文档名 / 参数非法，或目标已存在 / 不存在。"""


def normalize_name(name: str) -> str:
    """规范化文档名（= vault 里的文件名，不含 .md）。允许中文与空格。"""
    s = (name or "").strip()
    if s.lower().endswith(".md"):
        s = s[:-3].strip()
    if not s:
        raise EntityDocError("名称不能为空")
    if len(s) > 80:
        raise EntityDocError("名称不能超过 80 个字符")
    if s.startswith(".") or ".." in s or _BAD_NAME.search(s):
        raise EntityDocError("名称不能包含 / \\ : * ? \" < > | 等路径字符，也不能以 . 开头")
    return s


def normalize_bots(bots) -> list:
    """机器人 ID 列表：支持数组或逗号分隔字符串；去空、去重、保序。"""
    if isinstance(bots, str):
        bots = [x.strip() for x in bots.split(",")]
    if not isinstance(bots, (list, tuple, set)):
        return []
    out = []
    for b in bots:
        b = str(b).strip()
        if not b:
            continue
        if not _BOT_ID.match(b):
            raise EntityDocError(f"机器人 ID 不合法：{b}（只允许中英文、数字、_ - .）")
        if b not in out:
            out.append(b)
    return out


def _safe_bots(bots) -> list:
    """读回历史文档时容错：非法机器人 ID 只做展示，不让整个列表报错。"""
    try:
        return normalize_bots(bots)
    except EntityDocError:
        if isinstance(bots, (list, tuple)):
            return [str(x).strip() for x in bots if str(x).strip()]
        return []


def _flow(meta: dict) -> str:
    return yaml.safe_dump(meta, allow_unicode=True, sort_keys=False,
                          default_flow_style=True).strip()


def _keyword_list(value) -> list[str]:
    """Rule 文档的触发词：支持数组或「中英文逗号 / 空白」分隔的字符串。

    只做切分与限量，不做业务判定；判定逻辑在 app.bot.group_reply。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = [str(x).strip() for x in value]
    else:
        items = re.sub(r"，|\s+", ",", str(value)).split(",")
    out = []
    for k in items:
        k = k.strip()
        if k and len(k) <= 50 and k not in out:
            out.append(k)
        if len(out) >= 30:
            break
    return out


def _split_note(text: str) -> tuple[dict, str]:
    """拆出 frontmatter 字典与正文（正文里的 --- 水平线不会被截断）。"""
    meta, body = {}, text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                loaded = yaml.safe_load(parts[1]) or {}
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError:
                meta = {}
            body = parts[2].strip("\n")
    return meta, body.strip()


class EntityDocs:
    """Soul / Users 两类文档共用同一套 CRUD，仅 kind 不同。"""

    def __init__(self, mcp=None):
        self.mcp = mcp or get_mcp()
        self.last_error = ""       # 最近一次 vault 读取失败原因（供总控台提示，不静默假装为空）

    # ---------- 路径 ----------
    def root(self, kind: str) -> str:
        self._check_kind(kind)
        k = KINDS[kind]
        r = getattr(self.mcp, k["root_attr"], "") or ""
        if r:
            return r
        sub = (get_config().get("obsidian", {}).get(k["dir_key"]) or k["default_dir"]).strip("/")
        if k.get("scope") == "vault":
            return sub                      # vault 根级目录，如 Rule/
        base = str(getattr(self.mcp, "memory_root", "") or "3B-Memory").rstrip("/")
        if base == sub or base.endswith("/" + sub):
            return base
        return f"{base}/{sub}"

    def roots(self) -> dict:
        return {k: self.root(k) for k in KINDS}

    @staticmethod
    def _check_kind(kind: str):
        if kind not in KINDS:
            raise EntityDocError(f"未知文档类型：{kind}（可选 soul / users / rule）")

    def _path(self, kind: str, name: str) -> str:
        return f"{self.root(kind)}/{normalize_name(name)}.md"

    def _names(self, kind: str) -> list:
        """列出该目录下所有 .md 文档名（不读正文）。"""
        self._check_kind(kind)
        try:
            r = self.mcp.vault_list(self.root(kind))
            self.last_error = ""
        except ObsidianError as e:
            self.last_error = str(e)
            logger.warning(f"列出 {kind} 文档失败: {e}")
            return []
        files = r.get("files", []) if isinstance(r, dict) else []
        out = []
        for f in files:
            s = str(f)
            if s.endswith("/"):          # 子目录，不是文档
                continue
            fn = s.split("/")[-1]
            if fn.endswith(".md") and not fn.startswith("_"):
                out.append(fn[:-3])
        return sorted(set(out))

    def names(self, kind: str) -> list:
        """只列文档名（不读正文），供用户列表的三个下拉候选使用。"""
        self._check_kind(kind)
        return self._names(kind)

    # ---------- 读 ----------
    def get(self, kind: str, name: str) -> dict | None:
        """读一篇文档全文（含 frontmatter 与正文），不存在返回 None。

        读路径不套用写入侧的严格命名校验：允许展示用户在 Obsidian 里
        手工创建的、名字不完全符合控制台规则的历史 MD 文件。
        """
        clean = str(name or "").strip()
        if clean.lower().endswith(".md"):
            clean = clean[:-3].strip()
        if not clean or "/" in clean or "\\" in clean:
            return None
        path = f"{self.root(kind)}/{clean}.md"
        try:
            raw = self.mcp.vault_read(path, as_text=False)
        except ObsidianError:
            return None
        if isinstance(raw, dict):
            text = raw.get("content") or ""
            meta = raw.get("frontmatter") or {}
        else:
            text = raw if isinstance(raw, str) else ""
            meta = {}
        if not text and not meta:
            return None
        parsed_meta, body = _split_note(text)
        meta = meta if isinstance(meta, dict) and meta else parsed_meta
        return {
            "kind": kind,
            "name": clean,
            "path": path,
            "meta": dict(meta),
            "body": body,
            "description": str(meta.get("description") or ""),
            "bots": _safe_bots(meta.get("bots") or []),
            "created": str(meta.get("created") or ""),
            "updated": str(meta.get("updated") or ""),
            # Rule 触发词：群消息列表把它当作「什么时候回复」的条件
            "keywords": _keyword_list(meta.get("keywords")),
        }

    def list(self, kind: str, bot: str = "") -> list:
        """列出文档摘要。

        bot 为空       -> 全部
        bot = global   -> 只看全局通用（bots 为空）
        bot = <机器人ID> -> 该机器人实际可见的文档（绑定它的 + 全局通用）
        """
        out = []
        for name in self._names(kind):
            d = self.get(kind, name)
            if not d:
                continue
            bots = d["bots"]
            if bot == "global" and bots:
                continue
            if bot and bot != "global" and bots and bot not in bots:
                continue
            out.append({
                "name": d["name"],
                "path": d["path"],
                "description": d["description"],
                "bots": bots,
                "created": d["created"],
                "updated": d["updated"],
                "global": not bots,
                "size": len(d["body"]),
                "keywords": d["keywords"],
                "preview": d["body"].replace("\n", " ")[:160],
            })
        return out

    def for_bot(self, kind: str, bot: str) -> list:
        """运行时入口：返回某机器人可用的设定文档（正文），供后续注入 prompt。"""
        self._check_kind(kind)
        return [{"name": d["name"], "description": d["description"],
                 "bots": d["bots"], "body": d["body"]}
                for name in self._names(kind)
                for d in [self.get(kind, name)]
                if d and (not d["bots"] or bot in d["bots"])]

    def robots(self) -> list:
        """机器人候选 = settings.yaml 预设 ∪ 所有文档 frontmatter 里出现过的 id（不编造）。"""
        cfg_robots = (get_config().get("bot", {}) or {}).get("robots") or []
        out, seen = [], set()
        for r in cfg_robots:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            rid = str(r["id"])
            if rid in seen:
                continue
            seen.add(rid)
            out.append({"id": rid, "name": str(r.get("name") or rid),
                        "adapter": str(r.get("adapter") or ""), "source": "settings.yaml"})
        used = set()
        for kind in KINDS:
            for d in self.list(kind):
                used.update(d["bots"])
        for rid in sorted(used - seen):
            out.append({"id": rid, "name": rid, "adapter": "", "source": "文档 bots 字段"})
        return out

    # ---------- 写（全部经 MCP 的 fail-closed 身份校验） ----------
    def _compose(self, kind: str, name: str, body: str, description: str,
                 bots: list, meta: dict = None) -> str:
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        m = dict(meta or {})           # 保留用户手工添加的自定义字段
        m.update({
            "type": KINDS[kind]["type"],
            "name": name,
            "bots": bots,
            "description": description,
            "created": m.get("created") or now,
            "updated": now,
            "tags": ["3b-memory", KINDS[kind]["tag"]],
        })
        return f"---\n{_flow(m)}\n---\n\n{(body or '').strip()}\n"

    def create(self, kind: str, name: str, body: str = "", description: str = "",
               bots=None, keywords=None) -> dict:
        name = normalize_name(name)
        bots = normalize_bots(bots or [])
        if name in self._names(kind):
            raise EntityDocError(f"已存在同名文档：{name}.md")
        path = self._path(kind, name)
        meta = {}
        kws = _keyword_list(keywords)
        if kws:
            meta["keywords"] = kws
        self.mcp.vault_write(
            path, self._compose(kind, name, body, description, bots, meta=meta))
        logger.info(f"{KINDS[kind]['label']} 新增文档: {path} (bots={bots})")
        return {"kind": kind, "name": name, "path": path, "bots": bots,
                "keywords": kws}

    def update(self, kind: str, name: str, new_name: str = None, body: str = None,
               description: str = None, bots=None, keywords=None) -> dict:
        """编辑文档；new_name 与当前名不同时执行改名（先写新文件，成功后再删旧文件）。"""
        old = self.get(kind, name)
        if not old:
            raise EntityDocError(f"文档不存在：{name}.md")
        target = normalize_name(new_name) if new_name else old["name"]
        if target != old["name"] and target in self._names(kind):
            raise EntityDocError(f"目标名称已存在：{target}.md")
        new_bots = normalize_bots(bots) if bots is not None else old["bots"]
        new_body = body if body is not None else old["body"]
        new_desc = description if description is not None else old["description"]
        meta = dict(old["meta"])
        kws = _keyword_list(keywords) if keywords is not None else old["keywords"]
        if kws:
            meta["keywords"] = kws
        else:
            meta.pop("keywords", None)
        new_path = self._path(kind, target)
        self.mcp.vault_write(
            new_path,
            self._compose(kind, target, new_body, new_desc, new_bots, meta=meta),
        )
        if target != old["name"]:
            self.mcp.vault_delete(old["path"])
            logger.info(f"{KINDS[kind]['label']} 改名: {old['path']} -> {new_path}")
        return {"kind": kind, "name": target, "path": new_path, "bots": new_bots,
                "keywords": kws, "renamed": target != old["name"]}

    def delete(self, kind: str, name: str) -> dict:
        name = normalize_name(name)
        path = self._path(kind, name)
        if name not in self._names(kind):
            raise EntityDocError(f"文档不存在：{name}.md")
        self.mcp.vault_delete(path)
        logger.info(f"{KINDS[kind]['label']} 删除文档: {path}")
        return {"kind": kind, "name": name, "path": path}


def get_entity_docs() -> EntityDocs:
    """每次按当前 MCP 单例构造（极轻）。配置热更新后无需额外 refresh 同步。"""
    return EntityDocs(get_mcp())
