"""情绪值账本能力包测试：凭证解析 / 幂等 / 按人分账 / 排除非真人 / 单文档。

规范化后账本只写一份 <主目录>/情绪值账本.md（主目录由 view_emotion.path 指定），
内容仅「## 1. 每人汇总（按累计值降序）」两列表；不再生成每人档案、
_情绪值账本.md 标记块，也不再改 野生系统-User.md。

用临时目录，绝不污染真实 vault 或账库。
跑法：python tests/test_emotion_ledger.py
"""
import importlib.util
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HANDLER = ROOT / "bots" / "e83ead35545d" / "emotion_ledger" / "handler.py"
BOT = "e83ead35545d"
DOC_NAME = "情绪值账本.md"
TITLE = "## 1. 每人汇总（按累计值降序）"


def check(name, cond):
    print(("OK  " if cond else "FAIL") + " " + name)
    assert cond, name


def _write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _load(tmp: str):
    spec = importlib.util.spec_from_file_location("emotion_ledger_under_test", HANDLER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._root = lambda: Path(tmp)      # 账库 / path 文件都落到临时目录
    return mod


def _vault(tmp: str, mod) -> Path:
    """造一个最小仓库，并把账本主目录写进包根 view_emotion.path。"""
    v = Path(tmp) / "vault" / "WechatBot-KB"
    _write(v / "Rule" / "野生系统-Rule.md", "---\n{type: rule}\n---\n")
    rule_dir = v / "Rule"
    rule_dir.mkdir(parents=True, exist_ok=True)
    _write(Path(tmp) / "view_emotion.path", str(rule_dir) + "\n")
    return v


def _ctx(mod, vault, *, reply, senders=("测试用户",), parts=None, key="k"):
    parts = parts if parts is not None else [
        {"sender": s, "text": "改了个bug"} for s in senders]
    return {
        "event": "bot.replied", "bot_id": mod.BOT_ID,
        "bot_name": "测试机器人",
        "chat_name": "3B", "chat_type": "group",
        "sender": senders[0] if senders else "",
        "senders": list(senders), "parts": parts,
        "content": "改了个bug", "reply": reply, "fixed": False,
        "decision": {}, "route": {}, "ts": 1.0,
        "event_key": key, "vault_root": str(vault),
    }


def _db(tmp: str) -> Path:
    return Path(tmp) / "data" / "bots" / BOT / "emotion_ledger.db"


def _rows(tmp: str) -> list:
    c = sqlite3.connect(str(_db(tmp)))
    rows = c.execute(
        "SELECT user, delta, total_after, kind, model_total "
        "FROM entries ORDER BY id").fetchall()
    c.close()
    return rows


def _dirty(tmp: str) -> str:
    c = sqlite3.connect(str(_db(tmp)))
    r = c.execute("SELECT v FROM meta WHERE k='vault_dirty'").fetchone()
    c.close()
    return str(r[0]) if r else ""


def test_main_flow():
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        v = _vault(td, mod)
        u = v / "3B-Memory" / "Users"

        mod.on_event(_ctx(
            mod, v, key="k1",
            reply="好家伙，这波对线有点东西。\n【情绪账】测试用户 +126 → 累计 1386"))
        r = _rows(td)
        check("普通轮存根记 1 笔", len(r) == 1)
        check("累计由代码算，不采信模型的 1386", r[0][2] == 126 and r[0][3] == "stub")
        check("模型写的累计只留作核对", r[0][4] == 1386)

        mod.on_event(_ctx(
            mod, v, key="k2",
            reply="叮！检测到宿主“改了个bug”发言，负面情绪+33。"))
        r = _rows(td)
        check("播报轮记 1 笔并归到真人", len(r) == 2 and r[1][0] == "测试用户"
              and r[1][1] == 33 and r[1][3] == "ding")
        check("累计连续累加", r[1][2] == 159)

        mod.on_event(_ctx(
            mod, v, key="k3",
            reply="抽奖结果：半块煮鸡蛋。\n【情绪账】测试用户 -200 → 累计 1186"))
        r = _rows(td)
        check("抽奖扣减记为 lottery", r[2][1] == -200 and r[2][3] == "lottery")
        check("扣减后累计正确", r[2][2] == -41)

        mod.on_event(_ctx(
            mod, v, key="k3",
            reply="抽奖结果：半块煮鸡蛋。\n【情绪账】测试用户 -200 → 累计 1186"))
        check("同一 event_key 幂等", len(_rows(td)) == 3)

        doc = v / "Rule" / DOC_NAME
        check("主目录只生成一份账本文档", doc.is_file())
        text = doc.read_text(encoding="utf-8")
        check("文档含第 1 节标题", TITLE in text)
        check("表头是两列表", "| 用户 | 累计负面情绪值 |" in text)
        check("累计取 SQLite 精确值", "| 测试用户 | -41 |" in text)
        check("没有其它章节", "## 2." not in text and "## 4." not in text)
        check("没有标记块 / 档位列 / 档案链接",
              not any(w in text for w in
                      ("emotion-ledger:table", "轻微无语", "[[", "明细流水")))
        check("不再生成每人档案", not (u / "测试用户-情绪值.md").exists())
        check("不再生成 _情绪值账本.md", not (u / "_情绪值账本.md").exists())
        check("不再碰 野生系统-User.md", not (u / "野生系统-User.md").exists())
        check("vault 写成功后 dirty 清零", _dirty(td) == "0")


def test_single_line_ding_with_nickname():
    """2026-11-11 起规则固定为单行「叮」：叮行自带昵称，按昵称分账。

    覆盖群里实际出现过的全部写法（含空格 / emoji 昵称、英文引号、
    「的负面情绪，负面情绪值+N」），旧句式与抽奖负数存根保持兼容。
    """
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        v = _vault(td, mod)

        mod.on_event(_ctx(
            mod, v, key="s1",
            reply="叮！检测到宿主测试用户“嘿cn”的负面情绪，负面情绪值+112。"))
        r = _rows(td)
        check("单行带昵称叮记 1 笔", len(r) == 1)
        check("按叮行昵称归到真人", r[0][0] == "测试用户" and r[0][1] == 112
              and r[0][3] == "ding")
        check("累计由代码算、不采信模型", r[0][2] == 112 and r[0][4] is None)

        # 昵称带空格 / emoji，昵称与引号间有空白，且用英文引号
        mod.on_event(_ctx(
            mod, v, key="s2", senders=("Ken Zhuo🌈",),
            parts=[{"sender": "Ken Zhuo🌈", "text": "嘿CN"}],
            reply='叮！检测到宿主Ken Zhuo🌈 "嘿CN"的负面情绪，负面情绪值+276。'))
        r = _rows(td)
        check("emoji/空格昵称 + 英文引号也命中", len(r) == 2)
        check("昵称对齐规范写法，不拆成两个账户",
              r[1][0] == "Ken Zhuo🌈" and r[1][1] == 276)
        check("不同人独立累计", r[1][2] == 276)

        # 多人轮 quote 对不上任何 parts：旧逻辑会整轮漏账，现在按昵称照记
        mod.on_event(_ctx(
            mod, v, key="s3", senders=("甲", "乙"),
            parts=[{"sender": "甲", "text": "你好"}, {"sender": "乙", "text": "哈哈"}],
            reply="叮！检测到宿主乙“某句”的负面情绪，负面情绪值+33。"))
        r = _rows(td)
        check("多人轮 quote 对不上仍按昵称记账",
              len(r) == 3 and r[2][0] == "乙" and r[2][1] == 33)

        # 旧句式（无昵称）仍可入账，单人轮归到唯一真人
        mod.on_event(_ctx(
            mod, v, key="s4",
            reply="叮！检测到宿主“改了个bug”发言，负面情绪+65。"))
        r = _rows(td)
        check("旧句式仍兼容", len(r) == 4 and r[3][0] == "测试用户"
              and r[3][1] == 65 and r[3][3] == "ding")
        check("旧句式累计接着加", r[3][2] == 177)

        # 非真人昵称 / 非采集回复都不产生凭证
        before = len(_rows(td))
        for i, reply in enumerate((
                "叮！检测到宿主测试机器人“某句”的负面情绪，负面情绪值+33。",
                "叮！检测到宿主测试用户负面情绪值余额不足，当前53，抽奖需200。穷鬼就别惦记了。")):
            mod.on_event(_ctx(mod, v, key=f"s5{i}", reply=reply))
        check("机器人昵称 / 余额不足播报都不记账", len(_rows(td)) == before)

        # 抽奖负数存根（第二行凭证）语义不动
        mod.on_event(_ctx(
            mod, v, key="s6",
            reply="抽奖结果：半块煮鸡蛋。\n【情绪账】测试用户 -200 → 累计 -23"))
        r = _rows(td)
        check("抽奖负数存根保持 lottery 语义",
              len(r) == before + 1 and r[-1][1] == -200
              and r[-1][3] == "lottery" and r[-1][2] == -23)

        # 同一 event_key 重放幂等
        mod.on_event(_ctx(
            mod, v, key="s1",
            reply="叮！检测到宿主测试用户“嘿cn”的负面情绪，负面情绪值+112。"))
        check("新句式同样幂等", len(_rows(td)) == before + 1)

        doc = (v / "Rule" / DOC_NAME).read_text(encoding="utf-8")
        check("账本文档三人分列", "| 测试用户 | -23 |" in doc
              and "| Ken Zhuo🌈 | 276 |" in doc and "| 乙 | 33 |" in doc)


def test_lottery_deduction():
    """抽奖 -200：VM 新存根（无累计、带单位）/ 旧存根 / 私聊纯文本都能入账。"""
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        v = _vault(td, mod)

        events = [
            ("l1", ("大庄主",),
             "叮！抽奖结果：【稀有】薯片，咔嚓一声，负面情绪被你嚼得嘎嘣脆。\n\n"
             "【情绪账】大庄主 -200负面情绪"),
            ("l2", ("测试用户",),
             "抽奖结果：半块煮鸡蛋。\n【情绪账】测试用户 -200 → 累计 1186"),
            ("l3", ("测试用户",),
             "抽奖扣除200负面情绪值，当前余额1603，本次抽中【免怼卡】，"
             "需说“使用免怼卡”才生效，有效期一轮。"),
        ]
        for key, senders, reply in events:
            mod.on_event(_ctx(mod, v, key=key, senders=senders, reply=reply))
        r = _rows(td)
        check("3 笔抽奖全部入账", len(r) == 3)
        check("新存根（无累计+单位）记 -200",
              r[0][0] == "大庄主" and r[0][1] == -200 and r[0][3] == "lottery")
        check("新存根不采信模型累计", r[0][4] is None)
        check("旧存根仍记 -200 且保留模型累计",
              r[1][1] == -200 and r[1][3] == "lottery" and r[1][4] == 1186)
        check("私聊纯文本抽奖记 -200",
              r[2][0] == "测试用户" and r[2][1] == -200 and r[2][3] == "lottery")
        check("累计按人连续", r[0][2] == -200 and r[1][2] == -200
              and r[2][2] == -400)

        before = len(_rows(td))
        non_events = [
            ("l4", ("Ken Zhuo🌈",),
             "叮！检测到宿主Ken Zhuo🌈负面情绪值余额不足，当前53，抽奖需200。穷鬼就别惦记了。"),
            ("l5", ("测试用户",),
             "【系统弹窗】本系统核心守则十条：抽奖需200负面情绪值，概不赊账。"),
            ("l6", ("甲", "乙"),
             "抽奖扣除200负面情绪值，当前余额1603。"),
        ]
        for key, senders, reply in non_events:
            mod.on_event(_ctx(mod, v, key=key, senders=senders, reply=reply))
        check("余额不足 / 规则说明 / 多人归属不明都不扣",
              len(_rows(td)) == before)

        same = "抽奖扣除200负面情绪值。\n【情绪账】测试用户 -200负面情绪"
        mod.on_event(_ctx(mod, v, key="l7", reply=same))
        r = _rows(td)
        check("同轮存根+纯文本只扣一次",
              len(r) == before + 1 and r[-1][1] == -200)
        mod.on_event(_ctx(mod, v, key="l7", reply=same))
        check("抽奖事件幂等", len(_rows(td)) == before + 1)

        mod.on_event(_ctx(
            mod, v, key="l8",
            reply="叮！检测到宿主测试用户“嘿cn”的负面情绪，负面情绪值+112。"))
        r = _rows(td)
        check("采集单行叮不受抽奖改动影响",
              len(r) == before + 2 and r[-1][1] == 112 and r[-1][3] == "ding")

        doc = (v / "Rule" / DOC_NAME).read_text(encoding="utf-8")
        check("账本文档反映扣减后累计", "| 测试用户 | -488 |" in doc
              and "| 大庄主 | -200 |" in doc)


def test_exclusions():
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        v = _vault(td, mod)
        cases = [
            ("机器人自己不记账", "【情绪账】测试机器人 +50 → 累计 50", ("测试用户",)),
            ("昵称与发言人不符不记账", "【情绪账】张三 +50 → 累计 50", ("测试用户",)),
            ("熔断/无凭证轮不记账", "我在听，先不贫了。", ("测试用户",)),
            ("固定指令回复不记账", "【系统弹窗】情绪值收集模块运行正常。", ("测试用户",)),
        ]
        for i, (name, reply, senders) in enumerate(cases):
            mod.on_event(_ctx(mod, v, reply=reply, senders=senders, key=f"x{i}"))
            check(name, len(_rows(td)) == 0)

        mod.on_event(_ctx(
            mod, v, key="x9", senders=("甲", "乙"),
            parts=[{"sender": "甲", "text": "你好"}, {"sender": "乙", "text": "哈哈"}],
            reply="叮！检测到宿主“某句”发言，负面情绪+33。"))
        check("多人播报无法确认归属时不记账", len(_rows(td)) == 0)

        mod.on_event(_ctx(
            mod, v, key="x10", senders=("甲", "乙"),
            parts=[{"sender": "甲", "text": "服务器炸了"}, {"sender": "乙", "text": "哈哈"}],
            reply="叮！检测到宿主“服务器炸了”发言，负面情绪+33。"))
        r = _rows(td)
        check("引用匹配时归到正确的人",
              len(r) == 1 and r[0][0] == "甲" and r[0][1] == 33)
        doc = v / "Rule" / DOC_NAME
        check("账本文档只列真人", doc.is_file()
              and "| 甲 | 33 |" in doc.read_text(encoding="utf-8"))


def test_vault_retry_and_optional_block():
    """主目录写不进去时留 dirty，下次事件自动补写；不再有 User 注入。"""
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        v = _vault(td, mod)
        doc = v / "Rule" / DOC_NAME
        hint = Path(td) / "view_emotion.path"

        # 让主目录指向一个「已存在的文件」→ mkdir 必失败
        blocker = Path(td) / "blocker"
        blocker.write_text("x", encoding="utf-8")
        hint.write_text(str(blocker) + "\n", encoding="utf-8")

        mod.on_event(_ctx(mod, v, reply="【情绪账】测试用户 +10 → 累计 10", key="r1"))
        check("主目录不可用时仍落 SQLite", len(_rows(td)) == 1)
        check("标记待补写", _dirty(td) == "1")
        check("不生成半成品文档", not doc.is_file())

        hint.write_text(str(v / "Rule") + "\n", encoding="utf-8")
        mod.on_event(_ctx(mod, v, reply="没有凭证的一轮", key="r2"))
        check("恢复后自动补写账本文档", doc.is_file())
        check("补写后 dirty 清零", _dirty(td) == "0")
        check("无凭证轮不新增账目", len(_rows(td)) == 1)
        check("补写内容正确", "| 测试用户 | 10 |" in doc.read_text(encoding="utf-8"))
        check("不再生成每人档案",
              not (v / "3B-Memory" / "Users" / "测试用户-情绪值.md").exists())
        check("不动 User 文档",
              not (v / "3B-Memory" / "Users" / "野生系统-User.md").exists())


def test_core_has_no_business_terms():
    banned = ("【情绪账】", "负面情绪", "emotion_ledger", "ding_owner", "抽奖扣减")
    for rel in ("app/bot/capabilities.py", "app/bot/runtime.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        check(f"平台核心不含业务字样：{rel}",
              not any(w in text for w in banned))


def test_tier_classification():
    """档位区间边界、隔离带、只统计负面情绪。"""
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        tiers = mod._tiers()
        check("档位配置读到 3 档", len(tiers) == 3)
        check("档位标签含未分档", mod._tier_labels()
              == ["轻微无语", "明显破防", "顶级被噎", "未分档"])
        cases = [
            (9, "stub", "未分档"), (10, "stub", "轻微无语"),
            (99, "stub", "轻微无语"), (100, "stub", "明显破防"),
            (600, "stub", "明显破防"), (601, "stub", "未分档"),
            (999, "stub", "未分档"), (1000, "stub", "顶级被噎"),
            (1888, "stub", "顶级被噎"), (1889, "stub", "未分档"),
            (33, "ding", "轻微无语"), (150, "ding", "明显破防"),
            (-200, "lottery", ""), (-200, "stub", ""), (0, "stub", ""),
        ]
        for delta, kind, expect in cases:
            check(f"{delta}/{kind} -> {expect or '不计档'}",
                  mod._tier_of(delta, kind, tiers) == expect)

        missing = mod.TIERS_FILE
        mod.TIERS_FILE = Path(td) / "missing.yaml"
        check("档位配置缺失时退回内置默认", len(mod._tiers()) == 3)
        mod.TIERS_FILE = missing


def test_tier_rendering():
    """档位统计还在 SQLite 侧计算，但账本文档只输出累计值两列表。"""
    with tempfile.TemporaryDirectory() as td:
        mod = _load(td)
        v = _vault(td, mod)
        events = [
            ("t1", "叮！检测到宿主“改了个bug”发言，负面情绪+33。"),
            ("t2", "好家伙。\n【情绪账】测试用户 +126 → 累计 159"),
            ("t3", "抽奖结果：半块煮鸡蛋。\n【情绪账】测试用户 -200 → 累计 -41"),
            ("t4", "认栽。\n【情绪账】测试用户 +1500 → 累计 1459"),
            ("t5", "这分不对。\n【情绪账】测试用户 +700 → 累计 2159"),
        ]
        for key, reply in events:
            mod.on_event(_ctx(mod, v, key=key, reply=reply))
        check("5 笔账全部入账", len(_rows(td)) == 5)
        check("模型写负余额的抽奖存根不漏账",
              any(r[1] == -200 and r[3] == "lottery" for r in _rows(td)))

        conn = mod._connect(mod._db_path())
        d = mod._all_stats(conn)["测试用户"]
        conn.close()
        check("A 档 33/1", d["tiers"]["轻微无语"] == {"count": 1, "sum": 33})
        check("B 档 126/1", d["tiers"]["明显破防"] == {"count": 1, "sum": 126})
        check("C 档 1500/1", d["tiers"]["顶级被噎"] == {"count": 1, "sum": 1500})
        check("隔离带 700 进未分档", d["tiers"]["未分档"] == {"count": 1, "sum": 700})
        check("抽奖 -200 不计入任何档",
              sum(x["sum"] for x in d["tiers"].values()) == 2359)
        check("抽奖消耗仍单独记 200", d["spent"] == 200)

        text = (v / "Rule" / DOC_NAME).read_text(encoding="utf-8")
        check("账本文档只给最终累计", "| 测试用户 | 2159 |" in text)
        check("账本文档不含档位列",
              not any(w in text for w in ("轻微无语", "未分档", "采集次数")))
        check("账本文档只有两列表头", "| 用户 | 累计负面情绪值 |" in text)


def test_rule_matches_tiers_config():
    """Rule 2.A 与 tiers.yaml 是同一份档位定义的两份表述，防止漂移。"""
    rule = (ROOT / "dist" / "3B-AI-System-1.2.0-win-x64" / "vault"
            / "WechatBot-KB" / "Rule" / "野生系统-Rule.md")
    if not rule.is_file():
        print("SKIP  Rule 档位一致性（dist 副本不存在）")
        return
    with tempfile.TemporaryDirectory() as td:
        tiers = _load(td)._tiers()
    text = rule.read_text(encoding="utf-8")
    check("Rule 含 Rule 2.A 档位表", "Rule 2.A" in text)
    check("Rule 含 601~999 隔离带", "601~999" in text)
    check("Rule 禁止把档位写进凭证", "档位不写入凭证" in text)
    check("Rule 只收负面情绪", "只收负面情绪" in text)
    check("Rule 废止正向奖励与减半", "废止" in text)
    for t in tiers:
        token = f"+{t['min']}~{t['max']}"
        check(f"Rule 与配置区间一致 {t['label']} {token}", token in text)


def test_ledger_doc_renderer():
    """唯一渲染器：frontmatter / 标题 / 空表 / 降序 / 特殊字符。"""
    spec = importlib.util.spec_from_file_location(
        "ledger_doc_under_test",
        ROOT / "bots" / "e83ead35545d" / "emotion_ledger" / "ledger_doc.py")
    doc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doc)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db = tmp / "emotion_ledger.db"
        empty = doc.render(db)
        check("空账库显示暂无账目", "| （暂无账目） | 0 |" in empty)
        check("frontmatter 标明 Rule 名", "name: 情绪报告" in empty)
        check("标题固定", TITLE in empty)

        c = sqlite3.connect(str(db))
        c.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, bot_id TEXT,"
                  " user TEXT, total_after INTEGER)")
        c.executemany("INSERT INTO entries (bot_id,user,total_after) "
                      "VALUES(?,?,?)",
                      [("e83ead35545d", "甲", 10),
                       ("e83ead35545d", "甲", 25),
                       ("e83ead35545d", "乙", 99),
                       ("e83ead35545d", "丙|丁", 3)])
        c.commit()
        c.close()
        text = doc.render(db)
        check("同一人取最后一笔累计", "| 甲 | 25 |" in text)
        check("按累计值降序", text.index("| 乙 | 99 |") < text.index("| 甲 | 25 |"))
        check("昵称里的竖线被转义", "| 丙/丁 | 3 |" in text)
        check("不写生成时间（保证幂等）", "生成时间" not in text)

        p = doc.write_text(tmp / "Rule", doc.render(db))
        check("write_text 落到主目录", p == tmp / "Rule" / DOC_NAME)
        check("写出的内容不含 BOM",
              not p.read_bytes().startswith(b"\xef\xbb\xbf"))


def main():
    print("— 情绪值账本能力包（单文档） —")
    test_main_flow()
    test_single_line_ding_with_nickname()
    test_lottery_deduction()
    test_exclusions()
    test_vault_retry_and_optional_block()
    test_core_has_no_business_terms()
    test_tier_classification()
    test_tier_rendering()
    test_rule_matches_tiers_config()
    test_ledger_doc_renderer()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
