"""Chat Bot Rule · 路由配置表通用底座 + 用户列表实现。

设计定位
--------
用户列表是一张**路由配置表**：某个用户（昵称）用哪个人格 Soul、哪份机器人习惯 User、
哪份回复规则 Rule，外加一句备注和「所属机器人」。真正的设定内容仍是 Obsidian vault 里的 MD 文档
（Soul / Users / Rule 三个真源目录），这里只存「引用名称」，不复制内容、不编造设定。

因此这份表存在项目本地 `config/chat_users.yaml`：
  - 表格型配置，本地读写最轻，Obsidian 没启动时也能维护；
  - 不污染 settings.yaml 的注释与其它区块；
  - 下拉候选由控制台实时从 vault 的 MD 文件名拉取，仍以 Obsidian 为真源。

`RouteTable` 是通用底座；「群消息列表」`GroupProfiles` 复用同一套 CRUD，
只把名称字段换成「群名称」并扩展回复概率策略字段（见 group_profiles.py）。
写入用临时文件 + replace 原子替换，避免半截文件；并发用线程锁保护。

多选 Rule（v1.3）：`rule` 允许绑定多篇文档，真源字段是 `rules: list[str]`；
为兼容旧调用方，仍同时保留 `rule: str`（第一篇，或空串）。读旧数据时
只有 `rule` 字符串也能自动派生出 `rules`，不会丢绑定。
"""
from __future__ import annotations

import re
import threading
import uuid
from pathlib import Path

import yaml

from app.core.logging import logger

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
_DEFAULT_PATH = _CONFIG_DIR / "chat_users.yaml"
_REF_FIELDS = ("soul", "user", "rule")
_SINGLE_REF_FIELDS = ("soul", "user")     # 仍为单选（字符串）
_BOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_RULE_SPLIT = re.compile(r"[,，;；\r\n]+")
MAX_RULE_REFS = 12
_BAD_REF_CHARS = "/\\:*?\"<>|"
_HEADER = (
    "# Chat Bot Rule · 用户列表\n"
    "# 每行 = 昵称 -> Soul / User / Rule 的绑定；三个引用值是 vault 里的 MD 文件名（不含 .md）。\n"
    "# robot = 所属机器人（机器人列表里的 id，留空 = 全局通用，兼容旧数据）；\n"
    "# 同名昵称可以给不同机器人各配一行，唯一键是 (robot, 昵称)。\n"
    "# Users 目录存的是「机器人习惯」，这里的 user 是面对该会话时的习惯覆盖。\n"
    "# rule 可多选：真源是 rules 列表，rule 保留第一篇作为旧版兼容镜像；\n"
    "# 多篇按选择顺序注入 prompt，需同时满足，冲突时以靠后一篇为准。\n"
    "# 留空表示未指定。Soul/Users/Rule 文档本体仍在 Obsidian vault 中维护。\n"
)


class UserProfileError(ValueError):
    """路由表条目参数非法，或名称重复 / 条目不存在。"""


