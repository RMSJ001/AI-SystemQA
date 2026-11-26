"""情绪值账本 · 能力包测试（全程临时目录，不碰真实包 / vault）。

跑法：python tests/test_emotion_report.py
覆盖：触发词匹配、配置热读、防抖、开关、主目录真源、查看器落点、
      handler.on_event 是否在记账之后写唯一一份账本文档并交给刷新模块。

规范化后：只维护 <主目录>/情绪值账本.md，内容仅
「## 1. 每人汇总（按累计值降序）」两列表；不再双写包根、不再生成大报告。
"""
from __future__ import annotations

import importlib.util
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
CAP = ROOT / "bots" / "e83ead35545d" / "emotion_ledger"
REPORT_PY = CAP / "report_refresh.py"
HANDLER_PY = CAP / "handler.py"
LEDGER_DOC = CAP / "ledger_doc.py"
VIEWER = (ROOT / "dist" / "3B-Upgrade-1.2.0-20261109-102220"
          / "payload" / "view_emotion.py")
DOC_NAME = "情绪值账本.md"
TITLE = "## 1. 每人汇总（按累计值降序）"


def check(name, cond):
    print(("OK  " if cond else "FAIL") + " " + name)
    assert cond, name


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def report_mod(tmp: Path, cfg_text: str):
    m = load(REPORT_PY, "emotion_report_under_test")
    cfg = tmp / "report_triggers.yaml"
    cfg.write_text(cfg_text, encoding="utf-8")
    m.CFG_FILE = cfg
    m._LAST_RUN = 0.0
    m._root = lambda: tmp
    return m


BASE_CFG = """
enabled: true
triggers: [/status, 报数, 刷新报告]
debounce_seconds: 3
refresh_after_entry: false
timeout_seconds: 5
"""


def make_db(pkg: Path) -> None:
    (pkg / "data" / "bots" / "e83ead35545d").mkdir(parents=True, exist_ok=True)
    db = pkg / "data" / "bots" / "e83ead35545d" / "emotion_ledger.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, event_key TEXT,"
              " bot_id TEXT, user TEXT, delta INTEGER, total_after INTEGER,"
              " model_total INTEGER, kind TEXT, quote TEXT, chat_name TEXT,"
              " ts REAL, raw TEXT)")
    c.execute("INSERT INTO entries (event_key, bot_id, user, delta,"
              " total_after, model_total, kind, quote, chat_name, ts, raw)"
              " VALUES('k1','e83ead35545d','测试用户',137,137,NULL,'ding',"
              "'改了个bug','3B',1.0,'叮')")
    c.execute("INSERT INTO entries (event_key, bot_id, user, delta,"
              " total_after, model_total, kind, quote, chat_name, ts, raw)"
              " VALUES('k2','e83ead35545d','甲',42,42,NULL,'stub',"
              "'哈哈','3B',2.0,'存根')")
    c.commit()
    c.close()


def prep_pkg(pkg: Path, target: Path):
    """造一个最小包根：查看器 + 唯一渲染器 + path + 账库。"""
    (pkg / "config").mkdir(parents=True)
    (pkg / "bots" / "e83ead35545d" / "emotion_ledger").mkdir(parents=True)
    shutil.copyfile(VIEWER, pkg / "view_emotion.py")
    shutil.copyfile(LEDGER_DOC,
                    pkg / "bots" / "e83ead35545d" / "emotion_ledger"
                    / "ledger_doc.py")
    (pkg / "view_emotion.path").write_text(str(target) + "\n",
                                           encoding="utf-8")
    (pkg / "config" / "settings.yaml").write_text(
        "obsidian:\n  vault_path: vault/WechatBot-KB\n", encoding="utf-8")
    make_db(pkg)


def test_hit_and_text():
    with tempfile.TemporaryDirectory() as td:
        m = report_mod(Path(td), BASE_CFG)
        tr = m._config()["triggers"]
        check("精确命中 /status", m._hit("/status", tr) == "/status")
        check("精确命中中文词", m._hit("报数", tr) == "报数")
        check("大小写 + 空白归一化", m._hit("  /STATUS  ", tr) == "/status")
        check("长句里包含触发词", m._hit("顺便刷新报告一下", tr) == "刷新报告")
        check("无关消息不命中", m._hit("今天天气不错", tr) == "")
        check("空消息不命中", m._hit("", tr) == "")
        ctx = {"content": "随便聊聊",
               "parts": [{"sender": "甲", "text": "报数"},
                         {"sender": "乙", "text": "哈哈"}]}
        check("parts 里的逐条消息也参与匹配",
              m._hit(m._message_text(ctx), tr) == "报数")


