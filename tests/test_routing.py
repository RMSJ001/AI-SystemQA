"""路由与判定测试：会话类型兜底 / 私聊概率挡位 / 群聊门禁回归 / 机器人字段。

跑法：python tests/test_routing.py
不连 Obsidian、不调模型、不接微信；三张表都用临时 YAML 文件。
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bot.group_profiles import GroupProfiles
from app.bot.group_reply import PROBABILITY_TIERS, probability_tiers
from app.bot.robot_profiles import RobotProfileError, RobotProfiles
from app.bot.router import Router
from app.bot.runtime import BotRuntime, detect_chat_type
from app.bot.user_profiles import UserProfiles


class Rng:
    """固定掷点的假随机源（1..100）。"""

    def __init__(self, value):
        self.value = value

    def randint(self, a, b):  # noqa: ARG002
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


def build_tables(td: Path):
    users = UserProfiles(td / "chat_users.yaml")
    groups = GroupProfiles(td / "chat_groups.yaml")
    robots = RobotProfiles(td / "chat_robots.yaml")
    bot = robots.add({"name": "机器人A", "app": "wechat", "soul": "S1", "user": "U1"})
    groups.add({"group_name": "3B", "robot": bot["id"], "soul": "S1", "user": "U1",
                "rule": "", "note": "", "reply_probability": 100,
                "rule_ignore_probability": True, "accept_all": False,
                "at_reply": False, "rule_reply": True, "rule_trigger": ""})
    return users, groups, robots, bot


async def main():
    print("— 1. 会话类型判定：适配器优先，群消息列表兜底 —")
    is_group = lambda n: n == "3B"          # noqa: E731
    assert detect_chat_type({"name": "3B", "is_group": True}) == "group"
    assert detect_chat_type({"name": "3B", "is_group": False}) == "private", \
        "适配器显式说私聊就要信它，不能被群表改判"
    assert detect_chat_type({"name": "随便", "type": "chatroom"}) == "group"
    assert detect_chat_type({"name": "随便", "type": "group"}) == "group"
    assert detect_chat_type({"name": "随便", "type": "private"}) == "private"
    assert detect_chat_type({"name": "3B"}, is_group) == "group", \
        "老适配器没上报类型时，名字命中群表必须按群处理"
    assert detect_chat_type({"name": "路人甲"}, is_group) == "private"
    assert detect_chat_type({}, is_group) == "private"
    print("   ✓ is_group/type 优先；缺类型时按群表兜底；未知一律私聊")

    print("— 2. 概率挡位：只有 0/10/30/50/70/100，由后端下发 —")
    assert PROBABILITY_TIERS == (0, 10, 30, 50, 70, 100), PROBABILITY_TIERS
    tiers = probability_tiers()
    assert [t["value"] for t in tiers] == list(PROBABILITY_TIERS)
    assert all(t["label"].endswith("%") and t["hint"] for t in tiers), tiers
    print("   ✓ " + " / ".join(t["label"] for t in tiers))

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        users, groups, robots, bot = build_tables(td)

        print("— 3. 机器人列表：dm_reply_probability 默认 100、可改、非法值报错 —")
        assert bot["dm_reply_probability"] == 100, bot
        row = robots.list()[0]
        assert row["dm_reply_probability"] == 100, row
        upd = robots.update(bot["id"], {"name": row["name"], "app": "wechat",
                                        "soul": row["soul"], "user": row["user"],
                                        "dm_reply_probability": 50})
        assert upd["dm_reply_probability"] == 50, upd
        assert robots.list()[0]["dm_reply_probability"] == 50, "落盘后应读回 50"
        clamped = robots.update(bot["id"], {"name": row["name"], "app": "wechat",
                                            "soul": "", "user": "",
                                            "dm_reply_probability": 999})
        assert clamped["dm_reply_probability"] == 100, "超范围应夹逼到 100"
        try:
            robots.add({"name": "坏值", "app": "wechat", "dm_reply_probability": "abc"})
            raise AssertionError("非数字概率应报错")
        except RobotProfileError as e:
            assert "私聊回复概率" in str(e), e
        # 复原成 100，后面的判定用 100 做基线
        robots.update(bot["id"], {"name": row["name"], "app": "wechat",
                                  "soul": "S1", "user": "U1",
                                  "dm_reply_probability": 100})
        print("   ✓ 默认 100 / 可改 50 / 999 夹逼 100 / 'abc' 报错")

        router = Router(users=users, groups=groups, robots=robots, docs=FakeDocs())

        print("— 4. 路由：群表登记的名字识别为群；私聊读机器人概率 —")
        assert router.is_group("3B") is True
        assert router.is_group("路人甲") is False
        g_route = router.resolve(bot["id"], "3B", "group")
        assert g_route.chat_type == "group", g_route.as_dict()
        p_route = router.resolve(bot["id"], "路人甲", "private")
        assert p_route.dm_probability == 100, p_route.as_dict()
        assert p_route.as_dict()["dm_reply_probability"] == 100
        print("   ✓ 3B → group；私聊路由带上 dm_reply_probability=100")

        print("— 5. 私聊概率：门禁之外单独掷点，挡位线性生效 —")
        cases = [(100, 100, True), (100, 1, True), (50, 50, True),
                 (50, 51, False), (30, 30, True), (30, 31, False),
                 (0, 1, False), (0, 100, False)]
        for prob, roll, want in cases:
            p_route.dm_probability = prob
            d = router.decide(p_route, "在吗", rng=Rng(roll))
            assert d["reply"] is want, (prob, roll, want, d)
            assert d["reply_probability"] == prob and d["roll"] == roll, d
            assert "私聊" in d["reason"] and f"{prob}%" in d["reason"], d["reason"]
        print("   ✓ 100/50/30/0 四档 × 边界掷点全部符合预期")

        print("— 6. 回归：群聊门禁仍然在前，概率再高也不能绕过 —")
        g_route.dm_probability = 100
        d = router.decide(g_route, "太慢了", rng=Rng(1))
        assert d["chat_type"] == "group"
        assert d["basic_trigger_met"] is False, d
        assert d["reply"] is False, d
        assert "未满足基本触发条件" in d["reason"], d["reason"]
        assert d["roll"] is None, "门禁没过不应该掷骰"
        print("   ✓ 未配触发词时，100% 概率也不会回（概率在门禁之后）")

        print("— 7. 运行时：群消息没带 is_group 也不会再走私聊分支 —")
        runtime = BotRuntime(router=router, manager=FakeManager(),
                             store=NullStore(), builder=object())
        runtime._robot = robots.list()[0]          # noqa: SLF001
        out = await runtime.handle_inbound({
            "chat": {"name": "3B"},               # 模拟老适配器：只有名字
            "message": {"content": "太慢了", "sender": "群友", "attr": "friend"},
        })
        assert out["ok"] and out["reply"] is None, out
        assert out["decision"]["chat_type"] == "group", out["decision"]
        assert out["route"]["chat_type"] == "group", out["route"]
        assert runtime.status()["stats"]["ignored"] == 1, runtime.status()["stats"]
        events = [e["text"] for e in runtime.events()]
        assert any("识别为群聊" in t for t in events), events
        print("   ✓ 判定为群 → 门禁不过 → 忽略（不再走「私聊登记即回」）")

        print("— 8. 运行时：私聊仍按机器人概率决定回不回 —")
        runtime._robot = robots.list()[0]          # noqa: SLF001
        robots.update(bot["id"], {"name": robots.list()[0]["name"], "app": "wechat",
                                  "soul": "S1", "user": "U1",
                                  "dm_reply_probability": 0})
        out = await runtime.handle_inbound({
            "chat": {"name": "路人甲", "is_group": False},
            "message": {"content": "你好", "attr": "friend"},
        })
        assert out["reply"] is None and out["decision"]["reply_probability"] == 0, out
        assert "忽略" in out["decision"]["reason"], out["decision"]
        tm = [x for x in runtime.manager.lines if x[0] == "路人甲"]
        assert tm and tm[-1][5] == "ignored", tm
        print("   ✓ 0% → 不回，但消息照样以 ignored 写进临时记忆")

    print("\n路由与判定全部通过 ✅（临时目录建表，未连 Obsidian / 未调模型）")


if __name__ == "__main__":
    asyncio.run(main())
