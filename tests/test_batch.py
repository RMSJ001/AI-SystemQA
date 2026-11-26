"""批次测试：合并保留发言人 / 逐条固定回复 / 逐条门禁 + 整批一次掷点。

跑法：python tests/test_batch.py
不连 Obsidian、不调模型、不接微信；adapter 只跑 Buffer 与 payload 组装。
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapter"))

from app.bot.group_profiles import GroupProfiles
from app.bot.robot_profiles import RobotProfiles
from app.bot.router import Router
from app.bot.runtime import BotRuntime
from app.bot.user_profiles import UserProfiles
from wx_adapter import Adapter, Buffer


class CountingRng:
    """记录被调用次数的假随机源，用来证明「整批只掷一次」。"""

    def __init__(self, value=1):
        self.value = value
        self.calls = 0

    def randint(self, a, b):  # noqa: ARG002
        self.calls += 1
        return self.value


class FakeDocs:
    def __init__(self, docs=None):
        self.docs = docs or {}

    def get(self, kind, name):
        return self.docs.get((kind, name))


class FakeManager:
    def __init__(self):
        self.lines = []
        self.top_k = 5

    def record(self, session, role, content, persona, bot=None, tag="replied"):
        self.lines.append((session, role, content, persona, bot, tag))

    def retrieve(self, *a, **kw):
        return []

    def summarize(self, *a, **kw):
        return {"ok": False, "reason": "not used"}


class NullStore:
    def get_short(self, key):
        return []

    def add_short(self, key, role, content):
        pass


RULE_BODY = """## 回复规则
用户只发送「1」时，回复「2」。