def test_maybe_refresh():
    with tempfile.TemporaryDirectory() as td:
        m = report_mod(Path(td), BASE_CFG)
        calls = []

        def runner(root, cfg):
            calls.append((root, cfg))
            return True, "fake ok"

        check("命中触发词 → 安排刷新",
              m.maybe_refresh({"content": "报数"}, wait=True, runner=runner))
        check("后台动作确实执行了一次", len(calls) == 1)
        check("未命中不刷新",
              not m.maybe_refresh({"content": "今天天气不错"},
                                  wait=True, runner=runner))
        check("防抖窗口内第二次跳过",
              not m.maybe_refresh({"content": "/status"},
                                  wait=True, runner=runner))
        m._LAST_RUN = 0.0
        check("过了防抖窗口可再次刷新",
              m.maybe_refresh({"content": "/status"}, wait=True, runner=runner))
        check("累计执行两次", len(calls) == 2)


def test_switches():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        calls = []

        def runner(root, cfg):
            calls.append(cfg)
            return True, "fake ok"

        m = report_mod(tmp, BASE_CFG.replace("refresh_after_entry: false",
                                             "refresh_after_entry: true"))
        check("无触发词但有新账 → 也刷新",
              m.maybe_refresh({"content": "随便"}, entry_recorded=True,
                              wait=True, runner=runner))
        m._LAST_RUN = 0.0
        check("有开关但本轮无新账 → 不刷新",
              not m.maybe_refresh({"content": "随便"}, entry_recorded=False,
                                  wait=True, runner=runner))

        off = report_mod(tmp, BASE_CFG.replace("enabled: true",
                                               "enabled: false"))
        check("enabled:false 完全关闭",
              not off.maybe_refresh({"content": "/status"},
                                    wait=True, runner=runner))

        zero = report_mod(tmp, BASE_CFG.replace("debounce_seconds: 3",
                                                "debounce_seconds: 0"))
        check("debounce=0 连发两次都执行",
              zero.maybe_refresh({"content": "报数"}, wait=True, runner=runner)
              and zero.maybe_refresh({"content": "报数"}, wait=True,
                                     runner=runner))


def test_vault_source():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        m = report_mod(tmp, BASE_CFG)
        (tmp / "view_emotion.path").write_text(
            "# comment line\nD:\\Obsdian Vault\\WechatBot-KB\\Rule\n",
            encoding="utf-8")
        check("读 view_emotion.path 且跳过注释行",
              m._vault_path(tmp, m._config())
              == "D:\\Obsdian Vault\\WechatBot-KB\\Rule")
        cfg = m._config()
        cfg["vault_override"] = "E:/another-rule-dir"
        check("配置显式值优先级更高",
              m._vault_path(tmp, cfg) == "E:/another-rule-dir")
        (tmp / "view_emotion.path").unlink()
        check("配置文件缺失时留空交给查看器回退",
              m._vault_path(tmp, m._config()) == "")
        ok, msg = m._run_viewer(tmp, m._config())
        check("查看器脚本缺失时安静失败", not ok and "不存在" in msg)


def test_viewer_writes_single_doc():
    """查看器只在主目录写一份 情绪值账本.md，不双写包根。"""
    if not VIEWER.is_file() or not LEDGER_DOC.is_file():
        print("SKIP  查看器 / 渲染器脚本不存在")
        return
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        pkg = tmp / "pkg"
        target = tmp / "obsidian-vault" / "Rule"
        prep_pkg(pkg, target)
        v = load(pkg / "view_emotion.py", "viewer_under_test")
        v.main()
        r = target / DOC_NAME
        check("账本文档写进 view_emotion.path 指向的主目录", r.is_file())
        if r.is_file():
            text = r.read_text(encoding="utf-8")
            check("只含第 1 节标题", TITLE in text and "## 2." not in text)
            check("表头是两列表", "| 用户 | 累计负面情绪值 |" in text)
            check("Rule frontmatter 供 prompt 识别", "name: 情绪报告" in text)
            check("读到真实账目", "测试用户" in text and "137" in text)
            check("按累计值降序", text.index("| 测试用户 | 137 |")
                  < text.index("| 甲 | 42 |"))
            check("没有每人档案 / 标记块 / 大报告章节",
                  not any(w in text for w in
                          ("明细流水", "按情绪档位分账", "emotion-ledger:table",
                           "## 4.", "## 5.")))
        check("包根不再生成第二份报告",
              not (pkg / "情绪值报告.md").is_file()
              and not (pkg / DOC_NAME).is_file())


