"""Rule「固定回复」测试：解析 / 匹配 / 路由取用 / 运行时短路（无需模型、无需 Obsidian）。

跑法：python tests/test_fixed_reply.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bot.fixed_reply import match_fixed_reply, parse_fixed_replies
from app.bot.prompt_builder import extract_section
from app.bot.router import Router
from app.bot.runtime import BotRuntime

RULE_BODY = """\
## 回复规则
1、用户发送1，机器人回复2
2、语气随意

## 固定回复
1 => 2
你好|hi|在吗 => 你好呀，有什么可以帮你？
- 价格 -> 基础版 99 元/月
// 这一行是注释，应被跳过
价格表：月付 → 见官网
"""


class FakeDocs:
    def __init__(self, docs: dict):
        self.docs = docs

    def get(self, kind, name):
        return self.docs.get((kind, name))


class FakeUsers:
    def __init__(self, row):
        self._row = row

    def list(self):
        return [self._row]

    def resolve(self, name, robot=""):
        return self._row if name == self._row.get("nickname") else None


class FakeGroups:
    def list(self):
        return []

    def resolve(self, name, robot=""):
        return None


class FakeRobots:
    def __init__(self, robot):
        self._robot = robot

    def list(self):
        return [self._robot]


class FakeManager:
    """只实现运行时用到的三个方法：record / retrieve / summarize。"""

    def __init__(self):
        self.lines = []
        self.top_k = 5

    def record(self, session, role, content, persona, bot=None, tag="replied"):
        self.lines.append((session, role, content, persona, bot, tag))

    def retrieve(self, session, query, k=5, persona=None, bot=None):
        return []

    def summarize(self, *a, **kw):
        return {"ok": False, "reason": "not used"}


class NullStore:
    def __init__(self):
        self.short = {}

    def get_short(self, key):
        return list(self.short.get(key, []))

    def add_short(self, key, role, content):
        self.short.setdefault(key, []).append({"role": role, "content": content})


async def main():
    print("— 1. 解析：分隔符 / 多触发词 / 项目符号 / 注释 —")
    rules = parse_fixed_replies(RULE_BODY)
    assert len(rules) == 4, rules
    assert rules[0] == {"triggers": ["1"], "reply": "2"}, rules[0]
    assert rules[1]["triggers"] == ["你好", "hi", "在吗"], rules[1]
    assert rules[1]["reply"] == "你好呀，有什么可以帮你？", rules[1]
    assert rules[2] == {"triggers": ["价格"], "reply": "基础版 99 元/月"}, rules[2]
    assert rules[3] == {"triggers": ["价格表：月付"], "reply": "见官网"}, rules[3]
    print("   ✓ 4 条规则：=> / -> / → / | 多触发词都解析正确，// 注释被跳过")

    print("— 2. 没有 `## 固定回复` 段时必须返回空（不能兜底全文）—")
    plain = "## 回复规则\n1、用户发送1，机器人回复2\n"
    assert parse_fixed_replies(plain) == [], parse_fixed_replies(plain)
    assert parse_fixed_replies("1 => 2\n随便一段话") == [], "无标题的裸文本不应被当成固定回复"
    print("   ✓ 普通 Rule 不会被误判成固定回复")

    print("— 3. 段边界：`## 固定回复` 之后的新标题不混进来 —")
    two = "## 固定回复\n1 => 2\n\n## 触发词\n加群|进群\n"
    r2 = parse_fixed_replies(two)
    assert len(r2) == 1 and r2[0]["reply"] == "2", r2
    print("   ✓ 后面的 `## 触发词` 段没有污染固定回复")

    print("— 4. 匹配：全等 / 空白压缩 / 忽略大小写 —")
    assert match_fixed_reply(rules, "1") == "2"
    assert match_fixed_reply(rules, "  1  ") == "2"
    assert match_fixed_reply(rules, "HI") == "你好呀，有什么可以帮你？"
    assert match_fixed_reply(rules, "11") is None
    assert match_fixed_reply(rules, "1 2") is None
    assert match_fixed_reply(rules, "") is None
    print("   ✓ 「1」命中、「11」「1 2」不命中（全等而非包含）")

    print("— 5. 回归：`## 回复规则` 抽取行为未变 —")
    assert extract_section(RULE_BODY) == "1、用户发送1，机器人回复2\n2、语气随意", \
        repr(extract_section(RULE_BODY))
    assert extract_section("没有标题，只有一句话") == "没有标题，只有一句话", \
        "无标题文档仍应整篇兜底"
    print("   ✓ 有 `## 回复规则` 取该段；无标题时整篇兜底")

    print("— 6. Router.fixed_reply：按会话绑定的 Rule 取值 —")
    robot = {"id": "bot1", "name": "机器人A", "app": "wechat", "soul": "S1", "user": "U1"}
    row = {"id": "r1", "nickname": "甲", "robot": "bot1", "soul": "S1", "user": "U1",
           "rule": "R1", "note": ""}
    docs = FakeDocs({("rule", "R1"): {"body": RULE_BODY}})
    rt_router = Router(users=FakeUsers(row), groups=FakeGroups(),
                       robots=FakeRobots(robot), docs=docs)
    route = rt_router.resolve("bot1", "甲", "private")
    assert route.rule == "R1", route.as_dict()
    assert rt_router.fixed_reply(route, "1") == "2"
    assert rt_router.fixed_reply(route, "你好") == "你好呀，有什么可以帮你？"
    assert rt_router.fixed_reply(route, "3") is None
    empty = rt_router.resolve("bot1", "乙", "private")     # 未登记 -> 无 Rule
    assert rt_router.fixed_reply(empty, "1") is None
    print("   ✓ 命中取到固定回复；未绑定 Rule / 未登记会话都返回 None")

    print("— 7. 运行时：命中固定回复时短路，不调模型 —")
    mgr = FakeManager()
    runtime = BotRuntime(router=rt_router, manager=mgr,
                         store=NullStore(), builder=object())
    runtime._robot = robot                                  # noqa: SLF001
    out = await runtime.handle_inbound({
        "chat": {"name": "甲", "type": "private"},
        "message": {"content": "1", "sender": "甲", "attr": "friend"},
    })
    assert out["ok"] and out["reply"] == "2", out
    assert out["decision"]["fixed"] is True, out["decision"]
    assert "未调用模型" in out["decision"]["reason"], out["decision"]
    bots = [x[4] for x in mgr.lines if x[2] in ("1", "2")]
    assert bots == ["bot1", "bot1"], mgr.lines             # 用户消息 + 固定回复都留档
    print("   ✓ reply='2'，decision.fixed=True，临时记忆两条都带 bot_id")

    mgr.lines.clear()
    out2 = await runtime.handle_inbound({
        "chat": {"name": "甲", "type": "private"},
        "message": {"content": "随便说点什么", "sender": "甲", "attr": "friend"},
    })
    assert not out2.get("reply") and out2.get("error"), \
        "未命中固定回复时应落到 _generate（builder 是假对象，必然报错）"
    print("   ✓ 未命中不短路，仍走模型链路")

    print("\n固定回复全部通过 ✅（未连真实 Obsidian、未调用任何模型）")


if __name__ == "__main__":
    asyncio.run(main())
