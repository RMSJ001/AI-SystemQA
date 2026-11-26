"""群聊回复概率 · 照搬 `127.0.0.1:5000` 旧平台的实现逻辑（触发条件改由 Rule 规则提供）。

旧平台 `wechatbot-new-offline` 的 `bot.py`（约 1685~1755 行）判定链：

  1. 先判断是不是群聊（本模块由调用方保证：只对群消息调用）。
  2. **基本触发条件** `basic_trigger_met` =
       `ACCEPT_ALL_GROUP_CHAT_MESSAGES`（接收所有群消息）
       OR `at_triggered`（被 @；@ 检测**始终生效**，命中即 100% 回复，不受 accept_all 影响）
       OR `rule_triggered`（命中该群绑定的 Rule 规则里的触发词）。
  3. 满足基本条件后才谈概率：
       - `rule_triggered and 命中规则时忽略概率` → **必定回复**（跳过概率）；
       - 否则 `random.randint(1, 100) <= GROUP_CHAT_RESPONSE_PROBABILITY` → 回复，否则忽略。
  4. 概率 0 = 总不回复，100 = 总是回复（旧平台默认 100）。
  5. 回复时去掉 `@名字` 前缀，再交给后续处理。

与旧平台唯一的结构差异：旧平台的触发词是配置里手填的全局 `GROUP_KEYWORD_LIST`，
这里改成 **群条目里选一篇 `Rule/` 下的 MD 文档**，触发词来自该文档：

    - frontmatter `keywords: [你好, 报价]`（或 `triggers` / `trigger_keywords`）优先；
    - 其次读正文里 `## 触发词` / `## Trigger` 段落；
    - 都没有 → 触发词为空，这条规则不触发（fail-closed，不会误回复）。

其余判定语义保持不变。移植时另修掉三个边界问题（详见 README）：
  - 旧平台是**全局单值**，这里改成**按群配置**（群消息列表每行一份），未登记群走默认值；
  - 旧平台 `config_editor.py` 只校验 `isdigit()`、**不夹逼 0..100**：填 999 会恒回复，
    空串静默变 0、非数字静默变 100。这里显式夹逼 0..100，并对非空非法值报错；
  - 旧平台默认关键词是占位符 `['1']`，这里默认不选规则（不填就不会误触发）。

本模块只做「是否回复」的纯函数判定与参数归一化，不接消息平台、不发消息、不读 vault；
Rule 文档由调用方（总控台 / 未来的消息适配器）读取后把触发词传进 `decide_reply()`。
"""
from __future__ import annotations

import random
import re

# 与旧平台 config.py 默认值对齐（关键词占位符除外）
DEFAULT_REPLY_PROBABILITY = 100
DEFAULT_RULE_IGNORE_PROBABILITY = True
DEFAULT_ACCEPT_ALL = False
DEFAULT_AT_REPLY = False
DEFAULT_RULE_REPLY = True
DEFAULT_RULE_TRIGGER = ""

PROBABILITY_MIN, PROBABILITY_MAX = 0, 100
MAX_KEYWORDS = 30
MAX_KEYWORD_LEN = 50

# 控制台下拉挡位：不让人手填 0-100 的任意数字，只给几档能明显区分的频率。
# 私聊 / 群聊共用这套挡位，语义一致：先过门禁（群）或已登记（私聊），再按概率掷点。
PROBABILITY_TIERS = (0, 10, 30, 50, 70, 100)
_TIER_HINTS = {
    0: "从不回复：等于静默，只留档不回话",
    10: "十句里约回一句：存在感最弱，几乎不打扰",
    30: "三句回一句：偶尔搭话，看着像在忙",
    50: "一半概率回：最接近真人的「看心情」",
    70: "十句回七句：积极但有遗漏，不会每句都接",
    100: "收到就回：门禁通过后必回（私聊即全应答）",
}


def probability_tiers() -> list[dict]:
    """控制台下拉候选：`[{value, label, hint}]`，前端不写死数字。"""
    return [{"value": v, "label": f"{v}%", "hint": _TIER_HINTS[v]}
            for v in PROBABILITY_TIERS]


def nearest_tier(value) -> int:
    """把任意 0-100 的数字吸附到最近的挡位（兼容旧配置里的 45 / 80 这类值）。"""
    n = parse_probability(value)
    return min(PROBABILITY_TIERS, key=lambda t: (abs(t - n), t))

# Rule 文档里写触发词的正文小标题（中英文、1~6 级 #）
_TRIGGER_HEADING = re.compile(
    r"^#{1,6}\s*(触发词|触发关键词|触发规则|触发条件|triggers?|keywords?)\s*$",
    re.IGNORECASE,
)


