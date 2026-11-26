"""冒烟测试：跑通主链路（无需任何密钥，使用 mock 模型）。

注意：长期记忆真源已改为 Obsidian vault；本测试只验证「对话 -> 临时记忆流水」
这条不依赖外部服务的链路。完整记忆层逻辑见 tests/test_obsidian_memory.py。
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bot.engine import ChatEngine
from app.memory.manager import MemoryManager
from app.memory.temp_memory import TempMemory
from app.models.registry import registry


async def main():
    # 用隔离的临时目录跑，避免冒烟测试往真实 vault 的 Temporary memory 写流水
    with tempfile.TemporaryDirectory() as td:
        mgr = MemoryManager(temp=TempMemory(base_dir=td))
        engine = ChatEngine(manager_instance=mgr)
        # 冒烟测试要求「零密钥可跑」，所以显式指定 mock 供应商，不依赖当前激活项
        # （settings.yaml 的 models.active 可能已被切到 deepseek 等真实模型）。
        assert "mock" in registry.list(), f"缺少 mock 供应商: {registry.list()}"
        print("✓ 当前激活 =", registry.active, "| 可选:", registry.list())

        reply = await engine.chat("smoke-session", "你好，这是骨架测试", provider="mock")
        assert reply and "你好" in reply, f"回复异常: {reply}"
        print("✓ 对话返回:", reply)

        # 长期真源 = Obsidian；临时记忆是本地流水
        lines = engine.manager.temp.lines("smoke-session")
        assert len(lines) >= 2, f"临时记忆未写入: {lines}"
        assert any("[user]" in x for x in lines) and any("[assistant]" in x for x in lines)
        print(f"✓ 临时记忆流水 = {len(lines)} 行（user + assistant）")

        st = engine.manager.status()
        assert st["source"] == "obsidian", f"长期真源配置异常: {st['source']}"
        assert st["paths"]["permanent"] == "3B-Memory/Permanent memory", st["paths"]
        print("✓ 长期真源 =", st["source"], "| 核心目录 =", st["paths"]["permanent"])
        print("✓ 临时目录 =", st["paths"]["temporary"], "| 注入 =", st["rules"]["injection"])
        engine.manager.temp.clear("smoke-session")

    # 热切换（仅在进程内生效；控制台重启后会回到 settings.yaml 的 models.active）
    original = registry.active
    try:
        registry.set_active("mock")
        print("✓ 热切换模型供应商 ->", registry.active)
    except Exception as e:  # noqa
        print("⚠ 切换供应商:", e)
    finally:
        registry.set_active(original)

    print("\n主链路跑通 ✅")


if __name__ == "__main__":
    asyncio.run(main())
