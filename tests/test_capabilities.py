"""通用能力钩子层测试：发现 / 按机器人绑定 / 事件过滤 / 异常隔离。

不连 Obsidian、不调模型、不接微信。
跑法：python tests/test_capabilities.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bot.capabilities import Capabilities, reply_context

BOT = "e83ead35545d"
OTHER = "ffffffffffff"


def check(name, cond):
    print(("OK  " if cond else "FAIL") + " " + name)
    assert cond, name


def _write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


HANDLER_BODY = """\
import json
from pathlib import Path

def on_event(ctx):
    p = Path(ctx['capability_root']) / 'calls.jsonl'
    with p.open('a', encoding='utf-8') as f:
        f.write(json.dumps({'bot': ctx['bot_id'], 'event': ctx['event'],
                            'reply': ctx['reply']}, ensure_ascii=False) + '\\n')
"""


def _make(root: Path, bot: str, name: str, *, event="bot.replied",
          enabled="true", body=HANDLER_BODY, bots=True):
    d = root / bot / name
    meta = f"name: {name}\nevent: {event}\nenabled: {enabled}\n"
    if bots:
        meta += f"bots: [{bot}]\n"
    _write(d / "manifest.yaml", meta)
    if body is not None:
        _write(d / "handler.py", body)
    return d


def _ctx(bot=BOT, event="bot.replied", reply="hello"):
    c = reply_context(
        bot={"id": bot, "name": "测试机器人"}, chat_name="3B",
        chat_type="group", sender="测试用户",
        parts=[{"sender": "测试用户", "text": "改了个bug"},
               {"sender": "测试用户", "text": "再来一句"}],
        content="改了个bug 再来一句", reply=reply,
        fixed=False, decision={"reason": "掷点通过"}, route={"rule": "R"})
    c["event"] = event
    return c


def _calls(d: Path) -> list:
    p = d / "calls.jsonl"
    if not p.is_file():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_reply_context():
    a = _ctx()
    b = _ctx()
    check("senders 去重", a["senders"] == ["测试用户"])
    check("event_key 稳定", a["event_key"] == b["event_key"] and len(a["event_key"]) == 32)
    check("上下文含通用字段",
          all(k in a for k in ("bot_id", "bot_name", "chat_name", "chat_type",
                               "parts", "decision", "route", "ts")))
    check("上下文不含业务字段",
          not any(k in a for k in ("delta", "total", "emotion", "情绪")))


def test_discovery_and_binding():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "bots"
        d = _make(root, BOT, "cap-a")
        _make(root, OTHER, "cap-b")
        caps = Capabilities(root)
        info = caps.describe()
        check("发现两个能力包", len(info["capabilities"]) == 2)
        check("无加载错误", info["errors"] == [])

        check("别人的机器人不触发", caps.emit("bot.replied", _ctx(BOT + "x"), wait=True) == 0)
        check("其它事件不触发", caps.emit("other.event", _ctx(), wait=True) == 0)
        check("匹配的机器人触发 1 个", caps.emit("bot.replied", _ctx(), wait=True) == 1)
        check("只调用了本机器人的包", len(_calls(d)) == 1)
        check("载荷正确", _calls(d)[0]["reply"] == "hello"
              and _calls(d)[0]["bot"] == BOT)


def test_disabled_broken_and_raising():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "bots"
        good = _make(root, BOT, "good")
        _make(root, BOT, "disabled", enabled="false")
        _make(root, BOT, "no-entry", body=None)
        _make(root, BOT, "bad-callable", body="def nothing(ctx):\n    pass\n")
        _make(root, "非法 目录", "bad-id")
        caps = Capabilities(root)
        info = caps.describe()
        check("enabled=false 未加载",
              "disabled" not in [c["name"] for c in info["capabilities"]])
        check("坏包被记录但不阻断", len(info["errors"]) >= 3)
        check("好包仍可用", caps.emit("bot.replied", _ctx(), wait=True) == 1)
        check("好包被调用", len(_calls(good)) == 1)

        boom = _make(root, BOT, "boom", body="def on_event(ctx):\n    raise RuntimeError('boom')\n")
        caps2 = Capabilities(root)
        check("异常包不冒泡", caps2.emit("bot.replied", _ctx(), wait=True) == 2)
        check("异常包执行过", not (boom / "calls.jsonl").exists())


def test_empty_root():
    with tempfile.TemporaryDirectory() as td:
        caps = Capabilities(Path(td) / "nothing")
        check("目录不存在时安全返回", caps.emit("bot.replied", _ctx(), wait=True) == 0)
        check("describe 无错误", caps.describe()["errors"] == [])


def main():
    print("— 通用能力钩子层 —")
    test_reply_context()
    test_discovery_and_binding()
    test_disabled_broken_and_raising()
    test_empty_root()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