class GroupReplyError(ValueError):
    """群聊回复策略参数非法。"""


def default_settings() -> dict:
    """一行群条目的回复策略默认值（不含名称 / Soul / User / Rule / 备注）。"""
    return {
        "reply_probability": DEFAULT_REPLY_PROBABILITY,
        "rule_ignore_probability": DEFAULT_RULE_IGNORE_PROBABILITY,
        "accept_all": DEFAULT_ACCEPT_ALL,
        "at_reply": DEFAULT_AT_REPLY,
        "rule_reply": DEFAULT_RULE_REPLY,
        "rule_trigger": DEFAULT_RULE_TRIGGER,
    }


def _pick(cfg: dict, key: str, legacy: str, default):
    """兼容 v0.8 之前写进 YAML 的旧字段名（keyword_* / keywords）。"""
    if key in cfg and cfg[key] is not None:
        return cfg[key]
    if legacy in cfg and cfg[legacy] is not None:
        return cfg[legacy]
    return default


def parse_probability(value, *, strict: bool = False) -> int:
    """把回复概率归一化为 0..100 的整数。

    - 缺省 / 空串 → 旧平台默认值 100（不算非法，方便只提交部分字段）；
    - 超范围 → 夹逼到 0..100（修掉旧平台不夹逼的边界）；
    - 非空但非数字且 strict=True → 抛错（旧平台会静默改成 100）。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_REPLY_PROBABILITY
    if isinstance(value, bool):
        if strict:
            raise GroupReplyError("回复概率必须是 0-100 的整数")
        return DEFAULT_REPLY_PROBABILITY
    try:
        if isinstance(value, (int, float)):
            n = int(value)
        else:
            s = str(value).strip()
            if not re.fullmatch(r"[+-]?\d+", s):
                raise ValueError(s)
            n = int(s)
    except (ValueError, TypeError):
        if strict:
            raise GroupReplyError(f"回复概率必须是 0-100 的整数：{value!r}") from None
        return DEFAULT_REPLY_PROBABILITY
    return max(PROBABILITY_MIN, min(PROBABILITY_MAX, n))


def as_bool(value, default: bool = False) -> bool:
    """兼容 YAML 布尔 / 数字 / 表单字符串 "true|false|1|0|on|off"。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on", "是"):
        return True
    if s in ("false", "0", "no", "off", "", "否"):
        return False
    return default


