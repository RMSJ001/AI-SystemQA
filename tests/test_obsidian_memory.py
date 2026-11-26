"""记忆层端到端测试（用内存版假 MCP，无需真实 Obsidian / 无需密钥）。

覆盖：核心记忆笔记化 -> top-k 检索 -> 30 行触发总结 -> LLM 打分 -> 清空流水
      -> 50 条淘汰 -> MOC 索引 -> 旧平台数据迁移 -> 引擎主链路 / 「/总结」
      -> 目录分层 -> Soul/Users 维度聚合 -> Soul/Users 文档 CRUD 与机器人绑定
      -> Rule 回复规则文档库（vault 根级 Rule/）-> 用户列表绑定表 CRUD
      -> 群消息列表绑定表 CRUD + Rule 文档触发词 + 旧平台群聊回复概率判定链
      -> 机器人列表 CRUD（机器人名字 / 应用程序 / Soul）与机器人候选合并。
"""
import asyncio
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_config, load_config

load_config()

from app.bot.engine import ChatEngine
from app.memory.core_memory import CoreMemory, NOTE_RE
from app.memory.manager import MemoryManager
from app.memory.temp_memory import TempMemory


class FakeMCP:
    """模拟 Obsidian Local REST API 的 vault_list/read/write/delete 语义。"""

    def __init__(self):
        self.files: dict[str, str] = {}
        self.memory_root = "3B-Memory"
        self.permanent_root = "3B-Memory/Permanent memory"
        self.temporary_root = "3B-Memory/Temporary memory"
        self.soul_root = "3B-Memory/Soul"
        self.users_root = "3B-Memory/Users"
        self.rule_root = "Rule"          # vault 根级目录，不在 3B-Memory 下
        self.vault = "WechatBot-KB"
        self.writes = 0
        self.deletes = 0

    def verify_vault(self):
        return {"ok": True, "reason": "fake ok", "vault": self.vault}

    def vault_list(self, path: str = ""):
        prefix = path.strip("/")
        base = prefix + "/" if prefix else ""
        entries = set()
        for f in self.files:
            if not f.startswith(base):
                continue
            rest = f[len(base):]
            if not rest:
                continue
            entries.add(rest.split("/")[0] + "/" if "/" in rest else rest)
        return {"files": sorted(entries)}

    def vault_read(self, path: str, as_text: bool = True):
        """模拟真实 Local REST API：返回 {content, frontmatter, ...} 结构。"""
        import yaml
        content = self.files.get(path, "")
        meta = {}
        if content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) >= 3:
                try:
                    meta = yaml.safe_load(parts[1]) or {}
                except yaml.YAMLError:
                    meta = {}
        d = {"content": content, "frontmatter": meta, "path": path}
        return content if as_text else d

    def vault_write(self, path: str, content: str):
        self.writes += 1
        self.files[path] = content
        return {"ok": True}

    def vault_delete(self, path: str):
        self.deletes += 1
        self.files.pop(path, None)
        return {"ok": True}


def build(tmp: Path):
    fake = FakeMCP()
    core = CoreMemory(mcp=fake)
    assert core.root() == "3B-Memory/Permanent memory", f"核心记忆根异常: {core.root()}"
    temp = TempMemory(base_dir=str(tmp / "temp"))
    mgr = MemoryManager(core=core, temp=temp, mcp=fake)
    return fake, core, temp, mgr


