"""Chat Bot Rule · 机器人列表（机器人身份登记表）。

设计定位
--------
一行 = 一个机器人实例：
  - name「机器人名字」：填它在应用程序里显示的昵称（例如微信昵称），
    群消息里被 @ 时用它匹配，和用户列表里的「昵称」（人类用户）不是一回事；
  - app「应用程序」：机器人跑在哪个消息平台上，当前只做微信（wechat），
    白名单 APPS 以后加一项即可扩展，前端下拉由接口下发，不写死；
  - soul：该机器人默认采用的人格设定，值是 vault 里 3B-Memory/Soul/ 的 MD 文档名；
  - user：该机器人的**默认习惯**（行为约定），值是 3B-Memory/Users/ 的 MD 文档名。
    注意 Users 目录存的不是「对端用户画像」，而是机器人自己的习惯；用户列表 / 群消息列表
    里同名的 `user` 字段是「面对这个会话时的习惯覆盖」，优先级高于这里。
  - dm_reply_probability：**私聊回复概率**（0-100，默认 100）。
    私聊没有「触发词」这种网关，登记了就是「随时可回」，所以用概率控制打扰程度：
    100 = 全应答（收到就回），50 = 看心情，0 = 只留档不回。
    群聊概率在群消息列表里按群单独配，两者互不影响。

和另外两张表的关系：
  - 用户列表 / 群消息列表 = 「谁」用哪套设定（按昵称 / 群名称路由）；
  - 机器人列表 = 「哪个机器人实例」跑在哪个应用、用哪个 Soul；
  - 设定内容仍以 Obsidian vault 的 MD 为真源，这里只存引用名称，不复制正文。

因此与用户列表一致，存在项目本地 `config/chat_robots.yaml`：表格型路由配置，
Obsidian 没启动时也能维护；下拉候选仍由控制台实时从 vault 拉取。
写入用临时文件 + replace 原子替换，并发用线程锁保护。
"""
from __future__ import annotations

import threading
import uuid
from pathlib import Path

import yaml

from app.bot.group_reply import (GroupReplyError, default_settings,
                                 parse_probability)
from app.core.logging import logger

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
_DEFAULT_PATH = _CONFIG_DIR / "chat_robots.yaml"

# 目前只做微信；以后接入其它消息平台只需在这里加一项，前端下拉自动出现。
APPS = {"wechat": "微信"}
DEFAULT_APP = "wechat"

_HEADER = (
    "# Chat Bot Rule · 机器人列表\n"
    "# 每行 = 一个机器人实例：name 是它在应用程序里的昵称（如微信昵称），\n"
    "# app 是消息平台（当前只有 wechat），soul 是 3B-Memory/Soul/ 的 MD 文档名，\n"
    "# user 是该机器人的默认习惯（3B-Memory/Users/ 的 MD 文档名，不是对端用户画像）。\n"
    "# dm_reply_probability = 私聊回复概率 0-100（默认 100 = 全应答）；\n"
    "#   挡位建议 0 / 10 / 30 / 50 / 70 / 100，群聊概率在群消息列表里按群单独配。\n"
    "# 只存引用名称；Soul / Users 文档本体仍在 Obsidian vault 中维护。\n"
)

DEFAULT_DM_REPLY_PROBABILITY = default_settings()["reply_probability"]   # 100


class RobotProfileError(ValueError):
    """机器人条目参数非法，或名称重复 / 条目不存在。"""