def parse_keywords(value) -> list[str]:
    """触发词归一化：中文逗号 / 空白都视作分隔符，去空、去重、限量、限长。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = [str(x).strip() for x in value]
    else:
        normalized = re.sub(r"，|\s+", ",", str(value))
        items = normalized.split(",")
    out: list[str] = []
    for k in items:
        k = k.strip()
        if k and len(k) <= MAX_KEYWORD_LEN and k not in out:
            out.append(k)
        if len(out) >= MAX_KEYWORDS:
            break
    return out


def parse_rule_triggers(doc: dict | None) -> list[str]:
    """从一篇 Rule 文档解析触发词（frontmatter 优先，其次正文「## 触发词」段）。

    :param doc: `EntityDocs.get("rule", name)` 的返回值，含 `meta` 与 `body`。
    :return: 触发词列表；文档不存在 / 未配置触发词时返回空列表。
    """
    if not isinstance(doc, dict):
        return []
    meta = doc.get("meta") or {}
    if isinstance(meta, dict):
        for key in ("keywords", "trigger_keywords", "triggers"):
            if key in meta:
                words = parse_keywords(meta[key])
                if words:
                    return words
    body = str(doc.get("body") or "")
    lines, capture = [], False
    for line in body.splitlines():
        s = line.strip()
        if _TRIGGER_HEADING.match(s):
            capture = True
            continue
        if capture:
            if s.startswith("#") or s.startswith("---"):
                break
            if s:
                lines.append(s)
    return parse_keywords(" ".join(lines)) if lines else []


def strip_at(content: str, robot_name: str) -> tuple[str, bool]:
    """照搬旧平台三种 @ 写法：@名字\\u2005 / @名字(空格) / 单独一条 @名字。

    命中后把 @ 前缀从正文里去掉（只去掉第一处），返回 (处理后的正文, 是否被@)。
    """
    text = str(content or "")
    name = str(robot_name or "").strip()
    if not name:
        return text, False
    unicode_at = f"@{re.escape(name)}\u2005"
    space_at = f"@{re.escape(name)} "
    exact_at = f"@{re.escape(name)}"
    if re.search(unicode_at, text):
        return re.sub(unicode_at, "", text, 1).strip(), True
    if re.search(space_at, text):
        return re.sub(space_at, "", text, 1).strip(), True
    if text.strip() == exact_at:
        return "", True
    return text, False


def decide_reply(row: dict | None, content: str, *, robot_name: str = "",
                 rng=None, rule_keywords=None, rule_doc_found=None) -> dict:
    """旧平台群聊「是否回复」判定链的纯函数版（触发词改由 Rule 文档提供）。

    :param row: 群消息列表里的一行（缺省字段走旧平台默认值）。
    :param content: 群消息正文。
    :param robot_name: 机器人在群里的昵称，用于识别 @（留空则不判定 @）。
    :param rng: 可注入随机数发生器（测试用），需实现 randint(1, 100)。
    :param rule_keywords: 从该群绑定的 Rule 文档解析出的触发词列表，由调用方读取 vault 后传入；
                          缺省时回退到 row["rule_keywords"]（便于不连 vault 的离线调用）。
    :param rule_doc_found: Rule 文档是否读到（True/False/None），仅用于结果里回显。
    :return: 判定结果字典，含 reply / reason / 各触发标志 / 概率 / 掷骰值。
    """
    cfg = row or {}
    s = default_settings()
    accept_all = as_bool(cfg.get("accept_all"), s["accept_all"])
    at_reply = as_bool(cfg.get("at_reply"), s["at_reply"])
    rule_reply = as_bool(_pick(cfg, "rule_reply", "keyword_reply", s["rule_reply"]),
                         s["rule_reply"])
    ignore = as_bool(
        _pick(cfg, "rule_ignore_probability", "keyword_ignore_probability",
              s["rule_ignore_probability"]),
        s["rule_ignore_probability"])
    rule_trigger = str(cfg.get("rule_trigger") or "").strip()
    triggers = parse_keywords(
        rule_keywords if rule_keywords is not None else cfg.get("rule_keywords"))
    probability = parse_probability(cfg.get("reply_probability"))

    text = str(content or "")
    at_triggered = False
    # @ 检测始终生效（只要开启 at_reply 且知道机器人昵称），命中即 100% 回复。
    # 旧平台在 accept_all=true 时跳过 @ 检测，导致 @ 消息和普通消息一样掉进概率桶；
    # 这里改为始终检测，@ 前缀照常剥离，并在下方强制 bypass 概率。
    if at_reply and robot_name:
        text, at_triggered = strip_at(text, robot_name)

    rule_triggered = bool(
        rule_reply and rule_trigger and triggers and any(k in text for k in triggers))
    basic = accept_all or at_triggered or rule_triggered

    parts = []
    if accept_all:
        parts.append("接收所有消息")
    if at_triggered:
        parts.append("被@")
    if rule_triggered:
        parts.append("Rule 规则")

    decision = {
        "reply": False,
        "reason": "",
        "basic_trigger_met": basic,
        "trigger": "+".join(parts) if parts else "无",
        "accept_all": accept_all,
        "at_triggered": at_triggered,
        "rule_triggered": rule_triggered,
        "rule_trigger": rule_trigger,
        "rule_reply": rule_reply,
        "rule_keywords": triggers,
        "rule_keywords_hit": ([k for k in triggers if k in text]
                              if rule_triggered else []),
        "rule_doc_found": rule_doc_found,
        "reply_probability": probability,
        "rule_ignore_probability": ignore,
        "roll": None,
        "bypass_probability": False,
        "content": text,
    }

    if not basic:
        decision["reason"] = "未满足基本触发条件（接收所有消息 / 被@ / 命中 Rule 规则），忽略"
        if rule_trigger and not triggers:
            if rule_doc_found is False:
                decision["reason"] += f"；Rule「{rule_trigger}」未读到（Obsidian 未启动或文档已删）"
            else:
                decision["reason"] += f"；Rule「{rule_trigger}」未配置触发词"
        return decision

    if rule_triggered and ignore:
        decision.update(
            reply=True, bypass_probability=True,
            reason=f"命中 Rule 规则「{rule_trigger}」且开启「命中规则时忽略回复概率」"
                   " → 必定回复（优先于概率）")
        return decision

    # 被 @ 即 100% 回复（写死，不随概率门控；@ 检测已在上方完成）
    if at_triggered:
        decision.update(
            reply=True, bypass_probability=True,
            reason="被 @ 提及 → 必定回复（忽略回复概率，设计上 @ 即 100%）")
        return decision

    roll = (rng or random).randint(PROBABILITY_MIN + 1, PROBABILITY_MAX)
    decision["roll"] = roll
    if roll <= probability:
        decision.update(reply=True, reason=f"通过回复概率：掷出 {roll} ≤ {probability}% → 回复")
    else:
        decision["reason"] = f"未通过回复概率：掷出 {roll} > {probability}% → 忽略"
    return decision
