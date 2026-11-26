"""回复率自检：定位「设了 50% 却每次都回」到底卡在哪一步。

用法（在源码树或离线包根目录，任选其一）：
    python tools\\diagnose_reply.py                       # 源码树
    runtime\\console\\python.exe tools\\diagnose_reply.py # 离线包自带 Python
    runtime\\console\\python.exe diagnose_reply.py        # 把本文件拷到包根也行

只读，不改任何配置、不调模型、不发消息。会同时探测本机 :8080（没起就跳过）。
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
# import app 会初始化项目的 logging，压掉 INFO 噪声（尤其每次读 vault 的 httpx 日志）
logging.disable(logging.INFO)


def find_root() -> Path:
    here = Path(__file__).resolve()
    cands = [here.parent, here.parent.parent, Path.cwd(), Path.cwd().parent]
    for c in cands:
        if (c / "app" / "bot" / "group_reply.py").is_file():
            return c
    return Path.cwd()


ROOT = find_root()
sys.path.insert(0, str(ROOT))


def line(title=""):
    print("\n" + "=" * 72)
    if title:
        print(title)
        print("-" * 72)


def read_yaml(name):
    p = ROOT / "config" / name
    if not p.is_file():
        return {}
    try:
        import yaml
        return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except ImportError:
        # 没有 PyYAML 时做个最小解析，够看这几个标量字段
        out, key = {}, None
        for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if s.startswith("- id:"):
                out.setdefault("items", []).append({})
            elif ":" in s and not s.startswith("#") and out.get("items"):
                k, v = s.split(":", 1)
                out["items"][-1][k.strip()] = v.strip()
        return out


def probe_http(path):
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open("http://127.0.0.1:8080" + path, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


line("3B AI · 回复率自检")
print("包根:", ROOT)
print("Python:", sys.version.split()[0], "|", sys.executable)

g = read_yaml("chat_groups.yaml")
robots = read_yaml("chat_robots.yaml")
groups = (g or {}).get("groups") or (g or {}).get("items") or []
rbs = (robots or {}).get("robots") or (robots or {}).get("items") or []

line("① 磁盘上的生效配置")
if not groups:
    print("  !! 没读到 config/chat_groups.yaml 的群条目")
for x in groups:
    print("  群:", x.get("group_name"))
    for k in ("reply_probability", "accept_all", "at_reply", "rule_reply",
              "rule_ignore_probability", "rule_trigger"):
        print(f"    {k:26} = {x.get(k)}")
for x in rbs:
    print(f"  机器人 {x.get('name')}: dm_reply_probability = {x.get('dm_reply_probability')}")

try:
    from app.bot.runtime import detect_chat_type
    from app.bot.router import Router
    from app.bot.group_profiles import GroupProfiles
except Exception as e:
    print("\n  !! 无法导入 app 包，后续判定检查跳过:", e)
    detect_chat_type = None

if detect_chat_type:
    router = Router()
    isg = router.is_group
    name = str((groups[0].get("group_name") if groups else "") or "3B").strip()

    line("② 会话类型判定（最关键：判成私聊就完全绕过群聊策略）")
    cases = [
        ("适配器正确上报群 wxid", {"name": name, "is_group": True, "type": "group"}),
        ("适配器没认出群(保守报私聊)", {"name": name, "is_group": False, "type": "private"}),
        ("老适配器不上报类型", {"name": name}),
        ("会话名与群表对不上", {"name": name + " X", "is_group": False, "type": "private"}),
    ]
    for label, chat in cases:
        print(f"  {label:30} -> {detect_chat_type(chat, isg)}")
    print("  注意：适配器总是上报 bool is_group，所以「按群表名字兜底」只在完全不上报时才生效。")

    line("③ 同一条普通闲聊，两种分支的判定")
    robot = None
    for x in rbs:
        robot = router.robot(str(x.get("name") or ""))
        if robot:
            break
    if robot is None:
        try:
            robot = router.robots.list()[0]
        except Exception:
            robot = {"id": "", "name": "?", "dm_reply_probability": 100}
    msg = "今天天气不错"
    for t in ("group", "private"):
        route = router.resolve(robot.get("id", ""), name, t)
        d = router.decide(route, msg)
        print(f"  chat_type={t:8} reply={str(d.get('reply')):5} "
              f"prob={d.get('reply_probability')} | {str(d.get('reason'))[:70]}")

    line("④ accept_all=true 时的 50% 掷点（20 条普通群消息）")
    route = router.resolve(robot.get("id", ""), name, "group")
    hits = sum(router.decide(route, msg)["reply"] for _ in range(20))
    print(f"  回复 {hits}/20 条（期望约 10；每次运行会波动）")
    if hits == 20:
        print("  !! 20/20 全回：检查是不是 reply_probability 被写成 100，"
              "或者消息被判成私聊")
    if hits == 0:
        print("  !! 0/20：accept_all 没生效，或群条目没被 resolve 命中（群名/robot 不匹配）")

    line("⑤ 100% 通道对照（这些消息本来就不受 50% 约束）")
    row = {k: (groups[0].get(k) if groups else None) for k in
           ("reply_probability", "accept_all", "at_reply", "rule_reply",
            "rule_ignore_probability", "rule_trigger")}
    from app.bot.group_reply import decide_reply
    kws = []
    try:
        doc = router.docs.get("rule", str(row.get("rule_trigger") or ""))
        from app.bot.group_reply import parse_rule_triggers
        kws = parse_rule_triggers(doc)
    except Exception:
        pass
    print("  Rule 触发词:", kws or "（未读到 / 未配置）")
    rname = str(robot.get("name") or "")
    for m in (msg, f"@{rname} 你好", "我要抽奖", "/status"):
        d = decide_reply(row, m, robot_name=rname, rule_keywords=kws,
                         rule_doc_found=bool(kws))
        print(f"  {m[:26]!r:32} reply={str(d['reply']):5} "
              f"bypass={str(d['bypass_probability']):5} | {d['reason'][:52]}")

line("⑥ 本机 :8080 运行时（没起就跳过）")
try:
    v = probe_http("/api/version")
    print(f"  版本 {v.get('version')} / build {v.get('build')} / {v.get('channel')}")
    print("  包根:", (v.get("paths") or {}).get("root"))
    cg = probe_http("/api/chat/groups")
    print("  控制台读的配置路径:", cg.get("path"))
    for x in cg.get("groups", []):
        print("   ", {k: x.get(k) for k in
                      ("group_name", "reply_probability", "accept_all", "at_reply")})
    st = probe_http("/api/bot/runtime")
    print("  机器人状态:", st.get("state"))
    for e in (st.get("events") or [])[:8]:
        print(f"    [{e.get('time')}] {e.get('kind')}: {str(e.get('text'))[:100]}")
    print("  提示：新版事件里带「｜判定：...」，能直接看出每次为什么回。")
except Exception as e:
    print("  :8080 未响应:", type(e).__name__, str(e)[:80])

line("结论速查")
print("  A. 事件显示「私聊（…）· 回复概率 100%」→ 适配器把群报成私聊，群聊 50% 被绕过")
print("  B. 事件显示「被 @ 提及」/「命中 Rule 规则」→ 设计上就是 100%，不受概率约束")
print("  C. 控制台主聊天框发消息 / 私聊窗口发消息 → 本来就不走群聊策略")
print("  D. 配置里 reply_probability=100 或 accept_all=false → 保存没落盘或改错了副本")
print("  E. 以上都不是，且普通群消息仍 20/20 全回 → 把本脚本输出发回排查")
print()
