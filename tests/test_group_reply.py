"""群聊判定 decide_reply 单元测试：@ 强制 100% / Rule 100% / 概率桶。

不连 Obsidian、不调模型、不接微信；纯函数 + 注入假 rng。
跑法：python tests/test_group_reply.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bot.group_reply import decide_reply

ROBOT = "小助手"


class Rng:
    """固定掷点的假随机源（1..100）。"""

    def __init__(self, value):
        self.value = value

    def randint(self, a, b):  # noqa: ARG002
        return self.value


def row(**kw):
    base = {
        "reply_probability": 50,
        "rule_ignore_probability": True,
        "accept_all": True,
        "at_reply": True,
        "rule_reply": True,
        "rule_trigger": "R",
    }
    base.update(kw)
    return base


def check(name, cond):
    print(("✓" if cond else "✗"), name)
    assert cond, name


def main():
    print("— 1. @ 消息在 accept_all=true + 概率50% 下仍 100% 回复 —")
    d = decide_reply(row(), f"@{ROBOT} 你好", robot_name=ROBOT, rng=Rng(99))
    check("@ 触发 at_triggered", d["at_triggered"] is True)
    check("@ 必定回复", d["reply"] is True)
    check("@ 绕过概率", d["bypass_probability"] is True)
    check("@ 把 @前缀剥离", d["content"] == "你好")
    check("@ reason 说明被@",
          "被 @" in d["reason"])

    print("— 2. @ 消息在 accept_all=false + at_reply=true 下也 100% 回复 —")
    d = decide_reply(row(accept_all=False), f"@{ROBOT} 在吗",
                     robot_name=ROBOT, rng=Rng(99))
    check("非接收所有 + @ → reply", d["reply"] is True)
    check("非接收所有 + @ → bypass", d["bypass_probability"] is True)

    print("— 3. at_reply=false 时 @ 不触发（落在普通逻辑）—")
    d = decide_reply(row(at_reply=False), f"@{ROBOT} 你好",
                     robot_name=ROBOT, rng=Rng(1))
    check("at_reply 关 → 不识别 @", d["at_triggered"] is False)
    check("at_reply 关 + accept_all → 走概率(掷1<=50=回)", d["reply"] is True)
    d2 = decide_reply(row(at_reply=False, accept_all=False), f"@{ROBOT} 你好",
                      robot_name=ROBOT, rng=Rng(1))
    check("at_reply 关 + 非接收所有 + 非rule → 不回复", d2["reply"] is False)

    print("— 4. Rule 命中仍 100%（不受影响）—")
    d = decide_reply(row(), "这个报价多少", robot_name=ROBOT,
                     rule_keywords=["报价"], rng=Rng(99))
    check("Rule 命中 → reply", d["reply"] is True)
    check("Rule 命中 → bypass", d["bypass_probability"] is True)
    check("Rule 命中 → 非 @ 触发", d["at_triggered"] is False)

    print("— 5. 普通消息（非@非rule）走概率桶 —")
    d_yes = decide_reply(row(), "今天天气不错", robot_name=ROBOT, rng=Rng(1))
    d_no = decide_reply(row(), "今天天气不错", robot_name=ROBOT, rng=Rng(99))
    check("普通消息 掷1<=50 → 回复", d_yes["reply"] is True)
    check("普通消息 掷99>50 → 忽略", d_no["reply"] is False)
    check("普通消息 不绕过概率", d_yes["bypass_probability"] is False)

    print("— 6. 非接收所有 + 普通消息 + 非@非rule → 不回复 —")
    d = decide_reply(row(accept_all=False, at_reply=False), "随便聊聊",
                     robot_name=ROBOT, rng=Rng(1))
    check("门禁关 + 普通 → 不回复", d["reply"] is False)
    check("门禁关 reason 说明未满足条件", "未满足基本触发条件" in d["reason"])

    print("\n全部通过 ✓")


if __name__ == "__main__":
    main()
