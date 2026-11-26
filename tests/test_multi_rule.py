"""多选 Rule 回归测试：数据层 / 路由 / prompt / 判定链 / 控制台试算 / 前端控件。

背景（v1.3）：用户列表与群消息列表的「回复规则」、群消息列表的「触发规则」
都从单篇改为可勾选多篇。真源是 `rules` / `rule_triggers` 列表，单数字段
`rule` / `rule_trigger` 保留第一篇作兼容镜像，旧配置文件必须能无损读回。

跑法：python tests/test_multi_rule.py
全程用临时目录 + 假 EntityDocs，不连真实 Obsidian、不调模型、不写项目 config。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from app.bot.group_profiles import GroupProfiles  # noqa: E402
from app.bot.prompt_builder import PromptBuilder  # noqa: E402
from app.bot.router import Route, Router  # noqa: E402
from app.bot.user_profiles import (UserProfileError, UserProfiles,  # noqa: E402
                                   normalize_rule_refs)

PASS = 0


def ok(msg):
    global PASS
    PASS += 1
    print(f"  ✓ {msg}")


class FakeDocs:
    """假 EntityDocs：name -> (keywords, 正文段)。记录读取顺序便于断言。"""

    def __init__(self, docs: dict):
        self.docs = docs
        self.calls: list[str] = []

    def get(self, kind, name):
        self.calls.append(f"{kind}:{name}")
        if name not in self.docs:
            return None
        keywords, body = self.docs[name]
        return {"meta": {"type": kind, "name": name, "keywords": list(keywords)},
                "body": body, "path": f"Rule/{name}.md"}


class FakeRobots:
    def list(self):
        return []


def make_body(label: str, fixed: str = "") -> str:
    body = f"## 回复规则\n{label}：必须遵守这一条。\n"
    if fixed:
        body += f"\n## 固定回复\n{fixed}\n"
    return body


DOCS = {
    "回复A": ([], make_body("规则甲", "甲暗号 => 甲应答")),
    "回复B": ([], make_body("规则乙", "乙暗号 => 乙应答")),
    "触发甲": (["Test", "草"], make_body("触发甲正文")),
    "触发乙": (["冷死了", "草"], make_body("触发乙正文")),
    "空触发": ([], make_body("空触发正文")),
}


def test_normalize():
    print("— 1. normalize_rule_refs 归一化 —")
    assert normalize_rule_refs(None) == []
    assert normalize_rule_refs("") == []
    assert normalize_rule_refs("R1.md") == ["R1"]
    assert normalize_rule_refs(["A", "B", "A"]) == ["A", "B"]
    assert normalize_rule_refs("A, B；C") == ["A", "B", "C"]
    assert normalize_rule_refs("A、B") == ["A、B"], "顿号不是分隔符（既有语义）"
    assert normalize_rule_refs(["甲.md", "乙"]) == ["甲", "乙"]
    for bad in ("../evil", "a/b", "C:*"):
        try:
            normalize_rule_refs(bad)
        except UserProfileError:
            pass
        else:
            raise AssertionError(f"应拒绝路径字符：{bad}")
    assert len(normalize_rule_refs([f"R{i}" for i in range(30)])) == 12
    ok("单值 / 列表 / 分隔符 / 去后缀 / 去重 / 上限 / 路径字符")


def test_user_profiles(tmp: Path):
    print("— 2. 用户列表多选与旧数据兼容 —")
    up = UserProfiles(tmp / "users.yaml")
    row = up.add({"nickname": "甲", "rule": ["回复A", "回复B"], "note": ""})
    assert row["rules"] == ["回复A", "回复B"] and row["rule"] == "回复A"
    assert up.list()[0]["rules"] == ["回复A", "回复B"]
    raw = yaml.safe_load((tmp / "users.yaml").read_text(encoding="utf-8"))
    assert raw["users"][0]["rules"] == ["回复A", "回复B"]
    ok("落盘写 rules 列表 + rule 兼容镜像")

    b = up.update(row["id"], {"nickname": "甲", "rules": "回复B, 回复A"})
    assert b["rules"] == ["回复B", "回复A"] and b["rule"] == "回复B"
    c = up.update(row["id"], {"nickname": "甲", "rules": []})
    assert c["rules"] == [] and c["rule"] == ""
    assert up.list()[0]["rules"] == []
    ok("改顺序 / 清空都生效，rules 优先于旧 rule 字段")

    legacy = tmp / "legacy_users.yaml"
    legacy.write_text(yaml.safe_dump({"users": [
        {"id": "x", "nickname": "旧", "robot": "", "soul": "", "user": "",
         "rule": "旧单篇", "note": ""}]}, allow_unicode=True), encoding="utf-8")
    old = UserProfiles(legacy).list()[0]
    assert old["rule"] == "旧单篇" and old["rules"] == ["旧单篇"]
    ok("v1.2 旧 YAML（只有 rule 字符串）自动派生 rules")


def test_group_profiles(tmp: Path):
    print("— 3. 群消息列表：回复规则 + 触发规则都多选 —")
    gp = GroupProfiles(tmp / "groups.yaml")
    g = gp.add({"group_name": "3B", "rules": ["回复A", "回复B"],
                "rule_triggers": ["触发甲", "触发乙"],
                "reply_probability": 50, "accept_all": False,
                "at_reply": True, "rule_reply": True,
                "rule_ignore_probability": True})
    assert g["rules"] == ["回复A", "回复B"] and g["rule"] == "回复A"
    assert g["rule_triggers"] == ["触发甲", "触发乙"]
    assert g["rule_trigger"] == "触发甲"
    back = gp.resolve("3B")
    assert back["rules"] == ["回复A", "回复B"]
    assert back["rule_triggers"] == ["触发甲", "触发乙"]
    ok("写入 / 读回两份列表与两份镜像一致")

    g2 = gp.update(g["id"], {"group_name": "3B",
                             "rules": ["回复B"],
                             "rule_triggers": []})
    assert g2["rules"] == ["回复B"] and g2["rule_triggers"] == []
    assert g2["rule_trigger"] == ""
    ok("清空触发规则不会残留旧镜像")

    legacy = tmp / "legacy_groups.yaml"
    legacy.write_text(yaml.safe_dump({"groups": [
        {"id": "y", "group_name": "旧群", "robot": "", "soul": "", "user": "",
         "rule": "旧回复", "rule_trigger": "旧触发", "note": "",
         "reply_probability": 100}]}, allow_unicode=True), encoding="utf-8")
    old = GroupProfiles(legacy).list()[0]
    assert old["rules"] == ["旧回复"] and old["rule_triggers"] == ["旧触发"]
    ok("v1.2 旧 YAML（两个单值字段）自动派生")

    try:
        gp.add({"group_name": "坏群", "rule_triggers": ["../evil"]})
    except Exception:
        ok("非法触发文档名被拒")
    else:
        raise AssertionError("含路径字符的触发文档名应被拒绝")
    return gp


def test_route_and_prompt(gp):
    print("— 4. 路由解析 + 多篇 prompt 注入 —")
    docs = FakeDocs(DOCS)
    router = Router(groups=gp, robots=FakeRobots(), docs=docs)
    route = router.resolve("", "3B", chat_type="group")
    assert route.rules == ["回复B"], route.rules
    assert route.rule == "回复B"
    assert route.rule_triggers == [], "上一步已清空触发规则"
    assert route.as_dict()["rules"] == ["回复B"]
    assert "rule_triggers" in route.as_dict()
    ok("Route.resolve 派生 rules / rule_triggers，as_dict 输出两个列表")

    builder = PromptBuilder(docs=docs)
    single = builder.build_system(rule="回复A")
    assert "# 回复规则（Rule：回复A）" in single
    assert "多篇" not in single
    multi = builder.build_system(rule=["回复A", "回复B"])
    assert "多篇，需同时满足" in multi
    assert "# 回复规则（Rule：回复A）" in multi
    assert "# 回复规则（Rule：回复B）" in multi
    assert multi.index("规则甲") < multi.index("规则乙")
    assert multi.count("## 优先级（必须遵守）") == 1
    msgs = builder.build_messages(history=[], current="hi", memory_messages=[],
                                  rule=["回复A", "回复B"])
    assert "规则甲" in msgs[0]["content"] and "规则乙" in msgs[0]["content"]
    ok("单篇形态不变；多篇按选择顺序拼接、冲突提示与优先级只出现一次")

    r2 = Route(chat_type="group", name="x", rules=["回复A", "回复B"])
    fixed = router.fixed_rules(r2)
    assert len(fixed) == 2, fixed
    assert router.fixed_reply(r2, "甲暗号") == "甲应答"
    assert router.fixed_reply(r2, "乙暗号") == "乙应答"
    ok("## 固定回复 跨多篇合并，先出现的规则优先")


def _make_gp_with_triggers(tmp: Path):
    gp = GroupProfiles(tmp / "trigger_groups.yaml")
    gp.add({"group_name": "3B", "rules": ["回复A"],
            "rule_triggers": ["触发甲", "触发乙"],
            "reply_probability": 50, "accept_all": False,
            "at_reply": True, "rule_reply": True,
            "rule_ignore_probability": True})
    return gp


def test_decide_merge(tmp: Path):
    print("— 5. 判定链：多篇触发词合并 —")
    gp = _make_gp_with_triggers(tmp)
    docs = FakeDocs(DOCS)
    router = Router(groups=gp, robots=FakeRobots(), docs=docs)
    route = router.resolve("", "3B", chat_type="group")
    assert route.rule_triggers == ["触发甲", "触发乙"]

    class R51:
        @staticmethod
        def randint(a, b):
            return 51          # 50% 概率下必不过，逼出 Rule 100% 通道

    d = router.decide(route, "冷死了", rng=R51)
    assert d["reply"] is True and d["rule_triggered"] is True
    assert set(d["rule_keywords"]) == {"Test", "草", "冷死了"}
    assert len(d["rule_keywords"]) == 3, "跨篇重复词「草」应去重"
    assert "触发甲、触发乙" in d["reason"]
    assert docs.calls == ["rule:触发甲", "rule:触发乙"], docs.calls
    ok("第二篇的词也能 100% 开门；词表去重；日志显示全部文档名")

    d2 = router.decide(route, "随便聊聊", rng=R51)
    assert d2["reply"] is False and "未满足基本触发条件" in d2["reason"]
    ok("不含触发词、没 @、关掉接收所有 → 门禁丢弃")

    empty = Router(groups=gp, robots=FakeRobots(),
                   docs=FakeDocs({"触发甲": ([], ""), "触发乙": ([], "")}))
    de = empty.decide(empty.resolve("", "3B", chat_type="group"), "Test", rng=R51)
    assert de["reply"] is False and "未配置触发词" in de["reason"]
    missing = Router(groups=gp, robots=FakeRobots(), docs=FakeDocs({}))
    dm = missing.decide(missing.resolve("", "3B", chat_type="group"), "Test", rng=R51)
    assert dm["reply"] is False and "未读到" in dm["reason"]
    ok("读到但都没词 → 未配置触发词；全部读不到 → 未读到（诊断语义不变）")
    return gp


def test_console_decide_api(tmp: Path, gp):
    print("— 6. 控制台试算 API 合并多篇 —")
    from starlette.requests import Request
    from app.console import app as console_app

    docs = FakeDocs(DOCS)
    old_groups = console_app.groups
    old_get_docs = console_app.get_entity_docs
    console_app.groups = gp
    console_app.get_entity_docs = lambda: docs

    async def call(payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        req = Request({"type": "http", "method": "POST", "path": "/",
                       "headers": []}, receive)
        return await console_app.decide_chat_group(req)

    try:
        res = asyncio.run(call({"group_name": "3B", "content": "冷死了"}))
        assert not isinstance(res, dict) or "error" not in res, res
        assert res["rule_triggers"] == ["触发甲", "触发乙"], res
        assert set(res["rule_keywords"]) == {"Test", "草", "冷死了"}
        assert len(res["rule_docs"]) == 2
        assert all(x["found"] for x in res["rule_docs"])
        assert res["decision"]["reply"] is True
        assert res["decision"]["rule_triggered"] is True
        assert "触发甲、触发乙" in res["rule_trigger"]
        ok("试算返回 rule_triggers / rule_docs 明细，判定为必定回复")

        rp = res["reply_preview"]
        assert rp["source"] == "model", rp
        assert rp["will_reply"] is True and rp["overridden"] is False
        assert rp["rules"] == ["回复A"] and rp["fixed_rule_count"] == 1
        ok("试算附带回复结果：未命中固定回复 → 标注由模型生成、不调模型")

        # 不含任何触发词：判定链说「忽略」，但回复规则里配了 `甲暗号 => 甲应答`，
        # 真实链路会绕过门禁与概率直接回，回复结果必须是「将回复」并给出原文。
        res2 = asyncio.run(call({"group_name": "3B", "content": "甲暗号"}))
        rp2 = res2["reply_preview"]
        assert res2["decision"]["reply"] is False
        assert rp2["source"] == "fixed" and rp2["text"] == "甲应答"
        assert rp2["trigger"] == "甲暗号" and rp2["rule"] == "回复A"
        assert rp2["will_reply"] is True and rp2["overridden"] is True
        # 适配器把群消息拼成「昵称：正文」时，也要能逐条命中固定回复
        res3 = asyncio.run(call({"group_name": "3B", "content": "张三：甲暗号"}))
        assert res3["reply_preview"]["text"] == "甲应答"
        assert docs.calls.count("rule:回复A") == 3, docs.calls
        ok("命中固定回复显示原文；门禁说忽略时标 overridden；昵称前缀与只读一次盘")
    finally:
        console_app.groups = old_groups
        console_app.get_entity_docs = old_get_docs


def test_console_frontend():
    print("— 7. 前端控件静态检查 —")
    src = (ROOT / "app" / "console" / "app.py").read_text(encoding="utf-8")
    for el in ('id="f-cu-rules"', 'id="f-cg-rules"',
               'id="f-cg-rule-triggers"'):
        assert el in src, f"缺少多选控件：{el}"
    for stale in ("fillRefSelect('f-cg-rule'", "fillRefSelect('f-cg-rule-trigger'",
                  "$('#f-cg-rule')", "$('#f-cg-rule-trigger')",
                  "fillRefSelect('f-cu-rule'"):
        assert stale not in src, f"仍残留单选引用：{stale}"
    assert "rules:readRefMulti('f-cg-rules')" in src
    assert "rule_triggers:readRefMulti('f-cg-rule-triggers')" in src
    assert "rules:readRefMulti('f-cu-rules')" in src
    # 回复结果卡片：后端字段 + 前端渲染 + 按需模型预览
    for el in ('"reply_preview": reply_preview', 'function replyResultCard(',
               'function generateGroupReply(', 'id="cg-reply-gen"',
               'id="cg-reply-body"', '<div class="reply-card',
               "'cg-reply-gen') generateGroupReply()"):
        assert el in src, f"缺少回复结果相关实现：{el}"
    ids = re.findall(r'\bid="([^"]+)"', src)
    dup = [i for i, c in __import__("collections").Counter(ids).items() if c > 1]
    assert not dup, f"重复 id：{dup}"
    ok("三处多选控件齐全、回复结果卡片与预览按钮齐全、id 无重复")


def main():
    test_normalize()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_user_profiles(tmp)
        gp = test_group_profiles(tmp)
        test_route_and_prompt(gp)
        gp2 = test_decide_merge(tmp)
        test_console_decide_api(tmp, gp2)
    test_console_frontend()
    print(f"\n多选 Rule 全部通过 ✅（{PASS} 项）")


if __name__ == "__main__":
    main()