async def main():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        fake, core, temp, mgr = build(tmp)

        # 1) 核心记忆写入 = 一篇笔记 + frontmatter
        r = core.add("张三", "default", "用户喜欢用 Obsidian 管理知识，偏好简洁中文回复", 5)
        path = r["path"]
        assert path in fake.files, "笔记未写入 vault"
        note = fake.files[path]
        assert note.startswith("---\n") and "importance: 5" in note, f"frontmatter 异常: {note[:120]}"
        assert "user: 张三" in note, "中文用户应放 frontmatter 而非文件名"
        assert NOTE_RE.match(path.split("/")[-1]), f"文件名不符合稳定 ASCII 规范: {path}"
        assert not re.search(r"[\u4e00-\u9fff]", path), "文件名不应含中文"
        print("✓ 1. 核心记忆 = 一篇 .md 笔记（frontmatter 含重要度/用户，文件名纯 ASCII）")

        # 2) 读回
        items = core.list("张三")
        assert len(items) == 1 and items[0]["importance"] == 5
        assert "Obsidian" in items[0]["summary"]
        print("✓ 2. vault_list + vault_read 正确读回记忆")

        # 3) top-k 相关性检索（替代全量注入）
        for i, txt in enumerate([
            "用户在讨论股票止损策略与仓位管理",
            "用户提到天气和午饭吃了什么",
            "关于 Obsidian 双链与知识库同步的问题",
        ]):
            core.add("张三", "default", txt, 3)
        hits = core.retrieve("张三", "default", "Obsidian 知识库 双链", k=2)
        assert len(hits) == 2, f"top-k 返回 {len(hits)} 条"
        assert any("双链" in h["summary"] for h in hits), "相关记忆未被排到前面"
        print("✓ 3. top-k 检索按相关性取前 2 条（旧平台是全量注入）")

        # 4) 临时记忆 30 行触发 + 总结 + 打分 + 清空流水
        for i in range(29):
            temp.append("s1", "default", "user", f"消息{i}")
        assert not temp.should_summarize("s1")
        temp.append("s1", "default", "user", "第30条消息")
        assert temp.should_summarize("s1"), "30 行阈值未触发"
        before = len(core.list("s1"))
        res = await mgr.summarize("s1", force=False, provider="mock")
        assert res["ok"] and res["lines"] == 30, f"总结失败: {res}"
        assert 1 <= res["importance"] <= 5, "重要度必须在 1-5"
        assert temp.count("s1") == 0, "总结后临时流水未 truncate 清空"
        assert len(core.list("s1")) == before + 1, "核心记忆未增加"
        print(f"✓ 4. 30 行触发总结 -> 重要度 {res['importance']} -> 写入 vault -> 清空流水")

        # 5) /总结 手动命令（跳过条数检查）
        temp.append("s1", "default", "user", "只有一条")
        r2 = await mgr.summarize("s1", force=True, provider="mock")
        assert r2["ok"] and r2["lines"] == 1
        print("✓ 5. 「/总结」强制触发（跳过 30 行检查），与旧平台一致")

        # 6) 50 条上限 + 0.6×重要度 − 0.4×小时数 淘汰（add 内逐条淘汰）
        fake2 = FakeMCP()
        c2 = CoreMemory(mcp=fake2)
        for i in range(55):
            c2.add("bulk", "default", f"第{i}条记忆内容", 1 if i < 5 else 5)
        assert fake2.deletes == 5, f"累计应淘汰 5 条，实际 {fake2.deletes}"
        remaining = c2.list("bulk")
        assert len(remaining) == 50, f"应保留 50 条，实际 {len(remaining)}"
        assert not any(x["importance"] == 1 for x in remaining), "低重要度条目应优先被淘汰"
        assert c2.evict("bulk")["removed"] == 0, "已在上限内时不应再淘汰"
        print("✓ 6. 55 条 -> 累计淘汰 5 条低重要度，稳定保留 50 条（0.6×重要度−0.4×小时数）")

        # 7) MOC 索引
        idx = c2.rebuild_index()
        assert idx["notes"] == 50 and fake2.files[idx["path"]].startswith("---")
        assert "[[ " not in fake2.files[idx["path"]]
        assert "[[" in fake2.files[idx["path"]], "MOC 应含双链"
        print(f"✓ 7. MOC 索引生成：{idx['scopes']} 个维度 / {idx['notes']} 条双链")

        # 8) 引擎主链路（mock 模型，无密钥）
        fake3 = FakeMCP()
        c3 = CoreMemory(mcp=fake3)
        t3 = TempMemory(base_dir=str(tmp / "t3"))
        m3 = MemoryManager(core=c3, temp=t3, mcp=fake3)
        eng = ChatEngine(manager_instance=m3)
        # 显式指定 mock：settings.yaml 的 active 可能已切到真实供应商，
        # 不能让“不依赖网络”的测试被外部 API 结果左右。
        reply = await eng.chat("s3", "你好，测试主链路", provider="mock")
        assert reply and "你好" in reply, f"回复异常: {reply}"
        assert t3.count("s3") == 2, "每轮对话应留 2 行临时流水（user + assistant）"
        sreply = await eng.chat("s3", "/总结", provider="mock")
        assert "记忆总结完成" in sreply, f"/总结 命令异常: {sreply}"
        assert len(c3.list("s3")) == 1, "/总结 应生成一条核心记忆"
        print("✓ 8. 引擎主链路通过；对话留临时流水；「/总结」命令可用")

        # 9) 检索注入格式（旧平台 ## 记忆片段 / **重要度** / **摘要**）
        from app.memory.summarizer import format_memories_for_prompt
        fmt = format_memories_for_prompt(c3.list("s3"))
        assert "## 记忆片段 [" in fmt and "**重要度**:" in fmt and "**摘要**:" in fmt
        print("✓ 9. 注入 prompt 格式与旧平台 format_json_memories_for_prompt 一致")

        # 10) 旧平台 CoreMemory/*.json 迁移
        old = tmp / "old" / "CoreMemory"
        old.mkdir(parents=True)
        (tmp / "old" / "prompts").mkdir(parents=True)
        (tmp / "old" / "prompts" / "test_1to2.md").write_text("# 人格", encoding="utf-8")
        import json
        # 复刻旧平台真实文件名 {用户}_{人格}_core_memory.json，人格名带下划线
        (old / "3B_test_1to2_core_memory.json").write_text(
            json.dumps([{"timestamp": "2026-11-06 Friday 15:29",
                         "summary": "旧平台的一条真实记忆", "importance": 3}],
                       ensure_ascii=False), encoding="utf-8")
        mig = m3.migrate_old_platform(str(tmp / "old"))
        assert mig["imported"] == 1, f"迁移失败: {mig}"
        items = c3.list("3B", "test_1to2")
        assert len(items) == 1, "用户维度应为 3B / 人格 test_1to2（rsplit 会错拆成 3B_test）"
        assert items[0]["persona"] == "test_1to2", f"人格维度错误: {items[0]['persona']}"
        assert items[0]["created"].startswith("2026-11-06T15:29"), "原始时间戳应保留"
        print("✓ 10. 旧平台 CoreMemory/*.json 一键导入（用户×人格精确切分 + 保留原始时间戳）")

        # 11) 目录分层：核心记忆 -> Permanent memory，临时记忆 -> Temporary memory
        assert path.startswith("3B-Memory/Permanent memory/"), f"核心记忆未落到 Permanent memory: {path}"
        cfg = get_config()
        ob = cfg.setdefault("obsidian", {})
        old_vp, old_in = ob.get("vault_path"), cfg["memory"].get("temp_in_vault")
        fake_vault = tmp / "fakevault"
        fake_vault.mkdir()
        ob["vault_path"] = str(fake_vault)
        cfg["memory"]["temp_in_vault"] = True
        try:
            tv = TempMemory()
            assert tv.source == "vault", f"临时记忆来源异常: {tv.source}"
            assert tv.vault_rel == "3B-Memory/Temporary memory"
            assert tv.dir == fake_vault / "3B-Memory" / "Temporary memory"
            tv.append("u1", "default", "user", "一条流水")
            assert tv.count("u1") == 1 and tv.path("u1").suffix == ".md"
            assert tv.scopes()[0]["user"] == "u1", "base64 可逆维度反解失败"
        finally:
            ob["vault_path"] = old_vp
            cfg["memory"]["temp_in_vault"] = old_in
        print("✓ 11. 目录分层：Permanent memory（MCP 笔记）/ Temporary memory（本地 .md 流水）")

        # 12) Soul / Users 维度聚合（真实 frontmatter，不编造）
        ent = mgr.entities()
        assert ent["paths"]["permanent"] == "3B-Memory/Permanent memory"
        assert any(u["name"] == "张三" for u in ent["users"]), f"Users 聚合异常: {ent['users']}"
        assert any(s["name"] == "default" for s in ent["souls"]), f"Soul 聚合异常: {ent['souls']}"
        assert ent["core_notes"] >= 4, f"核心笔记数异常: {ent['core_notes']}"
        print(f"✓ 12. Soul / Users 聚合：{len(ent['souls'])} 个人格 · {len(ent['users'])} 个用户 · {ent['core_notes']} 篇笔记")

        # 13) Soul / Users 文档库：真源目录的 MD 文件 CRUD + 机器人绑定
        from app.memory.entity_docs import EntityDocs, EntityDocError
        fake4 = FakeMCP()
        fake4.soul_root = "3B-Memory/Soul"
        fake4.users_root = "3B-Memory/Users"
        docs = EntityDocs(mcp=fake4)
        assert docs.roots() == {"soul": "3B-Memory/Soul", "users": "3B-Memory/Users",
                               "rule": "Rule"}, docs.roots()
        p1 = docs.create("soul", "温柔助手", "# 角色设定\n你是一个温柔的助手。",
                         "耐心细致", ["bot-a", "bot-b"])["path"]
        assert p1 == "3B-Memory/Soul/温柔助手.md", f"真源目录错误: {p1}"
        note = fake4.files[p1]
        assert note.startswith("---\n") and "bots: [bot-a, bot-b]" in note, note[:160]
        assert "name: 温柔助手" in note, "中文名称应在 frontmatter / 文件名里"
        docs.create("soul", "全局人格", "对所有机器人可见", "", [])
        docs.create("users", "3B", "# 用户画像\n偏好简洁中文", "", ["bot-a"])
        assert docs.get("users", "3B")["body"] == "# 用户画像\n偏好简洁中文"
        assert [x["name"] for x in docs.list("soul", bot="bot-a")] == ["全局人格", "温柔助手"]
        assert [x["name"] for x in docs.list("soul", bot="bot-c")] == ["全局人格"]
        assert [x["name"] for x in docs.list("soul", bot="global")] == ["全局人格"]
        assert len(docs.for_bot("soul", "bot-a")) == 2, "绑定 bot 的 + 全局通用都应可见"
        ids = [x["id"] for x in docs.robots()]
        assert "default" in ids and "bot-a" in ids and "bot-b" in ids, f"机器人候选异常: {ids}"
        print("✓ 13. Soul/Users 文档写入真源目录（中文文件名 + flow frontmatter），bots 正确隔离各机器人")

        # 14) 编辑 / 改名 / 保留自定义字段 / 重名与非法名拒绝 / 删除 / 机器人候选
        fake4.files[p1] = fake4.files[p1].replace("{type: soul", "{custom_field: keep-me, type: soul")
        created_before = docs.get("soul", "温柔助手")["created"]
        r = docs.update("soul", "温柔助手", new_name="冷静顾问", description="改了描述", bots=[])
        assert r["renamed"] and p1 not in fake4.files, "改名应删除旧文件"
        got = docs.get("soul", "冷静顾问")
        assert got["created"] == created_before, "改名应保留 created 时间戳"
        assert got["meta"].get("custom_field") == "keep-me", "手工添加的 frontmatter 字段应保留"
        assert got["description"] == "改了描述" and got["bots"] == [], "编辑未生效"
        for bad in [lambda: docs.create("soul", "全局人格", "重复"),
                    lambda: docs.create("users", "../越界", "坏名字"),
                    lambda: docs.delete("users", "不存在")]:
            try:
                bad()
                raise AssertionError("非法操作应被拒绝")
            except EntityDocError:
                pass
        docs.delete("users", "3B")
        assert docs.list("users") == []
        st = mgr.status()
        assert st["paths"]["soul"] == "3B-Memory/Soul" and st["paths"]["users"] == "3B-Memory/Users"
        assert st["paths"]["rule"] == "Rule", f"Rule 真源目录异常: {st['paths']['rule']}"
        print("✓ 14. 编辑/改名/删除/校验全部通过；机器人候选 = 预设 default ∪ 文档 bots（bot-a / bot-b）")

        # 15) Rule 文档库：vault 根级 Rule/（与 3B-Memory 平级），复用同一套 CRUD 与 bots 绑定
        from app.memory.entity_docs import EntityDocs
        fake5 = FakeMCP()
        d5 = EntityDocs(mcp=fake5)
        assert d5.root("rule") == "Rule" and d5.root("soul") == "3B-Memory/Soul", d5.roots()
        rp = d5.create("rule", "客服话术规范", "# 回复规则\n- 不承诺退款\n- 用简体中文",
                       "限定话术", ["bot-a"])["path"]
        assert rp == "Rule/客服话术规范.md", f"Rule 真源目录错误: {rp}"
        assert "type: rule" in fake5.files[rp], fake5.files[rp][:160]
        assert [x["name"] for x in d5.list("rule", bot="bot-a")] == ["客服话术规范"]
        assert [x["name"] for x in d5.list("rule", bot="bot-c")] == []
        assert d5.update("rule", "客服话术规范", new_name="售后话术", bots=[])["renamed"]
        assert "Rule/客服话术规范.md" not in fake5.files
        assert d5.get("rule", "售后话术")["body"].startswith("# 回复规则")
        assert d5.names("rule") == ["售后话术"], d5.names("rule")
        print("✓ 15. Rule 写入 vault 根级 Rule/（中文名 + flow frontmatter），筛选/改名/正文读回正确")

        # 16) 用户列表：昵称 -> Soul/User/Rule/备注，候选来自真源文档名，不编造
        from app.bot.user_profiles import UserProfileError, UserProfiles
        up = UserProfiles(path=tmp / "chat_users.yaml")
        assert up.list() == []
        a = up.add({"nickname": "张三", "soul": "全局人格", "user": "3B",
                    "rule": "售后话术", "note": "VIP 客户"})
        b = up.add({"nickname": "李四", "rule": "", "note": ""})
        assert len(up.list()) == 2 and a["id"] != b["id"]
        opts = {"soul": d5.names("soul"), "user": d5.names("users"), "rule": d5.names("rule")}
        assert opts["rule"] == ["售后话术"] and opts["soul"] == [], opts
        assert up.resolve("张三")["rule"] == "售后话术"
        up.update(a["id"], {"nickname": "张三丰", "soul": "", "user": "3B",
                            "rule": "售后话术", "note": "改名了"})
        assert up.resolve("张三") is None and up.resolve("张三丰")["note"] == "改名了"
        try:
            up.add({"nickname": "李四"})
            raise AssertionError("重名应被拒绝")
        except UserProfileError:
            pass
        up.delete(b["id"])
        assert [x["nickname"] for x in up.list()] == ["张三丰"]
        print("✓ 16. 用户列表 CRUD + 下拉候选来自真源文档名；重名拒绝、改名按 id 定位、删除只删绑定")

        # 17) 群消息列表：群名称 -> Soul/User/Rule + 按群策略（触发条件引用 Rule 文档）
        import yaml
        from app.bot.group_profiles import GroupProfileError, GroupProfiles
        gp = GroupProfiles(path=tmp / "chat_groups.yaml")
        assert gp.list() == []
        assert gp.defaults()["reply_probability"] == 100
        assert gp.defaults()["rule_ignore_probability"] is True
        assert gp.defaults()["rule_trigger"] == ""
        g1 = gp.add({"group_name": "产品交流群", "rule": "售后话术", "note": "内部群",
                     "reply_probability": 30, "rule_reply": True,
                     "rule_trigger": "客服话术规范.md"})
        assert g1["reply_probability"] == 30 and g1["rule_trigger"] == "客服话术规范", g1
        assert g1["accept_all"] is False and g1["at_reply"] is False
        assert g1["rule_ignore_probability"] is True and g1["rule_reply"] is True
        assert "keywords" not in g1 and "keyword_reply" not in g1
        assert gp.resolve("产品交流群")["rule"] == "售后话术"
        try:
            gp.add({"group_name": "产品交流群"})
            raise AssertionError("群名重名应被拒绝")
        except GroupProfileError:
            pass
        for bad in ({"group_name": "非法概率群", "reply_probability": "abc"},
                    {"group_name": "坏规则名", "rule_trigger": "../Soul/越界"}):
            try:
                gp.add(bad)
                raise AssertionError(f"非法参数应被拒绝：{bad}")
            except GroupProfileError:
                pass
        g2 = gp.add({"group_name": "运维群", "reply_probability": 999})
        assert g2["reply_probability"] == 100, "超出 100 应夹逼到 100"
        gp.update(g1["id"], {"group_name": "产品交流群2号", "rule": "售后话术",
                             "reply_probability": -5, "rule_trigger": "夜间规则"})
        r = gp.resolve("产品交流群2号")
        assert r["reply_probability"] == 0 and r["rule_trigger"] == "夜间规则"
        assert gp.resolve("产品交流群") is None
        gp.delete(g2["id"])
        assert [x["group_name"] for x in gp.list()] == ["产品交流群2号"]
        # 旧版字段（keyword_* / keywords）仍可加载，但手填关键词被丢弃
        legacy = tmp / "chat_groups_legacy.yaml"
        legacy.write_text(yaml.safe_dump({"groups": [{
            "id": "legacy1", "group_name": "旧数据群", "soul": "", "user": "",
            "rule": "", "note": "", "reply_probability": 40,
            "keyword_ignore_probability": False, "keyword_reply": False,
            "keywords": ["你好"]}]}, allow_unicode=True), encoding="utf-8")
        old = GroupProfiles(path=legacy).list()[0]
        assert old["rule_ignore_probability"] is False and old["rule_reply"] is False
        assert old["rule_trigger"] == "" and "keywords" not in old
        print("✓ 17. 群消息列表 CRUD（群名唯一 / 按 id 改名 / 概率夹逼 / 触发 Rule 校验 / 旧字段兼容）")

        # 18) Rule 文档触发词 + 照搬旧平台的群聊回复概率判定链
        from app.bot.group_reply import (GroupReplyError, decide_reply, parse_keywords,
                                         parse_probability, parse_rule_triggers, strip_at)
        from app.memory.entity_docs import EntityDocs

        class FakeRandom:
            def __init__(self, n): self.n = n
            def randint(self, a, b):
                assert (a, b) == (1, 100), "旧平台掷骰区间必须是 1..100"
                return self.n

        rfake = FakeMCP()
        red = EntityDocs(mcp=rfake)
        red.create("rule", "客服话术规范", body="## 触发词\n\n你好\n报价\n\n## 语气\n友好",
                   description="客服规则")
        doc = red.get("rule", "客服话术规范")
        assert parse_rule_triggers(doc) == ["你好", "报价"], "正文 ## 触发词 段应能解析"
        assert parse_rule_triggers(None) == []
        assert parse_rule_triggers({"meta": {}, "body": "普通正文"}) == []
        red.update("rule", "客服话术规范", keywords="你好, 报价, 咨询")
        doc = red.get("rule", "客服话术规范")
        assert doc["keywords"] == ["你好", "报价", "咨询"]
        assert parse_rule_triggers(doc) == ["你好", "报价", "咨询"], "frontmatter 应优先"
        assert red.list("rule")[0]["keywords"] == ["你好", "报价", "咨询"]

        base = {"reply_probability": 100, "rule_ignore_probability": True,
                "accept_all": False, "at_reply": False, "rule_reply": True,
                "rule_trigger": "", "rule_keywords": []}
        # ① 无基本触发条件 -> 直接忽略，概率不参与
        d = decide_reply(base, "随便聊聊", rng=FakeRandom(1))
        assert not d["reply"] and not d["basic_trigger_met"] and d["roll"] is None, d
        assert d["trigger"] == "无"
        # ② 规则触发 + 忽略概率 -> 必定回复（p=0 也回复）
        rule = dict(base, reply_probability=0, rule_trigger="客服话术规范",
                    rule_keywords=["你好", "报价"])
        d = decide_reply(rule, "你好 在吗", rng=FakeRandom(1))
        assert d["reply"] and d["bypass_probability"] and d["roll"] is None, d
        assert d["rule_triggered"] and d["rule_keywords_hit"] == ["你好"] and d["trigger"] == "Rule 规则"
        # ③ 调用方（读 Rule 文档后）显式传入的触发词优先
        d = decide_reply(dict(rule, rule_keywords=["无关"]), "报价 多少",
                         rule_keywords=["报价"], rng=FakeRandom(1))
        assert d["reply"] and d["rule_keywords_hit"] == ["报价"], d
        # ④ 文档没配触发词 / 文档读不到 -> 规则不触发（fail-closed），且说明原因
        d = decide_reply(dict(base, rule_trigger="客服话术规范"), "你好", rng=FakeRandom(1))
        assert not d["reply"] and "未配置触发词" in d["reason"], d
        d = decide_reply(dict(base, rule_trigger="客服话术规范"), "你好",
                         rule_doc_found=False, rng=FakeRandom(1))
        assert not d["reply"] and "未读到" in d["reason"], d
        # ⑤ 关掉忽略开关 -> 走 random.randint(1,100) <= 概率
        rule["rule_ignore_probability"] = False
        rule["reply_probability"] = 30
        assert decide_reply(rule, "你好", rng=FakeRandom(25))["reply"] is True
        d = decide_reply(rule, "你好", rng=FakeRandom(31))
        assert d["reply"] is False and d["roll"] == 31 and "未通过回复概率" in d["reason"], d
        # ⑥ 关掉「Rule 规则触发回复」开关 -> 即使命中也不触发
        d = decide_reply(dict(rule, rule_reply=False), "你好", rng=FakeRandom(1))
        assert not d["reply"] and not d["rule_triggered"], d
        # ⑦ 接收所有消息模式；p=0 恒忽略、p=100 恒回复
        allrow = dict(base, accept_all=True, reply_probability=0)
        assert decide_reply(allrow, "随便", rng=FakeRandom(1))["reply"] is False
        allrow["reply_probability"] = 100
        assert decide_reply(allrow, "随便", rng=FakeRandom(100))["reply"] is True
        # ⑧ @ 的三种写法 + accept_all 下 @ 仍然始终检测（v1.1 起 @ 判定写死 100%）
        at = dict(base, at_reply=True)
        d = decide_reply(at, "@小助手 帮我看下", robot_name="小助手", rng=FakeRandom(1))
        assert d["at_triggered"] and d["content"] == "帮我看下" and d["reply"], d
        d = decide_reply(at, "@小助手\u2005你好", robot_name="小助手", rng=FakeRandom(1))
        assert d["at_triggered"] and d["content"] == "你好", d
        d = decide_reply(at, "@小助手", robot_name="小助手", rng=FakeRandom(1))
        assert d["at_triggered"] and d["content"] == "" and d["reply"], d
        assert strip_at("普通消息", "小助手") == ("普通消息", False)
        allat = dict(base, accept_all=True, at_reply=True)
        d = decide_reply(allat, "@小助手 你好", robot_name="小助手", rng=FakeRandom(1))
        assert d["at_triggered"] and d["reply"] and d["bypass_probability"], d
        assert d["content"] == "你好"
        # ⑨ 参数归一化（修掉旧平台不夹逼 / 静默改值的边界）
        assert parse_probability(999) == 100 and parse_probability(-5) == 0
        assert parse_probability("abc") == 100 and parse_probability("") == 100
        assert parse_probability("45") == 45
        try:
            parse_probability("abc", strict=True)
            raise AssertionError("strict 模式非法值应抛错")
        except GroupReplyError:
            pass
        assert parse_keywords("你好，机器人 bot, 在吗") == ["你好", "机器人", "bot", "在吗"]
        assert parse_keywords([]) == []
        print("✓ 18. Rule 触发词解析 + 群聊回复概率判定链（基本触发 / 规则绕过 / 掷骰 / @ 三写法）")

        # 19) 机器人列表：机器人名字（微信昵称）-> 应用程序 / Soul
        from app.bot.robot_profiles import RobotProfileError, RobotProfiles
        rp = RobotProfiles(path=tmp / "chat_robots.yaml")
        assert rp.list() == []
        assert rp.defaults()["app"] == "wechat"
        assert rp.apps() == [{"id": "wechat", "name": "微信"}], "当前应用程序只做微信"
        r1 = rp.add({"name": "小助手", "soul": "温柔助手"})
        assert r1["app"] == "wechat" and r1["soul"] == "温柔助手" and r1["id"], r1
        assert rp.resolve("小助手")["soul"] == "温柔助手"
        try:
            rp.add({"name": "小助手"})
            raise AssertionError("机器人名字重名应被拒绝")
        except RobotProfileError:
            pass
        try:
            rp.add({"name": "非法应用", "app": "telegram"})
            raise AssertionError("未支持的应用程序应被拒绝")
        except RobotProfileError:
            pass
        r2 = rp.add({"name": "客服号B", "app": "wechat", "soul": ""})
        rp.update(r1["id"], {"name": "小助手2号", "app": "wechat", "soul": "冷静顾问"})
        assert rp.resolve("小助手2号")["soul"] == "冷静顾问"
        assert rp.resolve("小助手") is None
        assert [x["name"] for x in rp.list()] == ["小助手2号", "客服号B"]
        opts = rp.as_robot_options()
        assert opts[0]["source"] == "机器人列表" and opts[0]["adapter"] == "wechat", opts
        # 与文档侧候选合并：机器人列表优先，按 id 去重，保留 settings.yaml / 文档 bots 的历史项
        import app.console.app as console_app
        old_table = console_app.robot_profiles
        console_app.robot_profiles = rp
        try:
            merged = console_app._all_robot_options([
                {"id": opts[0]["id"], "name": "应被去重", "source": "settings.yaml"},
                {"id": "default", "name": "默认机器人（Web）", "source": "settings.yaml"},
            ])
            assert len(merged) == 3 and merged[0]["name"] == "小助手2号", merged
            assert [x["id"] for x in merged[1:]] == [opts[1]["id"], "default"], merged
        finally:
            console_app.robot_profiles = old_table
        rp.delete(r2["id"])
        assert len(rp.list()) == 1
        print("✓ 19. 机器人列表 CRUD（名字唯一 / 按 id 改名 / 应用程序白名单 / Soul 引用 / 候选合并去重）")

        # 20) 机器人列表：新增「默认习惯 User」字段（User = 机器人习惯，不是对端画像）
        from app.bot.robot_profiles import RobotProfiles as RP2
        rp3 = RP2(path=tmp / "chat_robots_v2.yaml")
        assert rp3.defaults()["user"] == "", rp3.defaults()
        rb = rp3.add({"name": "测试机器人", "app": "wechat",
                      "soul": "温柔助手", "user": "先复述要点再回答"})
        assert rb["user"] == "先复述要点再回答", rb
        assert rp3.by_id(rb["id"])["name"] == "测试机器人"
        assert rp3.as_robot_options()[0]["user"] == "先复述要点再回答"
        rp3.update(rb["id"], {"name": "测试机器人", "app": "wechat",
                              "soul": "温柔助手", "user": ""})
        assert rp3.by_id(rb["id"])["user"] == ""
        assert rp3.by_id(rb["id"])["id"] == rb["id"], "改名/改习惯不能换 id（记忆目录名要稳定）"
        print("✓ 20. 机器人列表新增默认习惯 User + by_id 稳定定位（id 即记忆目录名）")

        # 21) 用户 / 群列表：所属机器人 + (robot, name) 组合唯一键
        from app.bot.user_profiles import UserProfileError, UserProfiles
        from app.bot.group_profiles import GroupProfiles
        up2 = UserProfiles(path=tmp / "chat_users_v2.yaml")
        a1 = up2.add({"nickname": "张三", "robot": "bot-a", "soul": "S1"})
        a2 = up2.add({"nickname": "张三", "robot": "bot-b", "soul": "S2"})
        a3 = up2.add({"nickname": "张三", "soul": "全局设定"})   # 留空 = 全局通用
        assert len(up2.list()) == 3, "同一昵称应能给不同机器人各配一行"
        try:
            up2.add({"nickname": "张三", "robot": "bot-a"})
            raise AssertionError("同 (robot, 昵称) 重名应被拒绝")
        except UserProfileError:
            pass
        try:
            up2.add({"nickname": "非法", "robot": "../bad"})
            raise AssertionError("非法机器人 id 应被拒绝")
        except UserProfileError:
            pass
        assert up2.resolve("张三", "bot-a")["soul"] == "S1"
        assert up2.resolve("张三", "bot-b")["soul"] == "S2"
        assert up2.resolve("张三", "bot-c")["soul"] == "全局设定", "未登记机器人应回退全局行"
        assert up2.resolve("张三") is not None, "不带 robot 的旧调用仍可用"
        gp2 = GroupProfiles(path=tmp / "chat_groups_v2.yaml")
        g1 = gp2.add({"group_name": "产品群", "robot": "bot-a", "reply_probability": 30})
        gp2.add({"group_name": "产品群", "robot": "bot-b"})
        assert gp2.resolve("产品群", "bot-a")["reply_probability"] == 30
        assert gp2.resolve("产品群", "bot-c") is None, "没有全局行时不应误用别的机器人的配置"
        assert g1["robot"] == "bot-a"
        print("✓ 21. 用户/群列表「所属机器人」+ 组合唯一键 + resolve 专属优先/全局兜底")

        # 22) 核心记忆：机器人在 Permanent memory 下面分层，读时新旧双查
        from app.memory.core_memory import CoreMemory as CM2, bot_key
        fake2 = FakeMCP()
        c2 = CM2(mcp=fake2)
        BOT2 = "e83ead35545d"
        assert c2.root(BOT2) == "3B-Memory/Permanent memory/" + BOT2, c2.root(BOT2)
        assert bot_key(BOT2) == BOT2 and bot_key("") == ""
        try:
            c2.root("../escape")
            raise AssertionError("非法机器人目录名应被拒绝")
        except ValueError:
            pass
        c2.add("会话A", "Soul-1", "机器人A的专属记忆", 5, bot=BOT2)
        c2.add("会话A", "Soul-1", "迁移前的 legacy 记忆", 3)
        assert c2.list_bots() == [BOT2], c2.list_bots()
        assert BOT2 not in c2.list_scopes(), "机器人目录不能被当成会话维度"
        assert c2.count(bot=BOT2) == 1 and c2.count() == 2
        assert len(c2.list("会话A", "Soul-1", bot=BOT2)) == 2, "新路径优先 + legacy 兜底双查"
        assert len(c2.list("会话A", "Soul-1")) == 1, "不带 bot 的旧调用只看 legacy"
        card = c2.ensure_bot(BOT2, "测试机器人", "wechat")
        assert card["path"].endswith("/_robot.md")
        assert "测试机器人" in fake2.files[card["path"]]
        i1, i2 = c2.rebuild_index(BOT2), c2.rebuild_index()
        assert i1["notes"] == 1 and i2["notes"] == 2, (i1, i2)
        assert sorted(n["bot"] for n in c2.all_notes()) == sorted([BOT2, ""])
        print("✓ 22. 核心记忆按机器人分层（目录在 Permanent memory 下 / 双查 / 身份卡 / 双级 MOC）")

        # 23) 临时记忆分层 + Manager / ChatEngine 全链路带 bot
        t2 = TempMemory(base_dir=str(tmp / "temp_v2"))
        t2.append("会话A", "Soul-1", "user", "机器人A的消息", bot=BOT2)
        t2.append("会话A", "Soul-1", "user", "legacy 消息")
        assert t2.path("会话A", "Soul-1", bot=BOT2).parent.name == BOT2
        assert t2.bot_dirs() == [BOT2]
        sc2 = t2.scopes()
        assert any(s["bot"] == BOT2 and s["lines"] == 1 for s in sc2), sc2
        assert any(s["bot"] == "" and s["lines"] == 1 for s in sc2), sc2
        assert t2.count("会话A", "Soul-1", bot=BOT2) == 1
        fake3 = FakeMCP()
        c3, t3 = CM2(mcp=fake3), TempMemory(base_dir=str(tmp / "temp_v3"))
        m3 = MemoryManager(core=c3, temp=t3, mcp=fake3)
        m3.record("会话A", "user", "你好", persona="Soul-1", bot=BOT2)
        res = await m3.summarize("会话A", "Soul-1", force=True, bot=BOT2,
                                provider="mock")
        assert res["ok"] and res["bot"] == BOT2, res
        assert c3.count(bot=BOT2) == 1 and t3.count("会话A", "Soul-1", bot=BOT2) == 0
        assert m3.robots() == [BOT2], m3.robots()
        ens = m3.ensure_bot(BOT2, "测试机器人", "wechat")
        assert ens["permanent"].endswith(BOT2) and Path(ens["temporary"]).is_dir()
        eng2 = ChatEngine(manager_instance=m3)
        reply = await eng2.chat("会话A", "在吗", provider="mock", bot=BOT2)
        assert "[mock:" in reply, reply
        assert t3.count("会话A", "default", bot=BOT2) == 2, "user + assistant 都落在机器人流水里"
        assert t3.count("会话A", "default") == 0, "不能污染 legacy 路径"
        print("✓ 23. 临时记忆分层 + Manager.summarize/ensure_bot + ChatEngine 全链路按机器人隔离")

        # 24) 历史目录命名（无哈希后缀）仍可读，且不会被 6 位十六进制 ID 误判
        fake4 = FakeMCP()
        c4 = CM2(mcp=fake4)
        legacy_dir = (f"{c4.root(BOT2)}/3B_2012f5__test_1to2_191302")
        fake4.files[f"{legacy_dir}/20261106-152900-i3-7fef60.md"] = (
            "---\nimportance: 3\ncreated: 2026-11-06T15:29:00\n"
            "user: 3B_2012f5\npersona: test_1to2_191302\n---\n\n旧命名的记忆正文\n")
        got = c4.list("3B_2012f5", "test_1to2_191302", bot=BOT2, use_cache=False)
        assert len(got) == 1 and "旧命名" in got[0]["summary"], got
        assert c4.count(bot=BOT2) == 1
        assert c4.retrieve("3B_2012f5", "test_1to2_191302", "旧命名", k=3, bot=BOT2)
        assert c4._folders("别人", "test_1to2_191302", bot=BOT2)[0] != legacy_dir
        # 用户 ID 本身以 6 位十六进制结尾（3B_2012f5）不能被当成哈希剥掉
        assert c4.list("3B_2012f5", "test_1to2_191302", bot=BOT2, use_cache=False)
        print("✓ 24. 历史目录命名兼容（无哈希后缀可读 / 6 位十六进制 ID 不误判）")

        # 25) 全量留档 -> 总结只喂「被回复」的内容，ignored 只汇成一行背景
        t5 = TempMemory(base_dir=str(tmp / "temp_v5"))
        t5.append("群A", "Soul-1", "user", "被回复的问题", bot=BOT2, tag="replied")
        t5.append("群A", "Soul-1", "assistant", "机器人的回复", bot=BOT2, tag="replied")
        t5.append("群A", "Soul-1", "user", "没人理的话", bot=BOT2, tag="ignored")
        t5.append("群A", "Soul-1", "assistant", "机器人自己发过的", bot=BOT2, tag="self")
        info = t5.summary_input("群A", "Soul-1", bot=BOT2)
        assert info["total"] == 4 and len(info["kept"]) == 2, info
        assert info["ignored"] == 1 and info["self"] == 1, info
        assert t5.should_summarize("群A", "Soul-1", bot=BOT2) is False, \
            "ignored/self 不应把 30 行阈值顶上去"

        fake5 = FakeMCP()
        c5, t6 = CM2(mcp=fake5), TempMemory(base_dir=str(tmp / "temp_v6"))
        m5 = MemoryManager(core=c5, temp=t6, mcp=fake5)
        t6.append("群A", "Soul-1", "user", "被回复的问题", bot=BOT2, tag="replied")
        t6.append("群A", "Soul-1", "user", "没人理的话", bot=BOT2, tag="ignored")
        res = await m5.summarize("群A", "Soul-1", force=True, bot=BOT2, provider="mock")
        assert res["ok"], res
        note = c5.list("群A", "Soul-1", bot=BOT2, use_cache=False)
        assert note, "应写入一条核心记忆"
        assert "被回复的问题" in note[0]["summary"], note[0]["summary"]
        assert "没人理的话" not in note[0]["summary"], "ignored 内容不应进核心记忆"
        assert t6.count("群A", "Soul-1", bot=BOT2) == 0, "总结后清空流水"

        t7 = TempMemory(base_dir=str(tmp / "temp_v7"))
        fake7 = FakeMCP()
        m7 = MemoryManager(core=CM2(mcp=fake7), temp=t7, mcp=fake7)
        t7.append("群A", "Soul-1", "user", "没人理的话", bot=BOT2, tag="ignored")
        res2 = await m7.summarize("群A", "Soul-1", force=True, bot=BOT2, provider="mock")
        assert res2["ok"] is False and "未回复" in res2["reason"], res2
        assert t7.count("群A", "Soul-1", bot=BOT2) == 0, "纯噪声也要清空，避免文件无限增长"
        print("✓ 25. 全量留档的总结取样（只喂 replied / ignored 汇成一行 / 纯噪声清空）")

    print("\n记忆层端到端全部通过 ✅（全程未连真实 Obsidian、未用任何密钥）")


if __name__ == "__main__":
    asyncio.run(main())
