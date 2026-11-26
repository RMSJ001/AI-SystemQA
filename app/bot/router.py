"""Chat Bot · 路由：一条消息该不该回、用哪套 Soul / User / Rule。

旧平台把「监听名单 + 人格映射 + 群聊概率」写死在 `config.py` 的 `LISTEN_LIST` 与几个
全局开关里；本模块把它换成「机器人列表 + 用户列表 + 群消息列表」三张表：

    机器人列表   微信昵称 -> bot_id / app / 默认 Soul / 默认 User
    用户列表     (bot_id, 昵称)   -> Soul / User / Rule
    群消息列表   (bot_id, 群名称) -> Soul / User / Rule + 回复策略

取值优先级（三层，自上而下覆盖）：

    行级绑定（本机器人专属行 > 全局通用行） > 机器人默认 Soul/User > 未指定

判定规则（对齐旧平台）：
    私聊 —— 登记即「随时可回」，具体回不回按机器人列表的 dm_reply_probability 掷点
            （100 = 全应答、0 = 只留档；未登记同样按该概率处理，不再一律忽略）。
    群聊 —— accept_all / 被@ / 命中 Rule 触发词 → 基本触发；命中触发词且开启
            `rule_ignore_probability` 则必定回复，否则按 `reply_probability` 掷点。

一批消息（7 秒静默窗口合并后）的判定口径：门禁**逐条**判（任一条命中即算通过），
概率**整批只掷一次**——否则一批 5 条会把实际回复率放大 5 倍。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

from app.bot.fixed_reply import match_fixed_reply, parse_fixed_replies
from app.bot.group_profiles import GroupProfiles, GroupProfileError
from app.bot.group_reply import decide_reply, parse_rule_triggers
from app.bot.robot_profiles import RobotProfileError, RobotProfiles
from app.bot.user_profiles import (UserProfileError, UserProfiles,
                                   normalize_rule_refs)
from app.core.logging import logger
from app.memory.entity_docs import EntityDocs, get_entity_docs


@dataclass
class Route:
    """一条消息的最终路由结果。"""
    chat_type: str                 # "private" | "group"
    name: str                      # 昵称 / 群名称
    robot_id: str = ""
    robot_name: str = ""
    soul: str = ""
    user: str = ""
    rule: str = ""                 # 兼容镜像：多篇回复规则里的第一篇
    rules: list[str] = field(default_factory=list)   # 多选真源：全部回复规则
    rule_trigger: str = ""         # 兼容镜像：多篇触发规则里的第一篇
    rule_triggers: list[str] = field(default_factory=list)  # 多选真源：全部触发规则
    source: str = "未登记"          # 专属 / 全局通用 / 机器人默认 / 未登记
    dm_probability: int = 100      # 私聊回复概率（机器人列表 dm_reply_probability）
    row: dict | None = None
    note: str = ""
    origins: dict = field(default_factory=dict)   # 每个字段的来源，便于页面对账

    def as_dict(self) -> dict:
        return {
            "chat_type": self.chat_type, "name": self.name,
            "robot_id": self.robot_id, "robot_name": self.robot_name,
            "soul": self.soul, "user": self.user, "rule": self.rule,
            "rules": list(self.rules), "rule_trigger": self.rule_trigger,
            "rule_triggers": list(self.rule_triggers),
            "source": self.source,
            "dm_reply_probability": self.dm_probability,
            "note": self.note, "origins": dict(self.origins),
        }


class _GateOnlyRng:
    """逐条判定「门禁」时用的随机源：randint 恒返回上界。

    `decide_reply` 把门禁和概率揉在一条链里，逐条调用会掷 N 次骰子
    （几条消息就放大成几倍回复率）。用这个假随机源先把门禁结果拿出来，
    真正的概率在 `Router.decide` 里按**整批一次**掷。
    """

    @staticmethod
    def randint(a, b):  # noqa: ARG004
        return b


class Router:
    def __init__(self, users=None, groups=None, robots=None, docs=None):
        self.users = users or UserProfiles()
        self.groups = groups or GroupProfiles()
        self.robots = robots or RobotProfiles()
        self._docs = docs

    @property
    def docs(self) -> EntityDocs:
        if self._docs is None:
            self._docs = get_entity_docs()
        return self._docs

    # ---------- 机器人 ----------
    def robot(self, name: str) -> dict | None:
        """按微信昵称精确匹配机器人列表；匹配不上返回 None（调用方应拒绝启动）。"""
        n = str(name or "").strip()
        if not n:
            return None
        try:
            return next((r for r in self.robots.list() if r["name"] == n), None)
        except RobotProfileError as e:
            logger.warning(f"读取机器人列表失败：{e}")
            return None

    # ---------- 监听名单 ----------
    def listen_list(self, robot_id: str) -> list:
        """该机器人需要注册监听的全部会话（用户昵称 + 群名称）。

        只取「本机器人专属行」与「全局通用行」；别的机器人的专属行不能串进来，
        否则两个微信号会互相抢会话、每条消息各回一遍。
        """
        rid = str(robot_id or "")
        out: list = []
        for kind, table, label in (("private", self.users, "nickname"),
                                   ("group", self.groups, "group_name")):
            try:
                rows = table.list()
            except (UserProfileError, GroupProfileError) as e:
                logger.warning(f"读取{label}失败：{e}")
                continue
            for r in rows:
                owner = str(r.get("robot") or "")
                if owner and owner != rid:
                    continue
                name = str(r.get(label) or "").strip()
                if name:
                    out.append({"name": name, "chat_type": kind,
                                "scope": "专属" if owner else "全局通用"})
        return out

    # ---------- 会话类型兜底 ----------
    def is_group(self, name: str) -> bool:
        """群消息列表里登记过这个名称 → 当作群聊（适配器没上报类型时的兜底）。"""
        n = str(name or "").strip()
        if not n:
            return False
        try:
            return any(str(r.get("group_name") or "").strip() == n
                       for r in self.groups.list())
        except GroupProfileError as e:
            logger.warning(f"读取群消息列表失败（类型兜底）：{e}")
            return False

    # ---------- 单条消息路由 ----------
    def resolve(self, robot_id: str, name: str, chat_type: str = "private") -> Route:
        n = str(name or "").strip()
        rid = str(robot_id or "")
        route = Route(chat_type=chat_type, name=n, robot_id=rid)

        # 机器人默认（作为兜底层）
        try:
            rb = next((r for r in self.robots.list() if r["id"] == rid), None)
        except RobotProfileError:
            rb = None
        if rb:
            route.robot_name = rb["name"]
            route.soul = rb.get("soul") or ""
            route.user = rb.get("user") or ""
            route.dm_probability = int(rb.get("dm_reply_probability", 100))
            if route.soul:
                route.origins["soul"] = "机器人默认"

        table = self.groups if chat_type == "group" else self.users
        try:
            row = table.resolve(n, robot=rid)
        except (UserProfileError, GroupProfileError) as e:
            logger.warning(f"读取路由表失败（{n}）：{e}")
            row = None

        if row:
            route.row = row
            owner = str(row.get("robot") or "")
            route.source = "专属" if owner else "全局通用"
            for f in ("soul", "user"):
                v = str(row.get(f) or "")
                if v:
                    setattr(route, f, v)
                    route.origins[f] = route.source
            # 多选 Rule：真源是 rules 列表；假表 / 旧数据可能只有 rule 字符串。
            # rule 字段始终保留第一篇字符串，让旧调用方与既有断言不受影响。
            rules = (normalize_rule_refs(row.get("rules"))
                     if row.get("rules") is not None else [])
            if not rules and row.get("rule"):
                rules = normalize_rule_refs(row.get("rule"))
            if rules:
                route.rules = rules
                route.rule = rules[0]
                route.origins["rule"] = route.source
            route.note = str(row.get("note") or "")
            triggers = (normalize_rule_refs(row.get("rule_triggers"))
                        if row.get("rule_triggers") is not None else [])
            if not triggers and row.get("rule_trigger"):
                triggers = normalize_rule_refs(row.get("rule_trigger"))
            if triggers:
                route.rule_triggers = triggers
                route.rule_trigger = triggers[0]
            if chat_type == "group":
                route.origins["policy"] = route.source
        elif route.soul:
            route.source = "机器人默认"
        else:
            route.source = "未登记"
        return route

    # ---------- 固定回复 ----------
    def fixed_rules(self, route: Route) -> list[dict]:
        """读该会话绑定的**所有** Rule 的 `## 固定回复` 段，按选择顺序合并。

        单独暴露是为了「一批消息只读一次文档」：`decide` 逐条比 N 条就要读 N 次
        vault（每次都是一次 MCP 调用），没必要。多篇时先出现的规则优先命中。
        """
        names = normalize_rule_refs(route.rules) or normalize_rule_refs(route.rule)
        if not names:
            return []
        out: list[dict] = []
        for name in names:
            try:
                doc = self.docs.get("rule", name)
            except Exception as e:  # noqa: BLE001 - 设定缺失不能阻断回复
                logger.warning(f"读取 Rule 文档失败（{name}）：{e}")
                continue
            if doc:
                out.extend(parse_fixed_replies(doc.get("body") or ""))
        return out

    def fixed_reply(self, route: Route, content: str, *, rules=None) -> str | None:
        """命中 Rule 文档 `## 固定回复` 段则返回固定回复正文，未命中返回 None。

        只读该会话绑定的 Rule（route.rule），不参与群聊概率判定：
        命中即必回，见 app/bot/fixed_reply.py 的说明。
        """
        rs = self.fixed_rules(route) if rules is None else rules
        return match_fixed_reply(rs, content)

    def fixed_reply_batch(self, route: Route, contents, *, rules=None,
                          fallback: str = "") -> tuple[str, str]:
        """逐条全等匹配，返回 (回复正文, 命中的那条原文)；未命中返回 ("", "")。

        合并成一批后不能只比整块文本：群聊的 content 是「张三：1\\n李四：xxx」，
        整块比较永远不会等于规则里写的 `1`。所以先逐条比，再用整块兜底
        （兼容把整段对话写成一个触发词的历史规则）。
        """
        rs = self.fixed_rules(route) if rules is None else rules
        if not rs:
            return "", ""
        for c in contents or []:
            r = match_fixed_reply(rs, c)
            if r:
                return r, str(c)
        if fallback:
            r = match_fixed_reply(rs, fallback)
            if r:
                return r, fallback
        return "", ""

    # ---------- 群聊是否回复 ----------
    def decide(self, route: Route, content: str, *, rng=None, parts=None) -> dict:
        """私聊按机器人概率掷点；群聊走「门禁（逐条）→ 概率（整批一次）」判定链。

        `parts` 是一批消息的逐条原文（适配器 v1.1+ 上报）。传了它以后：
          - 被 @、触发词匹配逐条判断，任一条命中就算门禁通过
            （否则「张三：@机器人」被拼成整块后仍能命中，但「张三：1」这类
            单条触发词会被前缀破坏，命中率无谓下降）；
          - 回复概率仍然**整批只掷一次**，不是每条一次，
            否则一批 5 条的实际回复率会被放大 5 倍。
        """
        if route.chat_type != "group":
            prob = int(route.dm_probability)
            roll = (rng or random).randint(1, 100)
            ok = bool(roll <= prob)
            return {
                "reply": ok,
                "reason": (f"私聊（{route.source}）· 回复概率 {prob}%"
                           f"（掷出 {roll}）→ {'回复' if ok else '忽略'}"),
                "chat_type": "private",
                "route_source": route.source,
                "reply_probability": prob,
                "roll": roll,
            }

        row = dict(route.row) if route.row is not None else {
            "group_name": route.name, **GroupProfiles.defaults()}

        # 触发规则可多选：合并所有文档的 keywords（去重、保持顺序）。
        # 日志里显示全部文档名，而不是只显示 rule_trigger 这个兼容镜像。
        trigger_names = (normalize_rule_refs(route.rule_triggers)
                         or normalize_rule_refs(route.rule_trigger))
        if trigger_names:
            row["rule_trigger"] = "、".join(trigger_names)

        keywords: list[str] = []
        doc_found = None
        for name in trigger_names:
            try:
                doc = self.docs.get("rule", name)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"读取触发 Rule 失败（{name}）：{e}")
                doc = None
            if doc:
                doc_found = True
                for k in parse_rule_triggers(doc):
                    if k not in keywords:
                        keywords.append(k)
            elif doc_found is None:
                doc_found = False

        contents = [str(p).strip() for p in (parts or []) if str(p or "").strip()]
        if not contents:
            contents = [str(content or "")]

        gate, last = None, None
        for c in contents:
            d = decide_reply(row, c, robot_name=route.robot_name,
                             rule_keywords=keywords, rule_doc_found=doc_found,
                             rng=_GateOnlyRng())
            last = d
            if not d.get("basic_trigger_met"):
                continue
            if d.get("bypass_probability"):
                gate = d            # 命中触发词且开启「忽略概率」→ 必定回复
                break
            if gate is None:
                gate = d

        if gate is not None and not gate.get("bypass_probability"):
            prob = int(gate.get("reply_probability", 100))
            roll = (rng or random).randint(1, 100)
            ok = roll <= prob
            gate = dict(gate)
            gate.update(reply=ok, roll=roll, reason=(
                f"通过回复概率（本批 {len(contents)} 条，统一掷点一次）："
                f"掷出 {roll} ≤ {prob}% → 回复" if ok else
                f"未通过回复概率（本批 {len(contents)} 条，统一掷点一次）："
                f"掷出 {roll} > {prob}% → 忽略"))
        if gate is None:
            gate = last or {"reply": False, "reason": "未满足基本触发条件，忽略"}

        d = dict(gate)
        d["chat_type"] = "group"
        d["route_source"] = route.source
        d["batched"] = len(contents)
        return d
