"""情绪值账本查看器（2026-11-10 规范化）。

只读 SQLite，全量原子重写**唯一一份**文档：

    <主目录>/情绪值账本.md

主目录优先级：环境变量 3B_VAULT_PATH（bat / 触发词自动刷新会设）
＞ 包根 view_emotion.path（一行路径）＞ 内置默认 WechatBot-KB/Rule。
渲染逻辑复用能力包的 ledger_doc.py，与每笔账后的实时写入完全一致。

不再生成 情绪值报告.md、每人档案、_情绪值账本.md 标记块，
也不再读写 野生系统-User.md（该文件回归「写 User 习惯」用途）。
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BOT_ID = "e83ead35545d"
DB = ROOT / "data" / "bots" / BOT_ID / "emotion_ledger.db"
CAP_DIR = ROOT / "bots" / BOT_ID / "emotion_ledger"


def load_doc():
    """按文件路径加载能力包的唯一渲染器（本脚本不是包，不能相对导入）。"""
    p = CAP_DIR / "ledger_doc.py"
    if not p.is_file():
        raise SystemExit(f"ERROR: 找不到渲染器 {p}")
    spec = importlib.util.spec_from_file_location("_3b_emotion_ledger_doc", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    # 双击 bat 手动刷新时控制台可能是 GBK，打印含 emoji 的昵称（Ken Zhuo🌈）
    # 会抛 UnicodeEncodeError 导致刷新失败；只放宽错误处理，不改编码，中文不乱码。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    mod = load_doc()
    override = os.environ.get("3B_VAULT_PATH", "").strip()
    if override:
        target = Path(override.strip('"').strip("'"))
        source = "环境变量 3B_VAULT_PATH"
    else:
        target = mod.target_dir(ROOT, {})
        source = (f"包根 {mod.HINT_NAME}"
                  if mod.hint_dir(ROOT) else "内置默认主目录")

    text = mod.render(DB)
    written = mod.write_text(target, text)

    print("OK - 情绪值账本已刷新")
    print("   文件:  ", written)
    print("   主目录:", target, f"（来源：{source}）")
    print("   真源:  ", DB, "found" if DB.is_file() else "尚未生成")
    print("   内容:  ", mod.TITLE, "/ 两列表")
    for ln in text.splitlines():
        if ln.startswith("|"):
            print("   ", ln)


if __name__ == "__main__":
    main()