## 固定回复
1 => 2
"""


def collect_buffer(wait=7.0, max_wait=60.0, max_items=99):
    out = []
    buf = Buffer(lambda chat, items: out.append((chat, items)),
                 wait=wait, max_wait=max_wait, max_items=max_items)
    return buf, out


def build(td: Path, *, accept_all=False, rule_trigger="", rule_reply=True,
          prob=100, suffix=""):
    users = UserProfiles(td / "chat_users.yaml")
    groups = GroupProfiles(td / "chat_groups.yaml")
    robots = RobotProfiles(td / "chat_robots.yaml")
    bot = robots.add({"name": f"机器人A{suffix}", "app": "wechat",
                      "soul": "S1", "user": "U1"})
    groups.add({"group_name": f"3B{suffix}", "robot": bot["id"], "soul": "S1", "user": "U1",
                "rule": "Test-Rule", "note": "", "reply_probability": prob,
                "rule_ignore_probability": True, "accept_all": accept_all,
                "at_reply": False, "rule_reply": rule_reply,
                "rule_trigger": rule_trigger})
    docs = FakeDocs({("rule", "Test-Rule"): {"body": RULE_BODY, "meta": {}},
                     ("rule", "Trig"): {"body": "## 触发词\n3B\n小助手\n", "meta": {}}})
    return Router(users=users, groups=groups, robots=robots, docs=docs), robots, bot


async def main():
    print("— 1. 适配器：合并保留每条的发件人与原文 —")
    a = Adapter("http://127.0.0.1:8080", "t")
    a._send_merged("3B", [
        {"sender": "张三", "text": "太慢了", "is_group": True, "ts": 1.0},
        {"sender": "李四", "text": "让AI自己定义", "is_group": True, "ts": 2.0},
    ])
    item = a.outbox.get_nowait()
    assert item["is_group"] is True
    assert item["messages"] == [
        {"sender": "张三", "text": "太慢了", "ts": 1.0},
        {"sender": "李四", "text": "让AI自己定义", "ts": 2.0}], item["messages"]
    assert item["content"] == "张三：太慢了\n李四：让AI自己定义", item["content"]
    assert item["sender"] == "张三、李四", item["sender"]
    print("   ✓ messages 逐条保留；content 带「发言人：」前缀；sender 汇总")

    a._send_merged("测试用户", [{"sender": "测试用户", "text": "1", "is_group": False,
                              "ts": 3.0}])
    item = a.outbox.get_nowait()
    assert item["content"] == "1", "私聊不能拼前缀，否则固定回复全等匹配会失效"
    assert item["messages"][0]["text"] == "1"
    print("   ✓ 私聊不拼前缀（固定回复的 `1 => 2` 才能全等命中）")

    print("— 2. 适配器：静默窗口 + 两道上限 —")
    buf, out = collect_buffer(wait=0.15, max_wait=60)
    buf.push("群", "a", {"sender": "A", "is_group": True})
    buf.push("群", "b", {"sender": "B", "is_group": True})
    assert not out, "静默窗口内不应立即 flush"
    time.sleep(0.4)
    assert len(out) == 1 and [i["text"] for i in out[0][1]] == ["a", "b"], out
    print("   ✓ 静默 0.15s 后合并成一批（2 条）")

    buf, out = collect_buffer(wait=9, max_wait=0.2)
    buf.push("群", "a", {"sender": "A"})
    time.sleep(0.25)
    buf.push("群", "b", {"sender": "B"})      # max_wait 到点 → 不等静默，立即发
    assert out and [i["text"] for i in out[0][1]] == ["a", "b"], out
    print("   ✓ 群一直在说话时 max_wait 强制 flush（不再被 debounce 无限延后）")

    buf, out = collect_buffer(wait=9, max_items=3)
    for i in range(3):
        buf.push("群", f"m{i}", {"sender": "A"})
    assert out and len(out[0][1]) == 3, out
    print("   ✓ 满 3 条立即成批（max_items 上限生效）")

    print("— 3. 固定回复：逐条全等匹配，前缀不再破坏命中 —")
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        router, robots, bot = build(td)
        route = router.resolve(bot["id"], "3B", "group")
        rules = router.fixed_rules(route)
        assert len(rules) == 1 and rules[0]["reply"] == "2", rules

        reply, hit = router.fixed_reply_batch(route, ["1", "让AI自己定义"])
        assert reply == "2" and hit == "1", (reply, hit)
        reply, hit = router.fixed_reply_batch(route, ["张三：1"])   # 带前缀 → 不命中
        assert reply == "", (reply, hit)
        reply, hit = router.fixed_reply_batch(route, ["张三：1"], fallback="1")
        assert reply == "2", "整块兜底应能命中"
        reply, hit = router.fixed_reply_batch(route, ["1", "x"], rules=[])
        assert reply == "", "没有固定回复规则时不能命中"
        print("   ✓ 逐条比 → 命中第二条；带前缀不命中但整块兜底可救")

        print("— 4. 群门禁：逐条判断，命中触发词的那条决定回复 —")
        router2, robots2, bot2 = build(td, rule_trigger="Trig", suffix="2")
        g_route = router2.resolve(bot2["id"], "3B2", "group")
        d_single = router2.decide(g_route, "3B 在吗", rng=CountingRng(1))
        assert d_single["basic_trigger_met"] is True, d_single
        # 整块里带触发词但分配到「李四」那条上，逐条判定仍应命中
        d = router2.decide(g_route, "张三：今天好热\n李四：3B 帮我看下",
                           parts=["今天好热", "3B 帮我看下"], rng=CountingRng(1))
        assert d["basic_trigger_met"] is True and d["reply"] is True, d
        assert d["bypass_probability"] is True, "命中触发词且开启忽略概率 → 必回"
        assert d["batched"] == 2, d
        print("   ✓ 任一条命中触发词即算门禁通过（bypass 概率）")

        print("— 5. 群概率：一批只掷一次，不被条数放大 —")
        router3, robots3, bot3 = build(td, accept_all=True, prob=50, suffix="3")
        g3 = router3.resolve(bot3["id"], "3B3", "group")
        rng = CountingRng(1)
        d = router3.decide(g3, "a", parts=["a", "b", "c", "d", "e"], rng=rng)
        assert rng.calls == 1, f"一批 5 条只该掷 1 次，实际 {rng.calls} 次"
        assert d["reply"] is True and d["roll"] == 1 and d["batched"] == 5, d
        rng = CountingRng(99)
        d = router3.decide(g3, "a", parts=["a", "b", "c"], rng=rng)
        assert d["reply"] is False and "未通过回复概率" in d["reason"], d
        print("   ✓ 5 条一批 → 掷点 1 次；掷大不通过时整批忽略")

        print("— 6. 运行时：一批合并消息按条判定、按条留档 —")
        runtime = BotRuntime(router=router, manager=FakeManager(),
                             store=NullStore(), builder=object())
        runtime._robot = robots.list()[0]          # noqa: SLF001
        out = await runtime.handle_inbound({
            "chat": {"name": "3B", "is_group": True},
            "message": {
                "content": "张三：太慢了\n李四：1",
                "sender": "张三、李四",
                "messages": [{"sender": "张三", "text": "太慢了"},
                             {"sender": "李四", "text": "1"}],
                "attr": "friend",
            },
        })
        assert out["ok"] and out["reply"] == "2", out
        assert out["decision"]["fixed"] is True, out["decision"]
        assert out["decision"]["fixed_trigger"] == "1", out["decision"]
        tm = [x for x in runtime.manager.lines if x[0] == "3B"]
        assert [x[2] for x in tm[:2]] == ["张三：太慢了", "李四：1"], tm
        assert all(x[5] == "replied" for x in tm[:2]), tm
        assert tm[-1][1] == "assistant" and tm[-1][2] == "2", tm
        print("   ✓ content 带前缀时仍命中固定回复 `1 => 2`；两条各写一行记忆")

        print("— 7. 运行时：整批忽略时按条写 ignored（不丢发言人）—")
        runtime.manager.lines.clear()
        out = await runtime.handle_inbound({
            "chat": {"name": "3B", "is_group": True},
            "message": {
                "content": "张三：今天好热\n李四：晚上吃什么",
                "sender": "张三、李四",
                "messages": [{"sender": "张三", "text": "今天好热"},
                             {"sender": "李四", "text": "晚上吃什么"}],
                "attr": "friend",
            },
        })
        assert out["reply"] is None, out
        assert out["decision"]["batched"] == 2, out["decision"]
        tm = [x for x in runtime.manager.lines if x[0] == "3B"]
        assert [x[2] for x in tm] == ["张三：今天好热", "李四：晚上吃什么"], tm
        assert all(x[5] == "ignored" for x in tm), tm
        print("   ✓ 门禁不过 → 两条各一行 ignored，发言人保留")

        print("— 8. 向后兼容：老适配器只给 content 时行为不变 —")
        runtime.manager.lines.clear()
        out = await runtime.handle_inbound({
            "chat": {"name": "3B"},
            "message": {"content": "1", "sender": "群友", "attr": "friend"},
        })
        assert out["reply"] == "2", out
        assert out["decision"]["fixed"] is True
        tm = [x for x in runtime.manager.lines if x[0] == "3B"]
        assert len(tm) == 2 and tm[0][2] == "群友：1", tm
        print("   ✓ 没有 messages 字段时退化成单条，固定回复照常命中")

    print("\n批次处理全部通过 ✅（临时目录建表，未连 Obsidian / 未调模型）")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
