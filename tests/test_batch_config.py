"""消息合并参数（bot.batch）测试：夹逼 / 写回不破坏注释 / 适配器热同步。

跑法：python tests/test_batch_config.py
不连 Obsidian、不调模型、不接微信；只在临时目录里改写 settings.yaml 的副本。
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "adapter"))

import yaml

from app.core import config as C
from wx_adapter import Buffer

checks = 0


def ok(msg):
    global checks
    checks += 1
    print(f"  ✓ {msg}")


def main():
    real = ROOT / "config" / "settings.yaml"
    tmp = Path(tempfile.mkdtemp()) / "settings.yaml"
    shutil.copy(real, tmp)

    # 1) 缺项取默认、超界夹逼、非数字报错
    assert C.clamp_batch({}) == C.BATCH_DEFAULTS
    assert C.clamp_batch({"silence": 0.1, "max_wait": 999, "max_items": 999}) == {
        "silence": 0.5, "max_wait": 120.0, "max_items": 50}
    assert C.clamp_batch({"silence": 20, "max_wait": 5, "max_items": 3})["max_wait"] == 20.0
    try:
        C.clamp_batch({"silence": "abc"})
    except ValueError:
        pass
    else:
        raise AssertionError("非数字应当报错，不能静默变默认值")
    ok("夹逼 / 封顶不短于静默 / 非数字报错")

    # 2) 写回：值正确、其它内容（含注释）不动、重复保存幂等
    saved = C.save_batch_config({"silence": 5, "max_wait": 9, "max_items": 6}, path=tmp)
    assert saved == {"silence": 5.0, "max_wait": 9.0, "max_items": 6}
    first = tmp.read_text(encoding="utf-8")
    C.save_batch_config({"silence": 5, "max_wait": 9, "max_items": 6}, path=tmp)
    second = tmp.read_text(encoding="utf-8")
    assert first == second, "重复保存不是幂等的（会不断追加 batch 段或注释）"
    assert second.count("batch:") == 1, "batch 段重复"
    assert "# Obsidian（设置 > Obsidian 链接状态）" in second, "其它段落的注释被破坏"
    body = yaml.safe_load(second)
    assert body["bot"]["batch"] == {"silence": 5.0, "max_wait": 9.0, "max_items": 6}
    assert body["bot"]["adapter"]["enabled"] is True, "bot.adapter 段被写坏"
    ok("写回只动 bot.batch，其它注释与段落完好且幂等")

    # 3) 首次写入：文件里没有 batch 段时要能补出来
    bare = Path(tempfile.mkdtemp()) / "settings.yaml"
    bare.write_text("bot:\n  enabled_adapters: [\"web\"]\n\napp:\n  port: 8080\n",
                    encoding="utf-8")
    C.save_batch_config({"silence": 8, "max_wait": 15, "max_items": 10}, path=bare)
    b2 = yaml.safe_load(bare.read_text(encoding="utf-8"))
    assert b2["bot"]["batch"] == {"silence": 8.0, "max_wait": 15.0, "max_items": 10}
    assert b2["app"]["port"] == 8080, "补写 batch 时踩坏了后面的顶层段"
    ok("缺少 batch 段时自动补写，不影响后续顶层段")

    # 4) get_batch_config 读的是 settings.yaml 的 bot.batch，缺省回落到默认
    old_raw = C._raw
    try:
        C._raw = {"bot": {"batch": {"silence": 3, "max_wait": 3, "max_items": 4}}}
        assert C.get_batch_config() == {"silence": 3.0, "max_wait": 3.0, "max_items": 4}
        C._raw = {"bot": {}}
        assert C.get_batch_config() == C.BATCH_DEFAULTS
    finally:
        C._raw = old_raw
    ok("get_batch_config 读配置，缺省回落 7 / 12 / 12")

    # 5) 适配器热同步：合法值生效，非法值忽略，封顶不短于静默
    buf = Buffer(lambda chat, items: None)
    buf.apply({"silence": 3, "max_wait": 10, "max_items": 5})
    assert (buf.wait, buf.max_wait, buf.max_items) == (3.0, 10.0, 5)
    buf.apply({"silence": 30, "max_wait": 5, "max_items": 2})
    assert buf.max_wait == 30.0, "封顶比静默短时应当抬到静默值"
    before = (buf.wait, buf.max_wait, buf.max_items)
    buf.apply({"silence": "x", "max_wait": None, "max_items": ""})
    assert (buf.wait, buf.max_wait, buf.max_items) == before, "非法值不该改动参数"
    buf.apply(None)
    buf.apply({})
    ok("Buffer.apply 热同步：生效 / 夹逼 / 非法值忽略")

    print(f"\n消息合并参数测试全部通过 ✅（{checks} 项）")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print(f"\n✗ 断言失败：{e}")
        sys.exit(1)
