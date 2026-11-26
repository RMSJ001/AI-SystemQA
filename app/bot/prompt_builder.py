"""Chat Bot · Prompt 组装：把 Soul / User / Rule / 核心记忆 拼成一条 system。

旧平台（127.0.0.1:5000）只有一个 `prompts/<角色>.md`，人设、规则、few-shot 全塞一个文件，
也没有 User 与 Rule 的概念。本模块把三层设定拆开注入，并显式声明优先级：

    Soul（性格语气） → User（机器人习惯） → 核心记忆 top-k → Rule（硬约束）

顺序之外还要一条**元指令**：Rule 与前文冲突时一律以 Rule 为准。否则模型会按
「距离最近的指令优先」自己发挥，Soul 写得越强势，Rule 越容易被压掉。

Rule 文档一篇两用（见 entity_docs）：`## 触发词` 是网关元数据、`## 回复规则` 才是
进 prompt 的正文。这里只取正文段，避免触发词列表污染模型。
"""
from __future__ import annotations

import re

from app.core.logging import logger
from app.bot.user_profiles import normalize_rule_refs

# Rule 文档里「进 prompt 的正文」段名；命中则只取该段，避免触发词等元数据混入
RULE_BODY_HEADING = "回复规则"

# 旧平台 `_NO_REPEAT_RULE` 的精简版：只保留最有效的两条，避免 prompt 过长
BASE_OUTPUT_RULES = (
    "## 输出要求\n"
    "- 像真人聊天一样回复，不要复述对方的话，不要重复上一轮已经说过的内容。\n"
    "- 不要输出括号里的动作、心理或旁白描述，直接说话。"
)

PRIORITY_RULE = (
    "## 优先级（必须遵守）\n"
    "以上内容按「人格 Soul → 习惯 User → 长期记忆 → 回复规则 Rule」的顺序提供。\n"
    "若回复规则与前面的人格、习惯、记忆发生冲突，**一律以回复规则为准**；"
    "回复规则里的禁止项、字数限制与格式要求是最高优先级。\n"
    "长期记忆只作为背景事实参考，不要直接照搬原文，也不要主动提「记忆」这个词。"
)


def extract_section(body: str, heading: str = RULE_BODY_HEADING,
                    fallback_full: bool = True) -> str:
    """取正文里 `## <heading>` 之后的内容。

    支持 `## 回复规则` / `# 回复规则` / `### 回复规则`，到下一个同级或更高级标题为止。
    fallback_full=True（默认）在没有该段时返回全文——Rule 正文靠这个兜底，
    兼容只写一段话的历史文档；解析 `## 固定回复` 时必须传 False，
    否则普通规则会被误当成固定回复。
    """
    text = (body or "").strip()
    if not text:
        return ""
    pattern = re.compile(
        rf"^[ \t]*#{{1,6}}[ \t]*{re.escape(heading)}[ \t]*$", re.MULTILINE)
    m = pattern.search(text)
    if not m:
        return text if fallback_full else ""
    level = len(m.group(0).strip().split(" ")[0])
    rest = text[m.end():]
    stop = re.compile(rf"^[ \t]*#{{1,{level}}}[ \t]+\S", re.MULTILINE)
    nxt = stop.search(rest)
    return (rest[:nxt.start()] if nxt else rest).strip()


def _clean_body(body: str) -> str:
    """去掉正文开头的重复标题行与多余空行。"""
    t = (body or "").strip()
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t


class PromptBuilder:
    """把设定与记忆拼成 system 消息。

    docs 可注入（测试用假实现），默认走全局 EntityDocs。
    """

    def __init__(self, docs=None):
        self._docs = docs

    @property
    def docs(self):
        if self._docs is None:
            from app.memory.entity_docs import get_entity_docs
            self._docs = get_entity_docs()
        return self._docs

    # ---------- 读设定 ----------
    def _body(self, kind: str, name: str) -> str:
        n = (name or "").strip()
        if not n:
            return ""
        try:
            d = self.docs.get(kind, n)
        except Exception as e:  # noqa: BLE001 - 设定缺失不能阻断回复
            logger.warning(f"读取 {kind} 设定失败（{n}）：{e}")
            return ""
        if not d:
            logger.warning(f"{kind} 设定不存在：{n}（已跳过，不影响回复）")
            return ""
        return _clean_body(d.get("body") or "")

    def build_system(self, *, soul: str = "", user: str = "", rule=None,
                     memory_blocks: list | None = None, bot_name: str = "",
                     extra: str = "") -> str:
        """拼一条 system；`rule` 可为单篇文档名或多篇列表 / 逗号串。

        多篇按选择顺序注入，需同时满足；互相冲突时以靠后一篇为准（见标题）。
        memory_blocks 是已格式化的记忆片段（可直接是 str 列表）。
        """
        parts: list[str] = []

        soul_body = self._body("soul", soul)
        if soul_body:
            parts.append(f"# 人格设定（Soul：{soul}）\n{soul_body}")

        user_body = self._body("users", user)
        if user_body:
            parts.append(f"# 行为习惯（User：{user}）\n{user_body}")

        blocks = [b for b in (memory_blocks or []) if str(b).strip()]
        if blocks:
            parts.append("# 长期记忆\n" + "\n\n".join(str(b).strip() for b in blocks))

        # 多选 Rule：每篇单独取 `## 回复规则` 段，按选择顺序拼接。
        # 单篇时保持原来的输出形态不变，避免影响既有 prompt 与回归断言。
        rule_blocks: list[str] = []
        for name in normalize_rule_refs(rule):
            body = extract_section(self._body("rule", name))
            if body:
                rule_blocks.append(f"# 回复规则（Rule：{name}）\n{body}")
        if len(rule_blocks) > 1:
            parts.append("# 回复规则（多篇，需同时满足；冲突时以靠后一篇为准）\n\n"
                         + "\n\n".join(rule_blocks))
        elif rule_blocks:
            parts.append(rule_blocks[0])

        if extra.strip():
            parts.append(extra.strip())

        parts.append(BASE_OUTPUT_RULES)
        if rule_blocks:
            parts.append(PRIORITY_RULE)
        else:
            parts.append(
                "## 优先级（必须遵守）\n"
                "以上内容按「人格设定 → 行为习惯 → 长期记忆」的顺序提供，冲突时以人格设定为准。\n"
                "长期记忆只作为背景事实参考，不要直接照搬原文，也不要主动提「记忆」这个词。")

        head = f"你是「{bot_name}」，正在用即时通讯软件与对方聊天。\n" if bot_name else ""
        return head + "\n\n".join(parts)

    # ---------- 供运行时组装 messages ----------
    def build_messages(self, *, history: list, current: str, memory_messages: list,
                       soul: str = "", user: str = "", rule=None,
                       bot_name: str = "", time_note: str = "") -> list:
        """system（设定 + 记忆）+ 短期历史 + 当前消息（可带时间/群发送者前缀）。"""
        blocks, prefix_system = [], []
        for m in memory_messages or []:
            content = str((m or {}).get("content") or "").strip()
            if not content:
                continue
            if (m or {}).get("role") == "system":
                blocks.append(content)
            else:
                prefix_system.append(m)

        system = self.build_system(soul=soul, user=user, rule=rule,
                                   memory_blocks=blocks, bot_name=bot_name)
        messages = [{"role": "system", "content": system}]
        messages += prefix_system
        messages += list(history or [])
        text = f"[{time_note}] {current}" if time_note else current
        messages.append({"role": "user", "content": text})
        return messages