class RobotProfiles:
    """机器人列表 CRUD（机器人名字 -> 应用程序 / Soul）。"""

    NAME_FIELD = "name"
    NAME_LABEL = "机器人名字"
    TOP_KEY = "robots"

    def __init__(self, path=None):
        self.path = Path(path) if path else _DEFAULT_PATH
        self._lock = threading.Lock()

    # ---------- 读写 ----------
    def _read(self) -> list:
        if not self.path.is_file():
            return []
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise RobotProfileError(f"机器人列表配置解析失败：{e}") from e
        if not isinstance(data, dict):
            raise RobotProfileError("机器人列表配置格式错误：顶层应为 robots 映射")
        rows = data.get(self.TOP_KEY) or []
        if not isinstance(rows, list):
            raise RobotProfileError("机器人列表配置格式错误：robots 应为列表")
        out = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            out.append({
                "id": str(r.get("id") or uuid.uuid4().hex[:12]),
                "name": str(r.get("name") or "").strip(),
                "app": str(r.get("app") or DEFAULT_APP).strip(),
                "soul": str(r.get("soul") or "").strip(),
                "user": str(r.get("user") or "").strip(),
                "dm_reply_probability": parse_probability(
                    r.get("dm_reply_probability")),
            })
        return [r for r in out if r["name"]]

    def _write(self, rows: list):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = _HEADER + yaml.safe_dump(
            {self.TOP_KEY: rows}, allow_unicode=True, sort_keys=False)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.path)   # 原子替换

    # ---------- 校验 ----------
    def _clean(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise RobotProfileError("条目数据必须是对象")
        name = str(data.get("name") or "").strip()
        if not name:
            raise RobotProfileError(f"{self.NAME_LABEL}不能为空")
        if len(name) > 60:
            raise RobotProfileError(f"{self.NAME_LABEL}不能超过 60 个字符")
        app = str(data.get("app") or DEFAULT_APP).strip()
        if app not in APPS:
            raise RobotProfileError(
                f"不支持的应用程序：{app}（当前可选：{'、'.join(APPS.values())}）")
        soul = str(data.get("soul") or "").strip()
        if len(soul) > 120:
            raise RobotProfileError("Soul 引用名称不能超过 120 个字符")
        user = str(data.get("user") or "").strip()
        if len(user) > 120:
            raise RobotProfileError("默认习惯引用名称不能超过 120 个字符")
        try:
            dm_prob = parse_probability(data.get("dm_reply_probability"),
                                        strict=True)
        except GroupReplyError as e:
            raise RobotProfileError(f"私聊回复概率：{e}") from e
        return {"name": name, "app": app, "soul": soul, "user": user,
                "dm_reply_probability": dm_prob}

    # ---------- CRUD ----------
    def list(self) -> list:
        return self._read()

    def add(self, data: dict) -> dict:
        clean = self._clean(data)
        with self._lock:
            rows = self._read()
            if any(r["name"].casefold() == clean["name"].casefold() for r in rows):
                raise RobotProfileError(f"{self.NAME_LABEL}已存在：{clean['name']}")
            row = {"id": uuid.uuid4().hex[:12], **clean}
            rows.append(row)
            self._write(rows)
        logger.info(f"机器人列表新增条目: {row['name']} ({row['app']})")
        return row

    def update(self, row_id: str, data: dict) -> dict:
        clean = self._clean(data)
        rid = str(row_id or "").strip()
        if not rid:
            raise RobotProfileError("缺少条目 id")
        with self._lock:
            rows = self._read()
            hit = next((r for r in rows if r["id"] == rid), None)
            if not hit:
                raise RobotProfileError(f"条目不存在：{rid}")
            if any(r["id"] != rid and r["name"].casefold() == clean["name"].casefold()
                   for r in rows):
                raise RobotProfileError(f"{self.NAME_LABEL}已存在：{clean['name']}")
            hit.update(clean)
            self._write(rows)
            row = dict(hit)
        logger.info(f"机器人列表编辑条目: {row['name']} ({row['app']})")
        return row

    def delete(self, row_id: str) -> dict:
        rid = str(row_id or "").strip()
        with self._lock:
            rows = self._read()
            left = [r for r in rows if r["id"] != rid]
            if len(left) == len(rows):
                raise RobotProfileError(f"条目不存在：{rid}")
            self._write(left)
        logger.info(f"机器人列表删除条目: {rid}")
        return {"id": rid}

    # ---------- 供前端 / 运行时使用 ----------
    @staticmethod
    def apps() -> list:
        """应用程序下拉候选：[{id, name}]，前端不写死。"""
        return [{"id": k, "name": v} for k, v in APPS.items()]

    @staticmethod
    def defaults() -> dict:
        return {"app": DEFAULT_APP, "soul": "", "user": "",
                "dm_reply_probability": DEFAULT_DM_REPLY_PROBABILITY}

    def resolve(self, name: str) -> dict | None:
        """按机器人名字（微信昵称）取该实例配置；未登记返回 None。"""
        n = str(name or "").strip()
        return next((r for r in self._read() if r["name"] == n), None)

    def by_id(self, bot_id: str) -> dict | None:
        """按稳定 id 取机器人（改名不影响引用，运行时用它做记忆目录名）。"""
        rid = str(bot_id or "").strip()
        return next((r for r in self._read() if r["id"] == rid), None)

    def as_robot_options(self) -> list:
        """转成 EntityDocs.robots() 同款结构，供 Soul/Users/Rule 的机器人筛选下拉。"""
        return [{"id": r["id"], "name": r["name"], "adapter": r["app"],
                 "soul": r["soul"], "user": r["user"],
                 "dm_reply_probability": r["dm_reply_probability"],
                 "source": "机器人列表"} for r in self._read()]