def normalize_rule_refs(value, *, limit: int = MAX_RULE_REFS) -> list[str]:
    """把「回复规则 Rule 引用」归一化成去重、有序的文档名列表。

    兼容四种输入：None / 旧版单值字符串 / 逗号（中英文）、分号、换行分隔的
    字符串 / list·tuple·set。文档名可带 `.md` 后缀，会自动去掉。
    单值字符串与单元素列表都返回单元素列表，因此旧调用方拿到的语义不变。
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = _RULE_SPLIT.split(value)
    elif isinstance(value, (list, tuple, set)):
        items = []
        for v in value:
            items.extend(_RULE_SPLIT.split(v) if isinstance(v, str) else [str(v)])
    else:
        items = [str(value)]
    out: list[str] = []
    for raw in items:
        n = str(raw or "").strip().removesuffix(".md").strip()
        if not n:
            continue
        if len(n) > 120:
            raise UserProfileError(f"Rule 引用名称不能超过 120 个字符：{n[:30]}…")
        if any(c in n for c in _BAD_REF_CHARS):
            raise UserProfileError(f"Rule 引用名称不能包含路径字符：{n}")
        if n not in out:
            out.append(n)
        if len(out) >= limit:
            break
    return out


class RouteTable:
    """名称字段 + Soul/User/Rule 三个引用 + 备注 的通用 CRUD 底座。

    子类通过类属性改名称字段 / 文件名 / 表头，并可覆盖 `_fill_extra`（读时补默认值、
    做类型归一化）与 `_clean_extra`（写时校验）两个钩子来扩展字段。
    """
    NAME_FIELD = "nickname"
    NAME_LABEL = "昵称"
    TABLE_LABEL = "用户列表"
    TOP_KEY = "users"
    DEFAULT_FILE = "chat_users.yaml"
    HEADER = _HEADER

    def __init__(self, path=None):
        self.path = Path(path) if path else _CONFIG_DIR / self.DEFAULT_FILE
        self._lock = threading.Lock()

    # ---------- 读写 ----------
    def _read(self) -> list:
        if not self.path.is_file():
            return []
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise UserProfileError(f"{self.TABLE_LABEL}配置解析失败：{e}") from e
        if not isinstance(data, dict):
            raise UserProfileError(
                f"{self.TABLE_LABEL}配置格式错误：顶层应为 {self.TOP_KEY} 映射")
        rows = data.get(self.TOP_KEY) or []
        if not isinstance(rows, list):
            raise UserProfileError(
                f"{self.TABLE_LABEL}配置格式错误：{self.TOP_KEY} 应为列表")
        out = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            row = {
                "id": str(r.get("id") or uuid.uuid4().hex[:12]),
                self.NAME_FIELD: str(r.get(self.NAME_FIELD) or "").strip(),
                "robot": str(r.get("robot") or "").strip(),
                **{k: str(r.get(k) or "").strip() for k in _SINGLE_REF_FIELDS},
                "note": str(r.get("note") or "").strip(),
            }
            # Rule 多选：rules 列表是真源；旧文件只有 rule 字符串时自动派生。
            # 两种情况下都把 rule 重写成「第一篇」字符串，供旧调用方 / 测试继续用。
            rules = (normalize_rule_refs(r.get("rules"))
                     if r.get("rules") is not None
                     else normalize_rule_refs(r.get("rule")))
            row["rules"] = rules
            row["rule"] = rules[0] if rules else ""
            self._fill_extra(row, r)
            out.append(row)
        return [r for r in out if r[self.NAME_FIELD]]

    def _write(self, rows: list):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = self.HEADER + yaml.safe_dump(
            {self.TOP_KEY: rows}, allow_unicode=True, sort_keys=False)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.path)   # 原子替换

    # ---------- 子类扩展钩子 ----------
    def _fill_extra(self, row: dict, raw: dict):
        """读 YAML 行时补齐额外字段（默认值 / 类型归一化）。默认无额外字段。"""

    def _clean_extra(self, data: dict, out: dict):
        """写之前校验并补齐额外字段。默认无额外字段。"""

    def _clean(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise UserProfileError("条目数据必须是对象")
        name = str(data.get(self.NAME_FIELD) or "").strip()
        if not name:
            raise UserProfileError(f"{self.NAME_LABEL}不能为空")
        if len(name) > 60:
            raise UserProfileError(f"{self.NAME_LABEL}不能超过 60 个字符")
        out = {self.NAME_FIELD: name}
        robot = str(data.get("robot") or "").strip()
        if robot and not _BOT_ID.match(robot):
            raise UserProfileError("所属机器人必须是机器人列表里的 id（字母、数字、_ - .）")
        out["robot"] = robot
        for k in _SINGLE_REF_FIELDS:
            v = str(data.get(k) or "").strip()
            if len(v) > 120:
                raise UserProfileError(f"{k} 引用名称不能超过 120 个字符")
            out[k] = v
        # Rule 支持多选：优先取 rules（数组 / 逗号串），没有则退回旧版 rule 单值。
        # 保存时两份都写：rules 给新链路，rule 给旧调用方当兼容镜像。
        src = data.get("rules") if data.get("rules") is not None else data.get("rule")
        rules = normalize_rule_refs(src)
        out["rules"] = rules
        out["rule"] = rules[0] if rules else ""
        note = str(data.get("note") or "").strip()
        if len(note) > 500:
            raise UserProfileError("备注不能超过 500 个字符")
        out["note"] = note
        self._clean_extra(data, out)
        return out

    # ---------- CRUD ----------
    def list(self) -> list:
        return self._read()

    def add(self, data: dict) -> dict:
        clean = self._clean(data)
        with self._lock:
            rows = self._read()
            if any(r[self.NAME_FIELD].casefold() == clean[self.NAME_FIELD].casefold()
                   and str(r.get("robot") or "") == clean["robot"] for r in rows):
                raise UserProfileError(
                    f"{self.NAME_LABEL}已存在：{clean[self.NAME_FIELD]}"
                    f"（所属机器人：{clean['robot'] or '全局通用'}）")
            row = {"id": uuid.uuid4().hex[:12], **clean}
            rows.append(row)
            self._write(rows)
        logger.info(f"{self.TABLE_LABEL}新增条目: {row[self.NAME_FIELD]}")
        return row

    def update(self, row_id: str, data: dict) -> dict:
        clean = self._clean(data)
        rid = str(row_id or "").strip()
        if not rid:
            raise UserProfileError("缺少条目 id")
        with self._lock:
            rows = self._read()
            hit = next((r for r in rows if r["id"] == rid), None)
            if not hit:
                raise UserProfileError(f"条目不存在：{rid}")
            if any(r["id"] != rid and
                   r[self.NAME_FIELD].casefold() == clean[self.NAME_FIELD].casefold()
                   and str(r.get("robot") or "") == clean["robot"] for r in rows):
                raise UserProfileError(
                    f"{self.NAME_LABEL}已存在：{clean[self.NAME_FIELD]}"
                    f"（所属机器人：{clean['robot'] or '全局通用'}）")
            hit.update(clean)
            self._write(rows)
            row = dict(hit)
        logger.info(f"{self.TABLE_LABEL}编辑条目: {row[self.NAME_FIELD]}")
        return row

    def delete(self, row_id: str) -> dict:
        rid = str(row_id or "").strip()
        with self._lock:
            rows = self._read()
            left = [r for r in rows if r["id"] != rid]
            if len(left) == len(rows):
                raise UserProfileError(f"条目不存在：{rid}")
            self._write(left)
        logger.info(f"{self.TABLE_LABEL}删除条目: {rid}")
        return {"id": rid}

    # ---------- 运行时入口（供后续把设定注入 ChatEngine） ----------
    def resolve(self, name: str, robot: str = None) -> dict | None:
        """按名称取绑定；robot 指定时「本机器人专属行 > 全局通用行」，留空 = 兼容旧调用。"""
        n = str(name or "").strip()
        rows = self._read()
        if robot is not None:
            rid = str(robot)
            hit = next((r for r in rows
                        if r[self.NAME_FIELD] == n and str(r.get("robot") or "") == rid), None)
            if hit:
                return hit
            return next((r for r in rows
                         if r[self.NAME_FIELD] == n and not str(r.get("robot") or "")), None)
        return next((r for r in rows if r[self.NAME_FIELD] == n), None)


class UserProfiles(RouteTable):
    """Chat Bot Rule › 用户列表（昵称 -> Soul / User / Rule / 备注）。"""
