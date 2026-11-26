"""Token 用量统计测试：估算 / 累计 / 按天剪枝 / 缺 usage 时回退估算。

跑法：python tests/test_token_usage.py
不调用任何模型、不连 Obsidian；用量文件写到临时目录。
"""
import asyncio
import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models import usage
from app.models.client import ModelClient

checks = 0


def ok(msg):
    global checks
    checks += 1
    print(f"  ✓ {msg}")


def main():
    tmp = Path(tempfile.mkdtemp()) / "token_usage.json"
    old_path = usage.DATA_PATH
    usage.DATA_PATH = tmp
    try:
        # 1) 估算规则：中文 1 字 ≈ 1 token，英文 4 字符 ≈ 1 token
        assert usage.estimate_tokens("你好世界") == 4
        assert usage.estimate_tokens("abcdefgh") == 2
        assert usage.estimate_tokens("") == 0
        ok("estimate_tokens：CJK 按字、ASCII 按 4 字符")

        # 2) 记录 + 汇总：今日 / 累计 / 按供应商
        usage.record("deepseek", "qwen3.8-max", 100, 40)
        usage.record("deepseek", "qwen3.8-max", 30, 10)
        usage.record("other", "gpt-x", 5, 5, estimated=True)
        s = usage.snapshot(7)
        assert s["today"] == {"prompt": 135, "completion": 55, "calls": 3, "total": 190}, s["today"]
        assert s["total"]["total"] == 190 and s["week"]["calls"] == 3
        assert s["estimated_week"] == 1
        names = [p["provider"] for p in s["providers"]]
        assert names[0] == "deepseek" and set(names) == {"deepseek", "other"}
        assert s["providers"][0]["total"] == 180
        assert len(s["series"]) == 7 and s["series"][-1]["date"] == date.today().isoformat()
        ok("record / snapshot：今日、累计、按供应商、按天序列")

        # 3) 跨天累计 + 90 天剪枝
        data = json.loads(tmp.read_text(encoding="utf-8"))
        old_day = (date.today() - timedelta(days=200)).isoformat()
        data["days"][old_day] = {"prompt": 9, "completion": 9, "calls": 1, "providers": {}}
        data["days"][(date.today() - timedelta(days=1)).isoformat()] = {
            "prompt": 10, "completion": 0, "calls": 1, "providers": {}}
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        usage.record("deepseek", "qwen3.8-max", 0, 0)      # 触发剪枝
        data2 = json.loads(tmp.read_text(encoding="utf-8"))
        assert old_day not in data2["days"], "超过 90 天的数据没有剪掉"
        assert (date.today() - timedelta(days=1)).isoformat() in data2["days"]
        s2 = usage.snapshot(7)
        assert s2["total"]["prompt"] == 145, s2["total"]      # 昨日 10 条也算进累计
        assert s2["week"]["prompt"] == 145, s2["week"]
        ok("跨天累计正确，超 90 天的旧数据被剪枝")

        # 4) 坏文件不炸（进程被杀留下半截 JSON 的场景）
        tmp.write_text("{ not json", encoding="utf-8")
        assert usage.snapshot(7)["total"]["calls"] == 0
        usage.record("x", "y", 1, 1)
        assert usage.snapshot(7)["total"]["calls"] == 1
        ok("用量文件损坏时回退为空并自动重建")

        # 5) 客户端：接口没给 usage 时按字数估算并标 estimated
        tmp.unlink(missing_ok=True)
        mc = ModelClient()
        msgs = [{"role": "user", "content": "你好"}]
        asyncio.run(mc._record_usage({"name": "deepseek", "model": "qwen3.8-max"},
                                     "deepseek", msgs, "好的", {}))
        s3 = usage.snapshot(1)
        assert s3["today"]["prompt"] == 2 and s3["today"]["completion"] == 2, s3["today"]
        assert s3["estimated_week"] == 1, "缺 usage 时应当标记估算"
        # 接口给了 usage 就用真值，不再估算
        asyncio.run(mc._record_usage({"name": "deepseek", "model": "qwen3.8-max"},
                                     "deepseek", msgs, "好的",
                                     {"prompt_tokens": 1000, "completion_tokens": 200}))
        s4 = usage.snapshot(1)
        assert s4["today"]["prompt"] == 1002 and s4["today"]["completion"] == 202
        assert s4["estimated_week"] == 1, "真实 usage 不应计入估算次数"
        ok("客户端优先用 usage，缺失才估算并标记")

        # 6) mock 供应商不写统计（离线回声不消耗 token）
        before = tmp.read_text(encoding="utf-8")
        mc2 = ModelClient()
        mc2.registry = type("R", (), {
            "active": "mock",
            "providers": {"mock": {"name": "mock", "type": "mock", "model": "mock"}},
        })()
        out = asyncio.run(mc2.chat([{"role": "user", "content": "hi"}]))
        assert out.startswith("[mock:mock] 收到：hi")
        assert tmp.read_text(encoding="utf-8") == before, "mock 调用不该写用量文件"
        ok("mock 供应商调用不消耗也不记账")
    finally:
        usage.DATA_PATH = old_path

    print(f"\nToken 用量统计测试全部通过 ✅（{checks} 项）")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print(f"\n✗ 断言失败：{e}")
        sys.exit(1)
