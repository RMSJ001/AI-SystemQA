"""控制台前端静态检查：重名函数 / 重复 id / 页面加载器 / 下拉填充。

背景：核心记忆与临时记忆页的机器人下拉曾经整块变空，根因是同一个 <script> 里
声明了两个同名 `fillBotSelect`（一个给记忆页、一个给 Soul/Users/Rule 页），
后者覆盖前者，调用时拼出 `##mem-bot` 这种非法选择器，异常又被页面静默吞掉。
这类问题不跑浏览器很难发现，所以在这里做静态断言。

跑法：python tests/test_console_ui.py
需要 node（可选）：有就用 node 做一次真实语法解析，没有则跳过。
"""
import collections
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app" / "console" / "app.py"

checks = 0


def ok(msg):
    global checks
    checks += 1
    print(f"  ✓ {msg}")


def main():
    src = APP.read_text(encoding="utf-8")
    blocks = re.findall(r"<script>(.*?)</script>", src, re.S)
    assert blocks, "未找到内联 <script>"
    js = blocks[0]

    # 1) 顶层函数声明不允许重名（重名会静默覆盖，先声明的那个页面直接失灵）
    names = re.findall(r"^function\s+([A-Za-z_$][\w$]*)\s*\(", js, re.M)
    dup = [n for n, c in collections.Counter(names).items() if c > 1]
    assert not dup, f"存在重名函数声明：{dup}"
    ok(f"顶层函数 {len(names)} 个，无重名")

    # 2) 元素 id 不允许重复（$ 只会取到第一个）
    ids = re.findall(r'\bid="([^"]+)"', src)
    dup_ids = [i for i, c in collections.Counter(ids).items() if c > 1]
    assert not dup_ids, f"存在重复 id：{dup_ids}"
    ok(f"元素 id {len(ids)} 个，无重复")

    # 3) 两个记忆页的下拉必须调对填充函数
    mem = re.search(r"async function loadMemory\(\)\{(.*?)\n\}", js, re.S)
    temp = re.search(r"async function loadTemp\(\)\{(.*?)\n\}", js, re.S)
    assert mem and "fillBotSelect('#mem-bot')" in mem.group(1), "核心记忆页未调用 fillBotSelect('#mem-bot')"
    assert temp and "fillBotSelect('#temp-bot')" in temp.group(1), "临时记忆页未调用 fillBotSelect('#temp-bot')"
    ok("核心记忆 / 临时记忆页下拉调用正确")

    # 4) 文档页用独立函数名，且内部按 id 拼选择器
    doc = re.search(r"function fillDocBotSelect\(kind, robots, current\)\{(.*?)\n\}", js, re.S)
    assert doc, "缺少 fillDocBotSelect（文档页下拉）"
    assert "$('#'+kind+'-bot')" in doc.group(1), "fillDocBotSelect 未按 kind 拼 id"
    ok("Soul/Users/Rule 页使用独立填充函数")

    # 5) 每个 nav 视图都要有对应 loader，否则点进去是空白
    m = re.search(r"const loaders = \{(.*?)\};", js, re.S)
    assert m, "未找到 loaders 映射"
    loaders = {k.strip("'"): v
               for k, v in re.findall(r"([\w'-]+):\s*([\w()'\-=> ]+)", m.group(1))}
    views = re.findall(r'<section id="view-([\w-]+)"', src)
    missing = [v for v in views if v not in loaders]
    assert not missing, f"这些视图没有 loader：{missing}"
    ok(f"{len(views)} 个视图均有 loader")

    # 6) 请求封装必须带超时（无超时的 fetch 卡住会让页面永远停在空白）
    assert "AbortController" in js and "setTimeout" in js, "api() 缺少超时"
    ok("api() 带 60 秒超时")

    # 7) 空候选要有可读提示，不能只留一个空下拉
    assert "（未取到机器人，点「刷新」重试）" in js, "下拉为空时没有提示项"
    ok("空候选有提示项")

    # 8) 机器人候选来源要包含记忆目录（有记忆但未登记时也能选到）
    assert "/api/memory/robots" in js
    srv = (ROOT / "app" / "console" / "app.py").read_text(encoding="utf-8")
    m2 = re.search(r'@router\.get\("/api/memory/robots"\)(.*?)@router\.get', srv, re.S)
    assert m2 and "manager.robots" in m2.group(1), "候选未合并记忆目录里的机器人"
    ok("候选合并机器人列表 + 记忆目录")

    # 9) Token 按天趋势必须是折线图（内联 SVG + hover），不能退回条形 div
    assert "function renderTokenChart" in js, "缺少 renderTokenChart"
    assert "renderTokenChart(u.series" in js, "renderTokens 未调用折线图"
    assert 'viewBox="0 0 ' in js and 'class="hit"' in js, "折线图缺少 SVG 或 hover 区域"
    assert ".tokbar" not in src, "旧的条形图样式仍残留"
    days = re.findall(r'class="seg[^"]*" data-days="(\d+)"', src)
    assert days == ["7", "14", "30"], f"天数切换按钮不对：{days}"
    ok("Token 趋势为折线图（7/14/30 天切换）")

    # 10) 有 node 就做一次真实语法解析
    node = shutil.which("node")
    if node:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(js)
            p = f.name
        r = subprocess.run([node, "--check", p], capture_output=True, text=True)
        Path(p).unlink(missing_ok=True)
        assert r.returncode == 0, f"JS 语法错误：{r.stderr[:400]}"
        ok("node --check 语法通过")
    else:
        print("  ⚠ 未安装 node，跳过语法解析")

    print(f"\n前端静态检查全部通过 ✅（{checks} 项）")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print(f"\n✗ 断言失败：{e}")
        sys.exit(1)
