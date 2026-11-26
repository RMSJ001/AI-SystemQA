"""Chat Bot Rule · 群消息列表（群名称 -> Soul / User / Rule / 备注 + 群聊回复策略）。

复用 `RouteTable` 的整套 CRUD（原子写、名称唯一、按 id 定位、改名不丢绑定），
只是把「昵称」换成「群名称」，并额外携带照搬自 127.0.0.1:5000 的群聊回复策略字段：

    reply_probability           群聊回复概率 0-100（默认 100）
    rule_ignore_probability     命中 Rule 规则时忽略回复概率（默认开，命中即必定回复）
    accept_all                  接收所有群聊消息（默认关）
    at_reply                    被 @ 时回复（默认关）
    rule_reply                  Rule 规则触发回复（默认开）
    rule_trigger                触发用的 Rule 文档名（Rule/ 目录下的 MD，默认空 = 不启用）

`rule_trigger` 决定「什么时候回复」：触发词来自该 Rule 文档的 frontmatter
`keywords` 或正文 `## 触发词` 段，由 `group_reply.parse_rule_triggers()` 解析；
基本绑定里的 `rule` 决定「回复时按什么规则说话」，两者可以选同一篇，也可以不同，
**不是重复字段**（前者是门禁，后者进模型 prompt）。

`rule` 与 `rule_trigger` 都支持多选（见 user_profiles.normalize_rule_refs）：
真源分别是 `rules` / `rule_triggers` 列表，单数 `rule` / `rule_trigger` 字符串
保留第一篇作兼容镜像（旧调用方、日志、试算展示仍可用）。多篇回复规则按选择顺序
同时注入 prompt；多篇触发规则的 keywords 合并成一个词表，任一命中即开门。

绑定表存 `config/chat_groups.yaml`；Soul / User / Rule 三个下拉候选仍来自 Obsidian vault，
真源不变。判定逻辑在 `app/bot/group_reply.py`。

兼容：读到 v0.8 之前的旧字段（keyword_ignore_probability / keyword_reply / keywords）
时仍能加载，旧的手填关键词列表会被丢弃（改由 Rule 文档提供）。
"""
from __future__ import annotations

from app.bot.group_reply import (GroupReplyError, as_bool, default_settings,
                                 parse_probability)
from app.bot.user_profiles import (RouteTable, UserProfileError,
                                   normalize_rule_refs)

_HEADER = (
    "# Chat Bot Rule · 群消息列表\n"
    "# 每行 = 群名称 -> Soul / User / Rule 的绑定 + 备注 + 群聊回复策略。\n"
    "# 三个引用值是 vault 里的 MD 文件名（不含 .md）；留空表示未指定。\n"
    "# rule 可多选（rules 列表为真源，rule 保留第一篇兼容旧版）。\n"
    "# rule_trigger 也可多选（rule_triggers 列表为真源）；多篇触发词合并后任一命中即开门。\n"
    "# robot = 所属机器人（机器人列表里的 id，留空 = 全局通用）；同一群可给不同机器人各配一行。\n"
    "# rule_trigger = 触发用的 Rule 文档名，触发词来自该文档的 keywords / ## 触发词 段。\n"
    "# reply_probability 0-100，照搬 127.0.0.1:5000 的判定链，详见 group_reply.py。\n"
)

# 控制台 / 测试统一捕获这一个错误类型（与用户列表保持一致）
GroupProfileError = UserProfileError


class GroupProfiles(RouteTable):
    """群消息列表：群名称维度的路由配置 + 按群回复概率策略。"""
    NAME_FIELD = "group_name"
    NAME_LABEL = "群名称"
    TABLE_LABEL = "群消息列表"
    TOP_KEY = "groups"
    DEFAULT_FILE = "chat_groups.yaml"
    HEADER = _HEADER

    @staticmethod
    def defaults() -> dict:
        """新增弹窗 / 试算用的默认值（不含名称字段）。"""
        return default_settings()

    # ---------- 额外字段：读时归一化 ----------
    def _fill_extra(self, row: dict, raw: dict):
        s = default_settings()
        row["reply_probability"] = parse_probability(raw.get("reply_probability"))
        row["rule_ignore_probability"] = as_bool(
            raw.get("rule_ignore_probability",
                    raw.get("keyword_ignore_probability", s["rule_ignore_probability"])),
            s["rule_ignore_probability"])
        row["accept_all"] = as_bool(raw.get("accept_all"), s["accept_all"])
        row["at_reply"] = as_bool(raw.get("at_reply"), s["at_reply"])
        row["rule_reply"] = as_bool(
            raw.get("rule_reply", raw.get("keyword_reply", s["rule_reply"])),
            s["rule_reply"])
        triggers = (normalize_rule_refs(raw.get("rule_triggers"))
                    if raw.get("rule_triggers") is not None
                    else normalize_rule_refs(raw.get("rule_trigger")))
        row["rule_triggers"] = triggers
        row["rule_trigger"] = triggers[0] if triggers else ""

    # ---------- 额外字段：写时校验 ----------
    def _clean_extra(self, data: dict, out: dict):
        try:
            out["reply_probability"] = parse_probability(
                data.get("reply_probability"), strict=True)
        except GroupReplyError as e:
            raise GroupProfileError(str(e)) from e
        out["rule_ignore_probability"] = as_bool(
            data.get("rule_ignore_probability",
                     data.get("keyword_ignore_probability", True)), True)
        out["accept_all"] = as_bool(data.get("accept_all"), False)
        out["at_reply"] = as_bool(data.get("at_reply"), False)
        out["rule_reply"] = as_bool(
            data.get("rule_reply", data.get("keyword_reply", True)), True)
        trig_src = (data.get("rule_triggers")
                    if data.get("rule_triggers") is not None
                    else data.get("rule_trigger"))
        try:
            triggers = normalize_rule_refs(trig_src)
        except UserProfileError as e:
            raise GroupProfileError(f"触发规则：{e}") from e
        for t in triggers:
            if len(t) > 80:
                raise GroupProfileError("触发规则文档名不能超过 80 个字符")
        out["rule_triggers"] = triggers
        out["rule_trigger"] = triggers[0] if triggers else ""
