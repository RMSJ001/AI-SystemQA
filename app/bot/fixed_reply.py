"""Chat Bot · 固定回复：Rule 里可以写「命中即直返」的确定性规则。

为什么需要它
------------
Rule 正文是**自然语言**，进 system prompt 后由模型自行遵守。像「用户发送1 →
机器人回复2」这种要求，模型通常听话，但它是概率行为：温度、上下文、历史记忆
都可能让它多说一句，甚至改写数字。凡是要求字节级一致（验证码、报价、固定话术、
测试用例）的场景，就不能靠模型。

所以 Rule 文档多支持一段 `## 固定回复`：

    ## 固定回复
    1 => 2
    你好|hi|在吗 => 你好呀，有什么可以帮你？
    - 价格 => 基础版 99 元/月

命中规则：
    1) 触发与回复用 `=>` / `->` / `→` 分隔（取最先出现的那个）；
    2) 一行多个触发词用 `|` 或 `、` 分隔；
    3) 与用户消息做**全等**比较（去首尾空格、压缩连续空白、忽略大小写）；
    4) 命中即直接回复，**不调模型、不检索记忆**，但照常写临时记忆。

优先级：`## 固定回复` > `## 回复规则`（prompt） > Soul / User / 记忆。
命中固定回复时，群聊的回复概率判定会被绕过 —— 否则「明明配了固定回复却不回」
比不回更让人困惑。
"""
from __future__ import annotations

import re

from app.bot.prompt_builder import extract_section

FIXED_HEADING = "固定回复"
# 分隔符按「最长/最明确优先」排列，取所有候选里位置最靠前的那个
_SEPARATORS = ("=>", "->", "→", "＝>", "＝＞", "⇒")
_BULLET = re.compile(r"^[-*+·][ \t]+")
_TRIGGER_SPLIT = re.compile(r"[|｜、]")
_WS = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS.sub(" ", str(text or "")).strip().casefold()


def _split_line(line: str) -> tuple[str, str]:
    """把 `1 => 2` 拆成 ("1", "2")；没有分隔符返回 ("", "")。"""
    best = None
    for sep in _SEPARATORS:
        i = line.find(sep)
        if i > 0 and (best is None or i < best[0]):
            best = (i, sep)
    if best is None:
        return "", ""
    i, sep = best
    return line[:i].strip(), line[i + len(sep):].strip()


def parse_fixed_replies(body: str) -> list[dict]:
    """从 Rule 正文里解析 `## 固定回复` 段，返回 [{triggers:[...], reply:"..."}]。

    没有该段返回空列表（不能兜底取全文，否则会把普通规则误当成固定回复）。
    """
    text = extract_section(body or "", FIXED_HEADING, fallback_full=False)
    rules: list[dict] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        line = _BULLET.sub("", line).strip()
        trigger_part, reply = _split_line(line)
        if not trigger_part or not reply:
            continue
        triggers = [t.strip() for t in _TRIGGER_SPLIT.split(trigger_part) if t.strip()]
        if not triggers:
            continue
        rules.append({"triggers": triggers, "reply": reply})
    return rules


def match_fixed_reply(rules: list[dict], content: str) -> str | None:
    """返回命中的固定回复正文；未命中返回 None。"""
    text = _norm(content)
    if not text:
        return None
    for r in rules or []:
        for t in r.get("triggers") or []:
            if _norm(t) == text:
                return r.get("reply") or None
    return None
