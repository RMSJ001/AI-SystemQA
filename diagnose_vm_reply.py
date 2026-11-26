"""VM 专用 · 回复率根因诊断（纯标准库，不 import app、不依赖 Obsidian、不调模型）。

用法：把本文件放到 3B 离线包根目录（和 3bctl.ps1 / start.bat 同级），在 VM 上执行：

    runtime\\console\\python.exe diagnose_vm_reply.py

会打印一份报告，并在同目录写出 UTF-8 文件 vm_reply_report.txt（避免中文控制台乱码）。
只读：不改配置、不发消息、不写记忆。:8080 没起时仍会输出磁盘配置与文件版本检查。
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent
PORT = os.environ.get("3B_PORT", "8080")
BASE = f"http://127.0.0.1:{PORT}"
OUT = ROOT / "vm_reply_report.txt"
LINES: list[str] = []


def say(s: str = "") -> None:
    print(s)
    LINES.append(s)


def line(title: str = "") -> None:
    say("\n" + "=" * 72)
    if title:
        say(title)
        say("-" * 72)


def http(path: str, payload: dict | None = None, timeout: float = 4.0):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers)
    with op.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def read(path: str) -> str:
    p = ROOT / path
    if not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def yaml_scalar(text: str, key: str) -> str:
    m = re.search(rf"(?m)^\s*{re.escape(key)}\s*:\s*(.+?)\s*$", text)
    return m.group(1).strip() if m else "(未读到)"


line("3B · VM 回复率根因诊断")
say(f"时间: {datetime.now():%Y-%m-%d %H:%M:%S}")
say(f"包根: {ROOT}")
say(f"探测: {BASE}")

# ---------- 1. 版本 / 代码 / 规约 ----------
line("① 版本与文件同步状态")
try:
    v = http("/api/version")
    say(f"  /api/version : version={v.get('version')} build={v.get('build')} "
        f"channel={v.get('channel')}")
    say(f"  服务包根     : {(v.get('paths') or {}).get('root')}")
except Exception as e:
    say(f"  /api/version 不可达: {type(e).__name__}: {str(e)[:80]}")

rt = read("app/bot/runtime.py")
say(f"  runtime.py 含「｜判定：」(15:23 后新包) : {'｜判定：' in rt}")
say(f"  runtime.py 含群被报私聊的 warn     : {'上报为私聊' in rt}")
rule = read("vault/WechatBot-KB/Rule/野生系统-Rule.md")
say(f"  vault Rule 含「Rule 2.5」(19:42 新规约): {'Rule 2.5' in rule}")
say("  ↑ 若这两项为 False，VM 上是旧副本，本机改过的东西还没生效。")

# ---------- 2. 生效配置 ----------
line("② 生效配置（磁盘 + 运行时）")
gtext = read("config/chat_groups.yaml")
rtext = read("config/chat_robots.yaml")
say("  磁盘 config/chat_groups.yaml:")
for k in ("group_name", "reply_probability", "accept_all", "at_reply",
          "rule_reply", "rule_ignore_probability", "rule_trigger"):
    say(f"    {k:26} = {yaml_scalar(gtext, k)}")
say(f"  磁盘 chat_robots.yaml dm_reply_probability = {yaml_scalar(rtext, 'dm_reply_probability')}")
say("  （私聊概率 100 = 一旦被判成私聊就必定回复，群聊 50% 完全绕过）")
try:
    cg = http("/api/chat/groups")
    say(f"  控制台实际读的配置文件: {cg.get('path')}")
    for x in cg.get("groups", []):
        say("    " + ", ".join(f"{k}={x.get(k)}" for k in
                              ("group_name", "reply_probability", "accept_all", "at_reply")))
except Exception as e:
    say(f"  /api/chat/groups 不可达: {type(e).__name__}")

# ---------- 3. 运行时事件：按判定原因归类 ----------
line("③ 最近运行时事件 · 每条回复到底走了哪条通道")
events = []
try:
    st = http("/api/bot/runtime")
    events = st.get("events") or []
    say(f"  机器人状态: {st.get('state')}  事件条数: {len(events)}")
    say(f"  统计: {json.dumps(st.get('stats') or {}, ensure_ascii=False)}")
except Exception as e:
    say(f"  /api/bot/runtime 不可达: {type(e).__name__}: {str(e)[:80]}")

buckets: Counter = Counter()
samples: dict[str, str] = {}
for e in events:
    text = str(e.get("text") or "")
    kind = str(e.get("kind") or "")
    m = re.search(r"｜判定：(.+)$", text)
    reason = m.group(1).strip() if m else text
    if kind == "warn" and "私聊" in text:
        key = "[WARN] 群被适配器上报成私聊"
    elif kind == "ignore":
        key = "未回复（掷点未过 / 门禁未过）"
    elif "私聊" in reason and "回复概率" in reason:
        key = "私聊通道 100%（群策略被绕过）"
    elif "被 @" in reason or "被 @ 提及" in reason:
        key = "被@ → 100%"
    elif "Rule 规则" in reason:
        key = "命中 Rule → 100%"
    elif "固定回复" in reason:
        key = "命中固定回复 → 100%"
    elif "通过回复概率" in reason:
        key = "群聊掷点通过 → 回复（受 50% 约束）"
    elif kind == "reply":
        key = "其它回复（旧包无判定原因）"
    else:
        key = f"[{kind}] 其它"
    buckets[key] += 1
    samples.setdefault(key, text[:160])

if events:
    for k, n in buckets.most_common():
        say(f"  {n:3} × {k}")
        say(f"        例: {samples.get(k, '')[:150]}")
else:
    say("  （无事件：机器人没运行、或控制台重启过导致事件队列被清空）")

# ---------- 4. 纯试算 ----------
line("④ 判定试算（不调模型）")
try:
    cg = http("/api/chat/groups")
    row = (cg.get("groups") or [{}])[0]
    rb = (cg.get("robots") or [{}])[0]
    body = {"group_name": row.get("group_name", "3B"),
            "robot": row.get("robot", ""),
            "robot_name": rb.get("name", ""),
            "content": "昂 改了个bug"}
    hits, reasons = 0, Counter()
    for _ in range(20):
        d = http("/api/chat/groups/decide", body).get("decision") or {}
        hits += 1 if d.get("reply") else 0
        r = str(d.get("reason") or "")
        reasons["通过概率" if "通过回复概率" in r else
                "未过概率" if "未通过回复概率" in r else
                "被@100%" if "被 @" in r else
                "Rule100%" if "Rule 规则" in r else "其它"] += 1
    say(f"  群判定 20 次: 回复 {hits}/20，分布 {dict(reasons)}")
    for t in ("group", "private"):
        got = []
        for _ in range(4):
            b = {"robot_name": rb.get("name", ""), "chat_name": row.get("group_name", "3B"),
                 "chat_type": t, "content": "昂 改了个bug"}
            try:
                d = http("/api/bot/preview", b).get("decision") or {}
                got.append(f"{d.get('reply')}/{str(d.get('reason'))[:34]}")
            except Exception as ex:
                got.append(f"ERR {type(ex).__name__}")
        say(f"  chat_type={t:8}: " + " | ".join(got))
except Exception as e:
    say(f"  试算跳过: {type(e).__name__}: {str(e)[:100]}")

# ---------- 5. 结论 ----------
line("⑤ 自动结论")
if buckets.get("私聊通道 100%（群策略被绕过）", 0) or buckets.get("[WARN] 群被适配器上报成私聊", 0):
    say("  >>> 根因：适配器把群聊上报成私聊 → 走私聊 dm_reply_probability=100，")
    say("      群聊的 50% / 接收所有消息 / @ / Rule 门禁整体被绕过，所以每条都回。")
    say("      止血：把 config/chat_robots.yaml 的 dm_reply_probability 改成 50（会同时影响真私聊）。")
    say("      根治：让适配器正确上报群 wxid，或改判定语义（群表登记的会话按群策略判）。")
elif buckets.get("被@ → 100%", 0) >= 3 or buckets.get("命中 Rule → 100%", 0) >= 3:
    say("  >>> 这些回复落在 @ / Rule 的 100% 通道，本来就不受 50% 约束。")
    say("      请用不带 @、不含触发词（我要抽奖 / /status 等）的普通消息测。")
elif buckets.get("其它回复（旧包无判定原因）", 0):
    say("  >>> VM 上是旧版 runtime.py（没有判定原因日志）。先把 17:38 之后的新包代码同步过去。")
elif buckets.get("群聊掷点通过 → 回复（受 50% 约束）", 0) and buckets.get("未回复（掷点未过 / 门禁未过）", 0):
    say("  >>> 有回也有不回，50% 判定正常工作；你只看到了回的那些，属观察偏差。")
else:
    say("  >>> 证据不足。请把本报告连同 VM 的 console.out.log / console.err.log 一起发回。")
say("  另：截图里「叮」后面仍有三段吐槽 → VM 的 vault Rule 副本还没同步 19:42 的 Rule 2.5。")
say("")

try:
    OUT.write_text("\n".join(LINES) + "\n", encoding="utf-8")
    print(f"\n报告已写入: {OUT}")
except Exception as e:
    print(f"\n报告写文件失败: {e}")