def test_handler_delegates():
    """handler 记账后写唯一账本文档，并把事件交给刷新模块。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        h = load(HANDLER_PY, "emotion_ledger_under_test")
        h._root = lambda: tmp
        v = tmp / "vault" / "WechatBot-KB"
        (v / "Rule").mkdir(parents=True)
        (v / "Rule" / "野生系统-Rule.md").write_text("", encoding="utf-8")
        calls = []
        h._REPORT_CACHE["mod"] = SimpleNamespace(
            maybe_refresh=lambda ctx, entry_recorded=False:
                calls.append((ctx.get("content"), entry_recorded)))

        def ctx(content, reply, key):
            return {"event": "bot.replied", "bot_id": h.BOT_ID,
                    "bot_name": "测试机器人", "chat_name": "3B",
                    "chat_type": "group", "sender": "测试用户",
                    "senders": ["测试用户"],
                    "parts": [{"sender": "测试用户", "text": content}],
                    "content": content, "reply": reply, "fixed": False,
                    "decision": {}, "route": {}, "ts": 1.0,
                    "event_key": key, "vault_root": str(v)}

        h.on_event(ctx("报数", "测试用户，你现在累计 0。", "s1"))
        check("报数轮把事件交给刷新模块", len(calls) == 1)
        check("无凭证轮 entry_recorded=False", calls[0][1] is False)

        h.on_event(ctx("改了个bug",
                       "叮！检测到宿主“改了个bug”发言，负面情绪+137。", "s2"))
        check("记账轮也交给刷新模块", len(calls) == 2)
        check("记账轮 entry_recorded=True", calls[1][1] is True)
        conn = sqlite3.connect(str(tmp / "data" / "bots" / h.BOT_ID
                                   / "emotion_ledger.db"))
        rows = conn.execute("SELECT delta FROM entries").fetchall()
        conn.close()
        check("账本仍正常记账", rows == [(137,)])
        doc = v / "Rule" / DOC_NAME
        check("每笔账后实时写账本文档", doc.is_file())
        if doc.is_file():
            t = doc.read_text(encoding="utf-8")
            check("账本文档含本轮累计", "| 测试用户 | 137 |" in t)
            check("账本文档不再提 User 数据页", "野生系统-User" not in t)


def test_e2e_real_viewer_subprocess():
    """可选端到端：真起内嵌 Python 跑查看器（设 3B_E2E_RUNTIME=1 开启）。"""
    import os
    if os.environ.get("3B_E2E_RUNTIME") != "1":
        print("SKIP  真子进程端到端（设 3B_E2E_RUNTIME=1 开启）")
        return
    runtime = (ROOT / "dist" / "3B-AI-System-1.2.0-win-x64"
               / "runtime" / "console")
    if not (runtime / "python.exe").is_file() or not VIEWER.is_file():
        print("SKIP  内嵌 Python / 查看器脚本不存在")
        return
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "pkg"
        target = Path(td) / "obsidian-vault" / "Rule"
        prep_pkg(root, target)
        shutil.copytree(runtime, root / "runtime" / "console")

        m = report_mod(root, BASE_CFG.replace("debounce_seconds: 3",
                                              "debounce_seconds: 0"))
        ok, msg = m._run_viewer(root, m._config())
        check("内嵌 Python 真跑查看器成功", ok)
        print("      viewer:", msg[:200])
        r = target / DOC_NAME
        check("账本文档写进主目录", r.is_file())
        check("包根不再双写", not (root / DOC_NAME).is_file())
        if r.is_file():
            text = r.read_text(encoding="utf-8")
            check("文档含第 1 节与账目", TITLE in text and "测试用户" in text)
        check("maybe_refresh 整链可执行",
              m.maybe_refresh({"content": "报数"}, wait=True))


def test_core_untouched():
    banned = ("report_refresh", "情绪值报告", "view_emotion.path", "ledger_doc")
    for rel in ("app/bot/capabilities.py", "app/bot/runtime.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        check(f"平台核心不含本次业务字样：{rel}",
              not any(w in text for w in banned))


def main():
    print("— 情绪值账本（单文档 / 触发词刷新） —")
    test_hit_and_text()
    test_maybe_refresh()
    test_switches()
    test_vault_source()
    test_viewer_writes_single_doc()
    test_handler_delegates()
    test_e2e_real_viewer_subprocess()
    test_core_untouched()
    print("ALL EMOTION LEDGER DOC CHECKS PASSED")


if __name__ == "__main__":
    main()
