"""总控台 · FastAPI 路由 + 轻前端 dashboard。

设计原则（对齐"轻"）：单文件 HTML、内联 CSS/JS、零外部依赖；
左侧一级菜单：总控台 / Chat Bot Rule / Memory System / 设置；
四个可展开的一级菜单：
  - 总控台：系统概览（状态卡片 + 最近对话事件） / 机器人运行状态（Start / Stop / 心跳 / 事件）
  - Chat Bot Rule：机器人列表 / 用户列表 / 群消息列表 / Rule 管理
      机器人列表 = 机器人名字（微信昵称） -> 应用程序 / Soul 的登记表（config/chat_robots.yaml），
                   应用程序当前只有微信；登记项并入 Soul/Users/Rule 的机器人筛选候选
      用户列表   = 昵称 -> Soul / User / Rule / 备注 的绑定表（config/chat_users.yaml）
      群消息列表 = 群名称 -> 同上绑定 + 群聊回复策略（config/chat_groups.yaml），
                   回复概率判定链照搬 127.0.0.1:5000 旧平台（app/bot/group_reply.py），
                   触发条件改为引用一篇或多篇 Rule 文档，触发词来自各文档的 keywords / ## 触发词
      Rule 管理  = vault 根级 Rule/ 目录的 MD 文档库（回复规则知识库，CRUD 复用 EntityDocs），
                   编辑弹窗可配「触发词」写入 frontmatter keywords
  注：POST /api/chat 是 ChatEngine 的引擎入口（供消息适配器 / 内部调用），已无前端页面入口。
  - Memory System：Soul / Users / 核心记忆 / 临时记忆
      Soul / Users = vault 中独立 MD 文档库（3B-Memory/Soul、3B-Memory/Users）
      核心记忆 = Permanent memory；临时记忆 = Temporary memory
  - 设置：Chat 模型配置 / Obsidian 链接状态
所有逻辑走 /api/*，前端只负责展示与交互。
"""
import asyncio
import os
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app import paths
from app.bot.engine import ChatEngine
from app.bot.fixed_reply import match_fixed_reply, parse_fixed_replies
from app.bot.group_profiles import GroupProfileError, GroupProfiles
from app.bot.group_reply import decide_reply, parse_rule_triggers, probability_tiers
from app.bot.robot_profiles import RobotProfileError, RobotProfiles
from app.bot.runtime import detect_chat_type, get_runtime
from app.bot.user_profiles import (UserProfileError, UserProfiles,
                                   normalize_rule_refs)
from app.core.config import (BATCH_DEFAULTS, get_batch_config, get_config,
                             read_raw_models, save_batch_config,
                             write_raw_models, read_raw_obsidian,
                             write_obsidian_config)
from app.core.eventbus import bus
from app.core.logging import logger
from app.memory.entity_docs import EntityDocError, get_entity_docs
from app.memory.manager import get_manager
from app.memory.obsidian_mcp import ObsidianError, VaultMismatch, get_mcp
from app.models.registry import registry
from app.models import usage
from app.version import compatibility, info as version_info

router = APIRouter()
engine = ChatEngine()
profiles = UserProfiles()      # 用户列表：昵称 -> Soul / User / Rule / 备注
groups = GroupProfiles()       # 群消息列表：群名称 -> 同上绑定 + 群聊回复策略
robot_profiles = RobotProfiles()   # 机器人列表：机器人名字 -> 应用程序 / Soul
bot_runtime = get_runtime()        # Start Bot / Stop Bot 运行时（独立 adapter 进程）

# 轻量日志环形缓冲：捕获对话事件供总控台展示
_log_buffer: list = []


def _on_message(**kw):
    _log_buffer.append({
        "ts": time.strftime("%H:%M:%S"),
        "session": kw.get("session_id"),
        "msg": kw.get("message"),
        "reply": kw.get("reply"),
    })
    if len(_log_buffer) > 50:
        _log_buffer.pop(0)


bus.subscribe("message", _on_message)


@router.get("/favicon.ico")
async def favicon():
    """空图标，避免浏览器控制台出现 404 噪声（不影响功能）。"""
    from fastapi import Response
    return Response(status_code=204)


@router.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(DASHBOARD_HTML, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache", "Expires": "0",
    })


@router.get("/api/overview")
async def overview():
    cfg = get_config()
    try:
        identity = await asyncio.to_thread(engine.manager.mcp.verify_vault)
        core_ok = bool(identity.get("ok"))
        core_count = await asyncio.to_thread(engine.manager.core.count) if core_ok else 0
    except Exception:  # noqa: BLE001
        core_count, core_ok = 0, False
    return {
        "app_name": cfg["app"]["name"],
        "active_model": registry.active,
        "providers": registry.list(),
        "memory_count": core_count,
        "memory_source": "obsidian",
        "memory_ok": core_ok,
        "sessions": [s["dir_key"] for s in engine.manager.temp.scopes()],
        "adapters": cfg.get("bot", {}).get("enabled_adapters", []),
        # Token 用量：今日 / 近 7 天 / 累计 + 按供应商与按天序列
        "tokens": await asyncio.to_thread(usage.snapshot, 7),
        "logs": list(_log_buffer),
    }


@router.get("/api/version")
async def version():
    """版本 / 构建 / 路径快照。离线部署后用来确认「跑的是哪个包、包在哪」。"""
    return {"ok": True, **version_info()}


@router.get("/api/version/compatibility")
async def version_compatibility(current: str = ""):
    """升级前校验：当前版本是否达到本包要求的 min_upgrade_from。"""
    return compatibility(current or version_info()["version"])


@router.get("/api/usage/tokens")
async def usage_tokens(days: int = 7):
    """Token 用量明细（单独接口，便于页面只刷新这一块）。"""
    return {"ok": True, **await asyncio.to_thread(usage.snapshot, days)}


@router.get("/api/adapters")
async def adapters():
    cfg = get_config()
    return {
        "enabled": cfg.get("bot", {}).get("enabled_adapters", []),
        "available": ["web", "wechat"],
    }


@router.get("/api/models")
async def models():
    raw = read_raw_models()
    raw_by_name = {p["name"]: p for p in raw["providers"]}
    out = []
    for n, p in registry.providers.items():
        ak = p.get("api_key")
        if ak and isinstance(ak, str) and ak.startswith("${"):
            env_name = ak[2:-1]
            key_disp = f"未配置({env_name})"
        elif ak:
            key_disp = "已配置(密钥不展示)"
        else:
            key_disp = "无需密钥"
        # 编辑时回填：占位符原样返回；真实密钥不回显（留空=保留）
        raw_ak = raw_by_name.get(n, {}).get("api_key")
        if raw_ak and not str(raw_ak).startswith("${"):
            api_key_raw = ""
            api_key_secret = True
        else:
            api_key_raw = raw_ak or ""
            api_key_secret = False
        params = p.get("params", {}) or {}
        out.append({
            "name": n,
            "type": p.get("type"),
            "model": p.get("model"),
            "base_url": p.get("base_url"),
            "api_key_display": key_disp,
            "api_key": api_key_raw,
            "api_key_secret": api_key_secret,
            "temperature": params.get("temperature"),
            "max_tokens": params.get("max_tokens"),
            "remove_parentheses": p.get("remove_parentheses", False),
            "is_active": n == registry.active,
        })
    return {"active": registry.active, "providers": out}


@router.post("/api/models")
async def add_model(req: Request):
    b = await req.json()
    name = (b.get("name") or "").strip()
    if not name:
        return JSONResponse(status_code=400, content={"error": "name 不能为空"})
    raw = read_raw_models()
    if any(p["name"] == name for p in raw["providers"]):
        return JSONResponse(status_code=400, content={"error": f"已存在模型：{name}"})
    provider = _build_provider(b)
    providers = raw["providers"] + [provider]
    write_raw_models(providers, raw["active"])
    registry.load()
    return {"ok": True, "provider": provider}


@router.put("/api/models/{name}")
async def update_model(name: str, req: Request):
    b = await req.json()
    raw = read_raw_models()
    providers = raw["providers"]
    found = False
    for p in providers:
        if p["name"] == name:
            # api_key 留空则保留原值（真实密钥不回显）
            new_ak = b.get("api_key", "")
            if new_ak:
                p["api_key"] = new_ak
            p["type"] = b.get("type", p.get("type"))
            p["base_url"] = b.get("base_url", p.get("base_url"))
            p["model"] = b.get("model", p.get("model"))
            p["params"] = {
                "temperature": b.get("temperature", p.get("params", {}).get("temperature")),
                "max_tokens": b.get("max_tokens", p.get("params", {}).get("max_tokens")),
            }
            p["remove_parentheses"] = bool(b.get("remove_parentheses", p.get("remove_parentheses", False)))
            found = True
            break
    if not found:
        return JSONResponse(status_code=404, content={"error": f"未找到模型：{name}"})
    write_raw_models(providers, raw["active"])
    registry.load()
    return {"ok": True, "provider": {"name": name}}


@router.delete("/api/models/{name}")
async def delete_model(name: str):
    raw = read_raw_models()
    providers = [p for p in raw["providers"] if p["name"] != name]
    if len(providers) == len(raw["providers"]):
        return JSONResponse(status_code=404, content={"error": f"未找到模型：{name}"})
    active = raw["active"]
    if active == name:
        active = providers[0]["name"] if providers else "mock"
    write_raw_models(providers, active)
    registry.load()
    return {"ok": True, "active": active}


@router.post("/api/models/switch")
async def switch(req: Request):
    body = await req.json()
    name = body.get("name")
    try:
        p = registry.set_active(name)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    # 持久化当前激活项
    raw = read_raw_models()
    write_raw_models(raw["providers"], registry.active)
    return {"active": registry.active, "provider": {"name": name, "type": p.get("type")}}


def _build_provider(b: dict) -> dict:
    return {
        "name": b["name"].strip(),
        "type": b.get("type", "openai").strip(),
        "base_url": b.get("base_url", "").strip(),
        "api_key": b.get("api_key", "").strip(),
        "model": b.get("model", "").strip(),
        "params": {
            "temperature": b.get("temperature"),
            "max_tokens": b.get("max_tokens"),
        },
        "remove_parentheses": bool(b.get("remove_parentheses", False)),
    }


@router.post("/api/chat")
async def chat(req: Request):
    body = await req.json()
    sid = body.get("session_id", "default")
    msg = body.get("message", "")
    bot = str(body.get("bot") or "").strip() or None
    if not msg:
        return JSONResponse(status_code=400, content={"error": "message 不能为空"})
    reply = await engine.chat(sid, msg, bot=bot)
    return {"session_id": sid, "bot": bot or "", "reply": reply}


# ===== Chat Bot Rule > 用户列表 / 群消息列表：共用三个真源下拉候选 =====
async def _ref_options():
    """三个下拉候选 = vault 真源目录里的 MD 文件名，不编造、不留自由输入。"""
    ed = get_entity_docs()
    errors = []
    options = {}
    for key, kind in (("soul", "soul"), ("user", "users"), ("rule", "rule")):
        try:
            options[key] = await asyncio.to_thread(ed.names, kind)
            if ed.last_error:
                errors.append(f"{key}: {ed.last_error}")
        except Exception as e:  # noqa: BLE001
            options[key] = []
            errors.append(f"{key}: {e}")
    return {"options": options, "roots": ed.roots(), "error": "；".join(errors)}


def _route_robot_options() -> list:
    """用户/群消息列表的「所属机器人」下拉：只列机器人列表里显式登记的实例。

    存的是稳定 bot_id（不是昵称），机器人改名不会让路由失效；留空 = 全局通用。
    """
    try:
        return [{"id": r["id"], "name": r["name"], "app": r.get("app", "")}
                for r in robot_profiles.list()]
    except RobotProfileError as e:
        logger.warning(f"读取机器人列表失败，所属机器人下拉为空：{e}")
        return []


def _all_robot_options(base: list | None = None) -> list:
    """机器人候选 = 机器人列表登记项 ∪ 文档 bots / settings.yaml 预设（按 id 去重）。

    机器人列表是用户显式登记的实例，排在前面；保留 EntityDocs.robots() 的原始行为，
    让 Soul / Users / Rule 的筛选下拉与绑定标签能看见新登记的机器人。
    """
    try:
        own = robot_profiles.as_robot_options()
    except RobotProfileError as e:
        logger.warning(f"读取机器人列表失败，回退到文档侧候选：{e}")
        own = []
    out, seen = [], set()
    for r in own + list(base or []):
        rid = str(r.get("id") or "")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        out.append(r)
    return out


# ===== Chat Bot Rule > 机器人列表：机器人名字 -> 应用程序 / Soul =====
@router.get("/api/chat/robots")
async def list_chat_robots():
    """机器人列表 + Soul 下拉候选 + 应用程序下拉候选。"""
    refs = await _ref_options()
    try:
        rows = await asyncio.to_thread(robot_profiles.list)
    except RobotProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {
        "robots": rows, "total": len(rows),
        "options": {"soul": refs["options"]["soul"], "user": refs["options"]["user"]},
        "apps": RobotProfiles.apps(), "app_labels": {a["id"]: a["name"] for a in RobotProfiles.apps()},
        "defaults": RobotProfiles.defaults(), "roots": refs["roots"],
        "probability_tiers": probability_tiers(),
        "path": str(robot_profiles.path), "error": refs["error"],
    }


@router.post("/api/chat/robots")
async def add_chat_robot(req: Request):
    b = await req.json()
    try:
        row = await asyncio.to_thread(robot_profiles.add, b)
    except RobotProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, "robot": row}


@router.put("/api/chat/robots")
async def update_chat_robot(req: Request):
    b = await req.json()
    try:
        row = await asyncio.to_thread(robot_profiles.update, b.get("id", ""), b)
    except RobotProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, "robot": row}


@router.delete("/api/chat/robots")
async def delete_chat_robot(id: str = ""):
    try:
        r = await asyncio.to_thread(robot_profiles.delete, id)
    except RobotProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, **r}


@router.get("/api/chat/users")
async def list_chat_users():
    """用户列表 + 三个下拉候选。"""
    refs = await _ref_options()
    try:
        rows = await asyncio.to_thread(profiles.list)
    except UserProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {
        "users": rows, "total": len(rows), "options": refs["options"],
        "robots": _route_robot_options(),
        "roots": refs["roots"], "path": str(profiles.path), "error": refs["error"],
    }


@router.post("/api/chat/users")
async def add_chat_user(req: Request):
    b = await req.json()
    try:
        row = await asyncio.to_thread(profiles.add, b)
    except UserProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, "user": row}


@router.put("/api/chat/users")
async def update_chat_user(req: Request):
    b = await req.json()
    try:
        row = await asyncio.to_thread(profiles.update, b.get("id", ""), b)
    except UserProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, "user": row}


@router.delete("/api/chat/users")
async def delete_chat_user(id: str = ""):
    try:
        r = await asyncio.to_thread(profiles.delete, id)
    except UserProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, **r}


# ===== Chat Bot Rule > 群消息列表：群名称 -> Soul / User / Rule / 备注 + 回复策略 =====
@router.get("/api/chat/groups")
async def list_chat_groups():
    """群消息列表 + 三个真源下拉候选 + 回复策略默认值。"""
    refs = await _ref_options()
    try:
        rows = await asyncio.to_thread(groups.list)
    except GroupProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {
        "groups": rows, "total": len(rows), "options": refs["options"],
        "robots": _route_robot_options(),
        "roots": refs["roots"], "path": str(groups.path), "error": refs["error"],
        "defaults": groups.defaults(), "probability_tiers": probability_tiers(),
    }


@router.post("/api/chat/groups")
async def add_chat_group(req: Request):
    b = await req.json()
    try:
        row = await asyncio.to_thread(groups.add, b)
    except (GroupProfileError, ValueError) as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, "group": row}


@router.put("/api/chat/groups")
async def update_chat_group(req: Request):
    b = await req.json()
    try:
        row = await asyncio.to_thread(groups.update, b.get("id", ""), b)
    except (GroupProfileError, ValueError) as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, "group": row}


@router.delete("/api/chat/groups")
async def delete_chat_group(id: str = ""):
    try:
        r = await asyncio.to_thread(groups.delete, id)
    except GroupProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"ok": True, **r}


# ===== Start Bot：运行时状态 / 启停 / 适配器桥接口 =====
def _bot_token_ok(req: Request) -> bool:
    """适配器侧接口只认 Start Bot 时注入的随机 token（本地回环也要防伪造入站）。"""
    return bot_runtime.check_token(req.headers.get("x-bot-token", ""))


@router.get("/api/bot/runtime")
async def bot_runtime_status():
    """机器人运行状态：状态机 / 机器人 / pid / 心跳 / 监听名单 / 最近事件。"""
    return await asyncio.to_thread(bot_runtime.status)


@router.post("/api/bot/runtime")
async def bot_runtime_action(req: Request):
    """action = start / stop。start 可带 name（微信昵称），未登记则拒绝启动。"""
    b = await req.json()
    action = str(b.get("action") or "").strip()
    if action == "start":
        r = await bot_runtime.start(str(b.get("name") or ""))
    elif action == "stop":
        r = await bot_runtime.stop()
    else:
        return JSONResponse(status_code=400, content={"error": "action 只能是 start / stop"})
    if not r.get("ok"):
        return JSONResponse(status_code=400, content=r)
    return r


@router.post("/api/bot/config")
async def bot_config(req: Request):
    """适配器上报微信昵称 -> 校验登记 -> 下发监听名单 + 合并参数。未登记直接 409 fail-closed。"""
    if not _bot_token_ok(req):
        return JSONResponse(status_code=403, content={"ok": False, "error": "token 无效"})
    b = await req.json()
    r = await asyncio.to_thread(bot_runtime.bind_robot, b.get("robot_name", ""))
    if not r.get("ok"):
        return JSONResponse(status_code=409, content=r)
    return {**r, "batch": get_batch_config()}


@router.post("/api/bot/heartbeat")
async def bot_heartbeat(req: Request):
    """适配器心跳（5 秒一次）；超过 15 秒未上报即判定失联。

    响应里捎带 `batch`：适配器把它 apply 到合并缓冲，控制台改完 5 秒内生效。
    """
    if not _bot_token_ok(req):
        return JSONResponse(status_code=403, content={"ok": False, "error": "token 无效"})
    b = await req.json()
    r = await asyncio.to_thread(bot_runtime.heartbeat, b)
    return {**r, "batch": get_batch_config()}


@router.get("/api/bot/batch")
async def bot_batch_get():
    """消息合并参数：静默窗口 / 封顶 / 每批上限。"""
    return {"ok": True, "batch": get_batch_config(), "defaults": BATCH_DEFAULTS}


@router.post("/api/bot/batch")
async def bot_batch_set(req: Request):
    """保存合并参数到 settings.yaml（只重写 bot.batch 段）；适配器下个心跳即同步。"""
    b = await req.json()
    try:
        saved = await asyncio.to_thread(save_batch_config, b)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(e)})
    logger.info(f"[batch] 合并参数已更新：{saved}")
    return {"ok": True, "batch": saved}


@router.post("/api/bot/inbound")
async def bot_inbound(req: Request):
    """适配器投递一条消息：返回 reply 则适配器负责发送，reply=null 表示不回复。"""
    if not _bot_token_ok(req):
        return JSONResponse(status_code=403, content={"ok": False, "error": "token 无效"})
    b = await req.json()
    return await bot_runtime.handle_inbound(b)


@router.post("/api/bot/simulate")
async def bot_simulate(req: Request):
    """本地联调：不接微信，用一条假消息跑完整链路（页面「试跑」用）。

    `messages=[{sender,text}]` 可选：模拟「一批合并消息」，验证逐条固定回复 / 逐条门禁。
    不传时整条 content 当作一条消息，与改造前一致。
    """
    b = await req.json()
    return await bot_runtime.simulate(
        robot_name=str(b.get("robot_name") or ""),
        chat_name=str(b.get("chat_name") or ""),
        content=str(b.get("content") or ""),
        chat_type=str(b.get("chat_type") or "private"),
        sender=str(b.get("sender") or ""),
        attr=str(b.get("attr") or "friend"),
        messages=b.get("messages") or [])


@router.post("/api/bot/preview")
async def bot_preview(req: Request):
    """预览某条消息会用到哪套设定、以及最终拼出的 system（不调模型、不写记忆）。"""
    b = await req.json()
    rt = bot_runtime
    robot_name = str(b.get("robot_name") or "").strip()
    chat_name = str(b.get("chat_name") or "").strip()
    raw_type = str(b.get("chat_type") or "").strip()
    chat_type = detect_chat_type(
        {"name": chat_name, "type": raw_type} if raw_type else {"name": chat_name},
        rt.router.is_group)
    content = str(b.get("content") or "")

    robot = rt.router.robot(robot_name) if robot_name else (
        rt._robot if rt._robot else None)  # noqa: SLF001 - 预览需要读当前运行机器人
    if not robot:
        return JSONResponse(status_code=400, content={
            "error": f"机器人未启动，且「{robot_name}」不在机器人列表里"})

    route = rt.router.resolve(robot["id"], chat_name, chat_type)
    # 与真实入站一致：按条判定（群里一批多人发言时，触发词与固定回复要逐条比）。
    # 预览不传 messages 时退回「整块算一条」，跟改造前一样。
    parts = [str((m or {}).get("text") or "").strip()
             for m in (b.get("messages") or []) if isinstance(m, dict)]
    texts = [t for t in parts if t] or [content]
    rules = rt.router.fixed_rules(route)
    fixed, fixed_hit = rt.router.fixed_reply_batch(
        route, texts, rules=rules, fallback=content)
    decision = ({"reply": True, "chat_type": chat_type, "fixed": True,
                 "batched": len(texts),
                 "reason": f"命中固定回复（触发原文「{fixed_hit}」）→ 直接回复"}
                if fixed else rt.router.decide(route, content, parts=texts))
    memory_messages = await asyncio.to_thread(
        rt.manager.retrieve, chat_name, content, rt.manager.top_k,
        route.soul or "default", bot=robot["id"])
    system = rt.builder.build_system(
        soul=route.soul, user=route.user, rule=route.rules,
        memory_blocks=[m.get("content") for m in memory_messages
                       if m.get("role") == "system"],
        bot_name=robot["name"])
    return {
        "robot": robot, "route": route.as_dict(), "decision": decision,
        "batched": len(texts),
        "fixed_reply": fixed or "",
        "fixed_trigger": fixed_hit or "",
        "fixed_note": ("命中 `## 固定回复`，实际会直接回复、不调用模型"
                       if fixed else "未命中固定回复，走模型生成"),
        "sources": {"soul_len": len(system), "memory_blocks": len(memory_messages)},
        "system": system,
    }


@router.post("/api/chat/groups/decide")
async def decide_chat_group(req: Request):
    """纯函数试算：按某群的策略判定一条群消息是否回复，并预览「会回什么」。

    触发条件改由一篇或多篇 Rule 规则提供：这里读该群绑定的每篇 `Rule/` MD 文档，
    解析并合并触发词后传给 `decide_reply()`（纯函数本身不读 vault）。不接消息平台、
    不发消息，只把判定链展开给页面看（多篇时额外返回逐篇明细）；rng 不注入，用真实随机数。

    `reply_preview` 回答「最终会回复什么内容」：只读该群「回复规则」里的 `## 固定回复`
    （与真实链路 router.fixed_rules(route) 同源，触发规则不参与回复内容），命中就直接
    给出字节级一致的回复正文；未命中则标注由模型生成，由页面按需点「生成回复预览」。
    全程不调模型、不写记忆、不触发能力包。
    """
    b = await req.json()
    name = str(b.get("group_name") or "").strip()
    robot = str(b.get("robot") or "").strip()
    try:
        rows = await asyncio.to_thread(groups.list)
    except GroupProfileError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    # 同一群可以给不同机器人各配一行：先找本机器人专属，再回退全局通用行
    row = next((r for r in rows if r["group_name"] == name
                and str(r.get("robot") or "") == robot), None)
    if row is None and robot:
        row = next((r for r in rows if r["group_name"] == name
                    and not str(r.get("robot") or "")), None)
    if name and row is None:
        return JSONResponse(status_code=400,
                            content={"error": f"群名称未登记：{name}（先在列表里新增）"})
    if row is None:
        row = {"group_name": "（未登记群·默认值）", **groups.defaults()}

    # @ 匹配名缺省时，用所属机器人在列表里登记的昵称
    robot_name = str(b.get("robot_name") or "").strip()
    if not robot_name and robot:
        try:
            rb = await asyncio.to_thread(robot_profiles.by_id, robot)
        except RobotProfileError:
            rb = None
        if rb:
            robot_name = rb["name"]

    trigger_names = (normalize_rule_refs(row.get("rule_triggers"))
                     or normalize_rule_refs(row.get("rule_trigger")))
    rule_trigger = "、".join(trigger_names)   # 字符串镜像，供前端展示
    rule_keywords: list[str] = []
    rule_doc_found = None
    rule_doc_path = ""
    rule_doc_error = ""
    rule_docs = []
    doc_cache: dict[str, dict | None] = {}   # 同一篇 Rule 既是门禁又是回复规则时只读一次盘
    for name in trigger_names:
        doc, err = None, ""
        try:
            doc = await asyncio.to_thread(get_entity_docs().get, "rule", name)
        except Exception as e:  # noqa: BLE001 - Obsidian 未启动时不能让试算 500
            err = str(e)
        doc_cache[name] = doc
        words = parse_rule_triggers(doc) if doc else []
        if doc:
            rule_doc_found = True
            if not rule_doc_path:
                rule_doc_path = doc.get("path") or ""
            for k in words:
                if k not in rule_keywords:
                    rule_keywords.append(k)
        else:
            if rule_doc_found is None:
                rule_doc_found = False
            if err and not rule_doc_error:
                rule_doc_error = err
        rule_docs.append({"name": name, "found": bool(doc), "keywords": words,
                          "path": (doc.get("path") or "") if doc else "",
                          "error": err})
    # 判定日志里显示全部触发文档名，而非只显示第一篇兼容镜像
    row = dict(row)
    row["rule_trigger"] = rule_trigger

    d = decide_reply(row, str(b.get("content") or ""),
                     robot_name=robot_name,
                     rule_keywords=rule_keywords, rule_doc_found=rule_doc_found)

    # ---- 回复结果预览：这条消息最终会发出什么（只读盘，不调模型、不发消息） ----
    # 真实链路的 `## 固定回复` 由 router.fixed_rules(route) 提供，只读该群绑定的
    # 「回复规则」(rules)；「触发规则」只管门禁，不参与回复内容。命中固定回复还会
    # 绕过群聊门禁与概率，所以即使下面判定链说「忽略」，真机上仍会回复。
    reply_rule_names = (normalize_rule_refs(row.get("rules"))
                        or normalize_rule_refs(row.get("rule")))
    fixed_rules: list[dict] = []
    fixed_rule_docs: list[str] = []
    for rname in reply_rule_names:
        if rname in doc_cache:
            rdoc = doc_cache[rname]
        else:
            try:
                rdoc = await asyncio.to_thread(get_entity_docs().get, "rule", rname)
            except Exception as e:  # noqa: BLE001 - 文档读不到不能让试算 500
                logger.warning(f"试算读取回复规则失败（{rname}）：{e}")
                rdoc = None
            doc_cache[rname] = rdoc
        if not rdoc:
            continue
        found = parse_fixed_replies(rdoc.get("body") or "")
        if found:
            fixed_rules.extend(found)
            fixed_rule_docs.append(rname)

    # 候选原文：整块 / 逐行 / 去掉「昵称：」前缀 / 剥离 @ 后的正文。真实适配器
    # 上报的 parts 是逐条纯文本，content 才带发言人前缀，这里全都试一遍，
    # 跟 runtime.fixed_reply_batch() 的「逐条比 + 整块兜底」保持一致。
    raw_content = str(b.get("content") or "")
    candidates: list[str] = [raw_content]
    for line in raw_content.splitlines():
        s = line.strip()
        if not s:
            continue
        candidates.append(s)
        m = re.match(r"^[^：:]{1,20}[：:]\s*(.+)$", s)
        if m:
            candidates.append(m.group(1).strip())
    if str(d.get("content") or ""):
        candidates.append(str(d["content"]))

    fixed_text, fixed_hit = "", ""
    for c in candidates:
        hit = match_fixed_reply(fixed_rules, c)
        if hit:
            fixed_text, fixed_hit = hit, c
            break

    if fixed_text:
        reply_preview = {
            "source": "fixed", "text": fixed_text, "trigger": fixed_hit,
            "rule": "、".join(fixed_rule_docs), "rules": reply_rule_names,
            "fixed_rule_count": len(fixed_rules),
            "note": "命中 Rule 的 ## 固定回复 → 直接回复，不调用模型、不检索记忆",
        }
    elif d["reply"]:
        reply_preview = {
            "source": "model", "text": "", "rules": reply_rule_names,
            "fixed_rule_count": len(fixed_rules),
            "note": "未命中固定回复 → 由模型按所选 Rule 生成（试算不调用模型）",
        }
    else:
        reply_preview = {
            "source": "none", "text": "", "rules": reply_rule_names,
            "fixed_rule_count": len(fixed_rules),
            "note": "本条不会回复，不会向群里发送任何内容",
        }
    reply_preview["will_reply"] = bool(d["reply"]) or bool(fixed_text)
    reply_preview["overridden"] = bool(fixed_text) and not d["reply"]

    return {"ok": True, "group_name": row["group_name"], "robot": robot,
            "robot_name": robot_name, "decision": d,
            "reply_preview": reply_preview, "reply_rules": reply_rule_names,
            "rule_trigger": rule_trigger, "rule_triggers": trigger_names,
            "rule_keywords": rule_keywords, "rule_docs": rule_docs,
            "rule_doc_found": rule_doc_found, "rule_doc_path": rule_doc_path,
            "rule_doc_error": rule_doc_error}


@router.get("/api/memory")
async def memory(session_id: str = "default", limit: int = 50, bot: str = "",
                 persona: str = "default"):
    """核心记忆（真源 = Obsidian vault 里的独立笔记，可按机器人筛选）。"""
    b = bot.strip() or None
    p = persona.strip() or "default"
    try:
        items = await asyncio.to_thread(
            lambda: engine.manager.core.list(session_id, p, bot=b))
    except Exception as e:  # noqa: BLE001
        return {"session_id": session_id, "bot": bot, "core": [], "error": str(e)}
    return {
        "session_id": session_id,
        "persona": p,
        "bot": bot,
        "source": "obsidian",
        "core": [{"created": x["created"], "importance": x["importance"],
                  "summary": x["summary"], "path": x["path"], "source": x["source"]}
                 for x in items[:limit]],
    }


@router.get("/api/memory/status")
async def memory_status(bot: str = ""):
    """记忆系统全貌：核心记忆 / 临时记忆 / 路径 / 旧平台规则（可按机器人筛选）。"""
    b = bot.strip() or None
    return await asyncio.to_thread(lambda: engine.manager.status(bot=b))


@router.get("/api/memory/entities")
async def memory_entities():
    """Soul / Users 页面底部：按真实 frontmatter + 流水聚合用户与人格维度。"""
    return await asyncio.to_thread(engine.manager.entities)


# ===== Soul / Users 文档库：真源 = 3B-Memory/Soul、3B-Memory/Users 的 MD 文件 =====
def _doc_error(e: Exception) -> JSONResponse:
    if isinstance(e, EntityDocError):
        return JSONResponse(status_code=400, content={"error": str(e)})
    if isinstance(e, VaultMismatch):
        return JSONResponse(status_code=400,
                            content={"error": f"仓库身份校验未通过，已禁止写入：{e}"})
    if isinstance(e, ObsidianError):
        return JSONResponse(status_code=502,
                            content={"error": f"Obsidian MCP 不可用：{e}"})
    return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {e}"})


@router.get("/api/memory/robots")
async def memory_robots():
    """机器人候选 = 机器人列表 ∪ 记忆目录（Permanent/Temporary 下真实存在的）∪ 预设 ∪ 文档 bots。"""
    err = ""
    try:
        base = await asyncio.to_thread(get_entity_docs().robots)
    except Exception as e:  # noqa: BLE001
        base, err = [], str(e)
    out = _all_robot_options(base)
    # 记忆目录里已经存在、但没在机器人列表登记的 id 也要能选到，
    # 否则「有记忆却在下拉里看不见」，用户会以为列表是空的。
    try:
        existing = await asyncio.to_thread(engine.manager.robots)
    except Exception as e:  # noqa: BLE001
        existing, err = [], err or str(e)
    seen = {str(r.get("id") or "") for r in out}
    for rid in existing:
        rid = str(rid or "")
        if not rid or rid in seen:
            continue
        out.append({"id": rid, "name": rid, "adapter": "", "source": "记忆目录"})
    return {"robots": out, "error": err}


@router.get("/api/memory/docs")
async def memory_docs(kind: str = "soul", bot: str = ""):
    """列出 Soul / Users 设定文档；bot 筛选「该机器人实际可见」的文档。"""
    ed = get_entity_docs()
    try:
        docs = await asyncio.to_thread(ed.list, kind, bot)
        warning = ed.last_error
        robots = await asyncio.to_thread(ed.robots)
        return {"kind": kind, "bot": bot, "root": ed.root(kind),
                "docs": docs, "robots": _all_robot_options(robots),
                "total": len(docs), "warning": warning}
    except EntityDocError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:  # noqa: BLE001
        return {"kind": kind, "bot": bot, "root": "", "docs": [],
                "robots": _all_robot_options(), "total": 0, "warning": str(e)}


@router.get("/api/memory/doc")
async def memory_doc(kind: str = "soul", name: str = ""):
    """读一篇设定文档全文（编辑弹窗用）。"""
    try:
        d = await asyncio.to_thread(get_entity_docs().get, kind, name)
    except Exception as e:  # noqa: BLE001
        return _doc_error(e)
    if not d:
        return JSONResponse(status_code=404, content={"error": f"文档不存在：{name}.md"})
    return {"doc": d}


@router.post("/api/memory/doc")
async def create_memory_doc(req: Request):
    """新增一篇 Soul / Users 设定 MD 文档。"""
    b = await req.json()
    try:
        r = await asyncio.to_thread(
            get_entity_docs().create, b.get("kind", "soul"), b.get("name", ""),
            b.get("body", ""), b.get("description", ""), b.get("bots") or [],
            b.get("keywords"))
    except Exception as e:  # noqa: BLE001
        return _doc_error(e)
    return {"ok": True, **r}


@router.put("/api/memory/doc")
async def update_memory_doc(req: Request):
    """编辑一篇设定文档；new_name 与 name 不同时执行改名。"""
    b = await req.json()
    try:
        r = await asyncio.to_thread(
            get_entity_docs().update, b.get("kind", "soul"), b.get("name", ""),
            b.get("new_name") or None, b.get("body"), b.get("description"),
            b.get("bots"), b.get("keywords"))
    except Exception as e:  # noqa: BLE001
        return _doc_error(e)
    return {"ok": True, **r}


@router.delete("/api/memory/doc")
async def delete_memory_doc(kind: str = "soul", name: str = ""):
    """删除一篇设定 MD 文档（真源删除，无本地副本）。"""
    try:
        r = await asyncio.to_thread(get_entity_docs().delete, kind, name)
    except Exception as e:  # noqa: BLE001
        return _doc_error(e)
    return {"ok": True, **r}


@router.get("/api/memory/temp")
async def memory_temp(session_id: str = "default", limit: int = 200, bot: str = "",
                      persona: str = "default"):
    """临时记忆流水内容预览（按机器人 + 会话，最新在后）。"""
    b = bot.strip() or None
    p = persona.strip() or "default"
    lines = await asyncio.to_thread(
        lambda: engine.manager.temp.lines(session_id, p, bot=b))
    total = len(lines)
    bot_dir = engine.manager.temp.bot_dir(b) if b else engine.manager.temp.dir
    rel = engine.manager.temp.vault_rel
    return {
        "session_id": session_id,
        "persona": p,
        "bot": bot,
        "lines": lines[-limit:],
        "total": total,
        "trigger": engine.manager.temp.trigger,
        "dir": str(bot_dir),
        "vault_rel": f"{rel}/{b}" if (rel and b) else rel,
        "source": engine.manager.temp.source,
    }


@router.post("/api/memory/summarize")
async def memory_summarize(req: Request):
    """手动触发总结（等价旧平台 /总结 命令）。"""
    body = await req.json()
    sid = body.get("session_id", "default")
    persona = str(body.get("persona") or "default").strip() or "default"
    bot = str(body.get("bot") or "").strip() or None
    return await engine.manager.summarize(sid, persona, force=True, bot=bot)


@router.post("/api/memory/migrate")
async def memory_migrate(req: Request):
    """把 127.0.0.1:5000 旧平台 CoreMemory/*.json 导入 vault。"""
    body = await req.json()
    root = body.get("root") or str(paths.resolve("runtime/wechat"))
    bot = str(body.get("bot") or "").strip() or None
    return await asyncio.to_thread(
        lambda: engine.manager.migrate_old_platform(root, bot=bot))


@router.post("/api/memory/clear")
async def clear_memory(req: Request):
    """清空临时记忆流水；核心记忆是知识资产，不提供一键清空。"""
    body = await req.json()
    sid = body.get("session_id", "default")
    persona = str(body.get("persona") or "default").strip() or "default"
    bot = str(body.get("bot") or "").strip() or None
    await asyncio.to_thread(lambda: engine.manager.temp.clear(sid, persona, bot=bot))
    return {"ok": True, "session_id": sid, "persona": persona, "bot": bot or "",
            "cleared": "临时记忆（核心记忆保留）"}


@router.get("/api/obsidian/status")
async def obsidian_status():
    """真实 MCP 握手 + 仓库身份校验 + 密钥来源（绝不回显密钥）。"""
    c = get_mcp()
    status = await asyncio.to_thread(c.status)
    status["connector"] = get_config().get("obsidian", {}).get("connector", "obsidian")
    return status


@router.put("/api/obsidian")
async def update_obsidian(req: Request):
    """编辑 Obsidian 连接配置。

    密钥「不写明文」：只接受 ${ENV} 占位符；留空则自动从插件 data.json 读取。
    若提交明文密钥，直接拒绝并提示改用环境变量。
    """
    b = await req.json()
    cur = read_raw_obsidian()
    key_input = (b.get("api_key") or "").strip()
    if key_input and not (key_input.startswith("${") and key_input.endswith("}")):
        return JSONResponse(status_code=400, content={
            "error": "不允许写明文 API Key。请留空（自动从插件 data.json 读取）"
                     "或用 ${ENV_NAME} 引用环境变量。"})
    new_cfg = {
        "endpoint": (b.get("endpoint") or "").strip() or cur.get("endpoint", "http://127.0.0.1:27123/mcp/"),
        "connector": cur.get("connector", "obsidian"),
        "vault": (b.get("vault") or "").strip() or cur.get("vault", ""),
        "vault_path": (b.get("vault_path") or "").strip() or cur.get("vault_path", ""),
        "plugin_data": cur.get("plugin_data", ".obsidian/plugins/obsidian-local-rest-api/data.json"),
        "api_key_env": cur.get("api_key_env", "OBSIDIAN_API_KEY"),
        "memory_root": cur.get("memory_root", "3B-Memory"),
        "soul_dir": cur.get("soul_dir", "Soul"),
        "users_dir": cur.get("users_dir", "Users"),
        "permanent_dir": cur.get("permanent_dir", "Permanent memory"),
        "temporary_dir": cur.get("temporary_dir", "Temporary memory"),
        "rule_dir": cur.get("rule_dir", "Rule"),
    }
    # 仅当显式提交 ${ENV} 占位符时才写 api_key 字段；留空 = 移除该字段 = 自动读插件
    if key_input:
        new_cfg["api_key"] = key_input
    write_obsidian_config(new_cfg)
    # 重建 MCP / 记忆层单例，让新配置生效，并恢复 60 秒轮询
    engine.manager.stop()
    new_mgr = get_manager(refresh=True)
    engine.manager = new_mgr
    engine.retriever.manager = new_mgr
    new_mgr.start()
    return {"ok": True, "obsidian": new_cfg}


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>3B AI 系统 · 总控台</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f5f7fa; color: #1f2933; }
  .layout { display: flex; min-height: 100vh; }
  .sidebar { width: 230px; background: #0c447c; color: #e6f1fb; flex-shrink: 0; padding: 14px 10px; }
  .brand { font-size: 16px; font-weight: 700; padding: 6px 10px 16px; }
  .navitem { display: flex; align-items: center; justify-content: space-between; width: 100%; text-align: left;
             background: transparent; color: #cfe0f5; border: none; padding: 12px 12px; border-radius: 10px;
             font-size: 15px; cursor: pointer; margin-bottom: 6px; min-height: 44px; }
  .navitem:hover { background: #15518f; }
  .navitem.active { background: #e6f1fb; color: #0c447c; font-weight: 600; }
  .caret { transition: transform .15s; font-size: 11px; }
  .navitem.expanded .caret { transform: rotate(90deg); }
  .subnav { padding-left: 16px; margin-bottom: 4px; }
  .navitem.sub { font-size: 14px; padding: 9px 12px; }
  .content { flex: 1; padding: 18px; max-width: 960px; }
  h2 { margin: 0 0 12px; font-size: 18px; }
  .cards { display: flex; flex-wrap: wrap; gap: 12px; }
  .card { background: #fff; border: 1px solid #e4e9f0; border-radius: 12px; padding: 14px 16px; min-width: 150px; flex: 1; }
  .card .k { font-size: 12px; color: #7b8794; }
  .card .v { font-size: 20px; font-weight: 600; margin-top: 4px; }
  .card .sub { font-size: 12px; color: #7b8794; margin-top: 2px; }
  .tokline { display: flex; gap: 18px; flex-wrap: wrap; font-size: 13px; color: #475569; }
  .tokline b { color: #1f2933; font-size: 15px; }
  .charthead { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  .charttitle { font-size: 13px; font-weight: 600; color: #475569; }
  .segs { display: inline-flex; gap: 2px; background: #eef2f7; border-radius: 8px; padding: 2px; }
  .seg { border: none; background: transparent; color: #475569; font-size: 12px; padding: 3px 11px;
         border-radius: 6px; cursor: pointer; }
  .seg:hover { color: #0c447c; }
  .seg.active { background: #fff; color: #0c447c; font-weight: 600; box-shadow: 0 1px 2px rgba(31,41,51,.14); }
  .chartbox { position: relative; margin-top: 6px; }
  .chartbox svg { display: block; width: 100%; height: auto; }
  .chartlegend { display: flex; gap: 16px; flex-wrap: wrap; font-size: 12px; color: #475569; margin-top: 2px; }
  .chartlegend i { display: inline-block; width: 11px; height: 3px; border-radius: 2px; vertical-align: middle;
                   margin-right: 5px; }
  .charttip { position: absolute; pointer-events: none; background: #0c447c; color: #dbeafe; font-size: 12px;
              line-height: 1.55; padding: 6px 9px; border-radius: 8px; white-space: nowrap;
              transform: translate(-50%, -100%); opacity: 0; transition: opacity .12s; z-index: 5; }
  .charttip.on { opacity: 1; }
  .charttip b { color: #fff; }
  .charttip .t { color: #93c5fd; }
  .chartempty { color: #7b8794; font-size: 13px; padding: 22px 0; text-align: center; }
  table.toktbl { width: 100%; border-collapse: collapse; font-size: 13px; }
  table.toktbl th, table.toktbl td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #eef2f7; }
  table.toktbl th { color: #7b8794; font-weight: 500; font-size: 12px; }
  table.toktbl td.num, table.toktbl th.num { text-align: right; font-family: ui-monospace, Menlo, monospace; }
  .panel { background: #fff; border: 1px solid #e4e9f0; border-radius: 12px; padding: 14px; margin-top: 14px; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  select, input, button { font-size: 16px; border-radius: 10px; border: 1px solid #d4dae3; padding: 10px 12px; }
  button { background: #185fa5; color: #fff; border: none; cursor: pointer; min-height: 44px; }
  button.ghost { background: #eef2f7; color: #1f2933; }
  button:disabled { opacity: .5; cursor: default; }
  .log { font-size: 12px; color: #475569; padding: 4px 0; border-bottom: 1px dashed #eef2f7; font-family: ui-monospace, Menlo, monospace; }
  .mem-row { padding: 8px 0; border-bottom: 1px solid #eef2f7; font-size: 14px; }
  .tag { display: inline-block; font-size: 11px; padding: 2px 8px; border-radius: 999px; margin-right: 8px; }
  .tag.user { background: #e6f1fb; color: #0c447c; }
  .tag.assistant { background: #eaf3de; color: #27500a; }
  .tag.ok { background: #eaf3de; color: #27500a; }
  .tag.bad { background: #fdecea; color: #9b1c1c; }
  .mcard { background: #fff; border: 1px solid #e4e9f0; border-radius: 12px; padding: 14px; margin-bottom: 12px; }
  .mcard.active { border-color: #185fa5; box-shadow: 0 0 0 2px #cfe0f5; }
  .mname { font-size: 15px; font-weight: 600; }
  .mmeta { font-size: 12px; color: #7b8794; margin-top: 4px; }
  .kv { font-size: 13px; margin: 4px 0; }
  .kv b { display: inline-block; width: 150px; color: #475569; }
  .mcard button { margin-top: 10px; }
  .note { font-size: 12px; color: #7b8794; margin-top: 10px; }
  code.path { font-family: ui-monospace, Menlo, monospace; font-size: 12px; background: #f1f5f9; color: #334155; padding: 2px 6px; border-radius: 6px; }
  .tbl { width: 100%; border-collapse: collapse; font-size: 13px; }
  .tbl th, .tbl td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #eef2f7; }
  .tbl th { color: #7b8794; font-weight: 600; font-size: 12px; }
  .tbl td.num { font-variant-numeric: tabular-nums; }
  .tbl td.act { white-space: nowrap; }
  .tbl button { min-height: 32px; padding: 5px 10px; font-size: 13px; margin-right: 6px; }
  .tbl .empty { color: #9aa5b1; }
  .flow { font-family: ui-monospace, Menlo, monospace; font-size: 12px; padding: 4px 0; border-bottom: 1px dashed #eef2f7; white-space: pre-wrap; word-break: break-all; }
  .btnrow { display: flex; gap: 8px; margin-bottom: 12px; align-items: center; }
  .modal { position: fixed; inset: 0; background: rgba(15,30,50,.55); display: none; align-items: center; justify-content: center; z-index: 50; padding: 16px; }
  .modal:not([hidden]) { display: flex; }
  .modal[hidden] { display: none !important; }
  /* 作者样式里的 display:flex/block 会盖掉 UA 的 [hidden]，全局兜底 */
  [hidden] { display: none !important; }
  .modal-box { background: #fff; border-radius: 14px; padding: 20px; width: 100%; max-width: 460px; max-height: 90vh; overflow: auto; position: relative; }
  .modal-box .x { position: absolute; top: 12px; right: 14px; width: 30px; height: 30px; display: flex; align-items: center; justify-content: center; cursor: pointer; font-size: 22px; line-height: 1; color: #7b8794; border-radius: 8px; }
  .modal-box .x:hover { background: #eef2f7; color: #1f2933; }
  .modal-box h3 { margin: 0 0 12px; font-size: 17px; }
  .modal-box label { display: inline-block; width: 120px; font-size: 14px; color: #475569; }
  .modal-box input[type=text], .modal-box input[type=number], .modal-box select { width: calc(100% - 130px); }
  .modal-box .field { margin: 8px 0; display: flex; align-items: center; }
  .modal-box .field.check { align-items: center; }
  /* 字段多的弹窗需要滚动时，保存/取消始终贴在底部可见（不会因为内容变长而找不到按钮） */
  .modal-box .actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px;
                        position: sticky; bottom: -20px; background: #fff; padding: 12px 0 20px; z-index: 2; }
  .modal-box.wide { max-width: 720px; }
  .modal-box .field.area { display: block; }
  .modal-box .field.area label { display: block; width: auto; margin-bottom: 6px; }
  .modal-box textarea { width: 100%; min-height: 260px; resize: vertical; font-family: ui-monospace, Menlo, Consolas, monospace;
                        font-size: 13px; line-height: 1.6; border: 1px solid #d4dae3; border-radius: 10px; padding: 10px; }
  .modal-box textarea.short { min-height: 88px; font-family: inherit; font-size: 14px; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin: 2px 0 10px 130px; }
  .chip { font-size: 12px; padding: 4px 10px; border-radius: 999px; background: #eef2f7; color: #334155; cursor: pointer; }
  .chip:hover { background: #dbe7f5; }
  .doc-bots { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .tag.bot { background: #ede9fe; color: #5b21b6; }
  .tag.global { background: #eef2f7; color: #475569; }
  .doc-body { white-space: pre-wrap; font-size: 13px; color: #475569; background: #fafbfc; border: 1px solid #eef2f7;
              border-radius: 8px; padding: 10px; margin-top: 8px; max-height: 150px; overflow: auto; }
  /* 群消息列表：策略分区 + 回复判定试算 */
  #group-modal label { width: 170px; }
  #group-modal input[type=text], #group-modal input[type=number], #group-modal select { width: calc(100% - 180px); }
  #group-modal input[type=checkbox] { width: auto; padding: 0; min-height: 0; }
  #group-modal .field.area label { width: auto; }
  #group-modal .sec { margin: 16px 0 6px; padding-top: 10px; border-top: 1px solid #eef2f7;
                      font-size: 13px; font-weight: 600; color: #0c447c; }
  #group-modal .hint { font-size: 12px; color: #7b8794; margin: 2px 0 8px 180px; }
  .chain { font-size: 12px; color: #475569; line-height: 1.9; margin-top: 8px; }
  .decide { background: #fafbfc; border: 1px solid #e4e9f0; border-radius: 10px;
            padding: 10px 12px; margin-top: 10px; font-size: 13px; }
  .decide .tag { margin-right: 6px; }
  /* 回复结果卡片：试算最上方，直接给出「会不会回 / 回什么」 */
  .reply-card { border: 1px solid #cfe0f8; background: #f2f7ff; border-radius: 10px;
                padding: 10px 12px; margin: 2px 0 12px; }
  .reply-card.no { border-color: #e4e9f0; background: #f6f7f9; }
  .reply-card .rr-head { display: flex; align-items: center; gap: 8px;
                font-size: 14px; font-weight: 600; margin-bottom: 6px; }
  .reply-card .rr-text { white-space: pre-wrap; word-break: break-word; font-size: 14px;
                color: #0f172a; background: #fff; border: 1px solid #dde5ef;
                border-radius: 8px; padding: 10px; line-height: 1.7; }
  .reply-card .rr-note { font-size: 12px; color: #64748b; margin-top: 6px; line-height: 1.8; }
  .reply-card .rr-warn { color: #b45309; }
  .reply-card button { margin-top: 8px; }
  /* 多选 Rule：勾选卡片，比 <select multiple> 更适合鼠标与触屏 */
  .modal-box .field.multi { align-items: flex-start; }
  .modal-box .field.multi > label { padding-top: 12px; flex: 0 0 auto; }
  .multi-ref { flex: 1 1 auto; min-width: 0; display: flex; flex-wrap: wrap; gap: 6px;
               max-height: 148px; overflow-y: auto; padding: 8px;
               background: #fbfcfe; border: 1px solid #d4dae3; border-radius: 10px; }
  .multi-ref label.mr-item { display: inline-flex; align-items: center; gap: 6px;
               width: auto; min-height: 34px; padding: 3px 10px; margin: 0;
               font-size: 14px; color: #475569; cursor: pointer;
               background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; }
  .multi-ref label.mr-item:hover { border-color: #93b8f5; }
  .multi-ref label.mr-item input { width: 16px; height: 16px; min-height: 0; padding: 0; margin: 0; }
  .multi-ref label.mr-item input:checked + span { color: #1d4ed8; font-weight: 600; }
  .multi-ref .mr-empty { font-size: 13px; color: #94a3b8; padding: 8px; }
  .multi-ref .mr-stale { color: #b42318; }
  .multi-ref .mr-tools { width: 100%; display: flex; justify-content: flex-end;
               gap: 10px; font-size: 12px; }
  .multi-ref .mr-tools a { color: #1d4ed8; cursor: pointer; text-decoration: none; }
  select { min-height: 44px; }
  @media (max-width: 768px) {
    .layout { flex-direction: column; }
    .sidebar { width: 100%; display: flex; flex-wrap: wrap; padding: 8px; }
    .brand { display: none; }
    .navitem { width: auto; margin-bottom: 0; margin-right: 6px; white-space: nowrap; }
    .subnav { width: 100%; padding-left: 8px; }
  }
</style>
</head>
<body>
<div class="layout">
  <aside class="sidebar">
    <div class="brand">3B AI 系统</div>
    <button class="navitem has-sub" id="nav-console" data-parent="console">总控台<span class="caret">▸</span></button>
    <div class="subnav" id="sub-console" hidden>
      <button class="navitem sub" data-view="overview">系统概览</button>
      <button class="navitem sub" data-view="bot-runtime">机器人运行状态</button>
    </div>
    <button class="navitem has-sub" id="nav-chatbot" data-parent="chatbot">Chat Bot Rule<span class="caret">▸</span></button>
    <div class="subnav" id="sub-chatbot" hidden>
      <button class="navitem sub" data-view="chat-robots">机器人列表</button>
      <button class="navitem sub" data-view="chat-users">用户列表</button>
      <button class="navitem sub" data-view="chat-groups">群消息列表</button>
      <button class="navitem sub" data-view="rule">Rule 管理</button>
    </div>
    <button class="navitem has-sub" id="nav-memory" data-parent="memory">Memory System<span class="caret">▸</span></button>
    <div class="subnav" id="sub-memory" hidden>
      <button class="navitem sub" data-view="soul">Soul</button>
      <button class="navitem sub" data-view="users">Users</button>
      <button class="navitem sub" data-view="core">核心记忆</button>
      <button class="navitem sub" data-view="temp">临时记忆</button>
    </div>
    <button class="navitem has-sub" id="nav-settings" data-parent="settings">设置<span class="caret">▸</span></button>
    <div class="subnav" id="sub-settings" hidden>
      <button class="navitem sub" data-view="models">Chat 模型配置</button>
      <button class="navitem sub" data-view="obsidian">Obsidian 链接状态</button>
    </div>
  </aside>

  <main class="content">
    <!-- 1. 总控台 > 系统概览（状态卡片 + 最近对话事件） -->
    <section id="view-overview" class="view">
      <h2>总控台 › 系统概览</h2>
      <p class="mmeta">一行看板：控制台服务状态、当前生效模型、记忆与适配器规模，以及最近的对话事件流水。机器人启停与心跳请看同级的「机器人运行状态」。</p>

      <div class="cards">
        <div class="card"><div class="k">系统状态</div><div class="v" id="ov-status">-</div></div>
        <div class="card"><div class="k">当前模型</div><div class="v" id="ov-model">-</div></div>
        <div class="card"><div class="k">模型数量</div><div class="v" id="ov-providers">-</div></div>
        <div class="card"><div class="k">记忆条数</div><div class="v" id="ov-memory">-</div></div>
        <div class="card"><div class="k">已启适配器</div><div class="v" id="ov-adapters">-</div></div>
        <div class="card"><div class="k">Token 消耗（今日）</div><div class="v" id="ov-tokens">-</div>
          <div class="sub" id="ov-tokens-sub">-</div></div>
      </div>
      <div class="panel">
        <div class="btnrow" style="justify-content:space-between;">
          <strong>Token 消耗</strong>
          <span class="mmeta" id="ov-token-updated">-</span>
        </div>
        <div id="ov-token-summary" style="margin-top:8px;"></div>
        <div id="ov-token-providers" style="margin-top:10px;"></div>
        <div class="charthead" style="margin-top:14px;">
          <span class="charttitle">按天消耗趋势</span>
          <span class="segs" id="ov-token-seg">
            <button class="seg active" data-days="7">7 天</button>
            <button class="seg" data-days="14">14 天</button>
            <button class="seg" data-days="30">30 天</button>
          </span>
        </div>
        <div id="ov-token-days"></div>
        <p class="note" style="margin-top:8px;">
          统计口径：优先用接口返回的 <code>usage</code>；供应商没返回时按字数估算（中文约 1 字 = 1 token、
          英文约 4 字符 = 1 token），估算过的调用会标「估」。mock 是离线回声，不消耗 token、不计入。
          数据落盘 <code class="path" id="ov-token-path">data/token_usage.json</code>，只保留最近 90 天。
        </p>
      </div>
      <div class="panel">
        <strong>最近对话事件</strong>
        <div id="ov-logs" style="margin-top:8px;"></div>
      </div>
    </section>

    <!-- 1. 总控台 > 机器人运行状态（原总控台「机器人运行」面板整体搬过来） -->
    <section id="view-bot-runtime" class="view" hidden>
      <h2>总控台 › 机器人运行状态</h2>
      <p class="mmeta">选一个已登记的机器人后点 <b>Start Bot</b>，会用独立适配器进程接管微信收发；判定、Soul/User/Rule、模型与记忆都在本控制台完成。运行时每 5 秒自动刷新心跳、监听会话、收发统计与事件流水。</p>

      <div class="panel">
        <div class="btnrow" style="justify-content:space-between;">
          <strong>机器人运行</strong>
          <span class="mmeta" id="bot-state-badge">未启动</span>
        </div>
        <div class="row" style="margin-top:10px;">
          <select id="bot-robot" style="min-width:220px;"></select>
          <button id="bot-start">Start Bot</button>
          <button class="ghost" id="bot-stop">Stop Bot</button>
          <button class="ghost" id="bot-refresh">刷新状态</button>
        </div>
        <p class="note" id="bot-hint">Start Bot 会用独立适配器进程接管微信收发；判定、Soul/User/Rule、模型与记忆都在本控制台完成。</p>
        <div id="bot-status" style="margin-top:10px;"></div>
        <div id="bot-events" style="margin-top:10px;"></div>
      </div>

      <div class="panel">
        <strong>消息合并等待</strong>
        <div class="row" style="margin-top:10px;">
          <label for="batch-silence" class="mmeta">静默窗口（秒）</label>
          <input id="batch-silence" type="number" step="0.5" min="0.5" max="60" style="width:100px;">
          <label for="batch-maxwait" class="mmeta">封顶（秒）</label>
          <input id="batch-maxwait" type="number" step="0.5" min="1" max="120" style="width:100px;">
          <label for="batch-maxitems" class="mmeta">每批上限（条）</label>
          <input id="batch-maxitems" type="number" step="1" min="1" max="50" style="width:90px;">
          <button id="batch-save">保存</button>
          <span class="mmeta" id="batch-hint"></span>
        </div>
        <p class="note" style="margin-top:8px;">
          同一会话在<b>静默窗口</b>内收到的消息会合并成一批再处理（连发「在吗」「帮我」只回一次）；
          一批从第一条起超过<b>封顶</b>秒就强制处理（群里一直说话也不会一直压着）；
          一批最多<b>每批上限</b>条，超了先发一批。
          保存后写入 <code class="path">config/settings.yaml</code> 的 <code>bot.batch</code>，
          运行中的适配器在 <b>5 秒内随心跳自动同步</b>，无需重启机器人；正在等的这一批仍按旧窗口到期。
          上限：静默 0.5~60 秒、封顶 1~120 秒（且不短于静默）、每批 1~50 条。
        </p>
      </div>
    </section>

    <!-- 2. Chat Bot Rule > 机器人列表 -->
    <section id="view-chat-robots" class="view" hidden>
      <h2>Chat Bot Rule › 机器人列表</h2>
      <p class="mmeta">一行 = 一个机器人实例。<b>机器人名字</b>填它在应用程序里显示的昵称（例如微信昵称 <code>我的助手</code>，群消息里被 @ 时用它匹配），和用户列表里的「昵称」（人类用户）不是一回事；<b>应用程序</b>目前只做微信；<b>Soul</b> 是默认人格设定；<b>默认习惯（User）</b> 是该机器人自己的行为约定（不是对端用户画像），用户/群列表里的 User 可以覆盖它。<b>私聊回复概率</b>控制它对私聊的打扰程度（100% = 全应答，0% = 只留档不回）。两个下拉候选<b>实时来自 Obsidian vault</b>，留空 = 未指定。登记表存于 <code class="path" id="cr-path">config/chat_robots.yaml</code>。每个机器人另在 <code>Permanent memory/&lt;id&gt;/</code> 与 <code>Temporary memory/&lt;id&gt;/</code> 下有独立记忆目录。</p>
      <div class="panel">
        <div class="btnrow">
          <button id="cr-add">+ 新增机器人</button>
          <button class="ghost" id="cr-refresh">刷新</button>
          <span class="mmeta" id="cr-count"></span>
        </div>
        <div id="cr-warning"></div>
        <div id="cr-list"></div>
      </div>
      <div class="panel">
        <strong>真源目录与可选值</strong>
        <div id="cr-roots" style="margin-top:8px;"></div>
        <p class="note" style="margin-top:10px;">登记的机器人会自动出现在 <b>Memory System › Soul / Users / Rule</b> 的「机器人筛选」下拉和编辑弹窗的绑定标签里，无需再到文档里手写 ID。文档 frontmatter 的 <code>bots</code> 仍是「这篇文档对哪些机器人可见」的额外限制；这里选的 Soul 是机器人侧的默认人格，两者当前都只做配置，尚未注入 ChatEngine 的 prompt。</p>
      </div>
    </section>

    <!-- 2. Chat Bot Rule > 用户列表 -->
    <section id="view-chat-users" class="view" hidden>
      <h2>Chat Bot Rule › 用户列表</h2>
      <p class="mmeta">一行 = 一个用户（昵称）对应的 <b>Soul / User / Rule</b> 组合 + <b>所属机器人</b> + 备注。三个设定下拉候选<b>实时来自 Obsidian vault 里的 MD 文档名</b>；<b>User 是机器人习惯</b>，行上选了就覆盖机器人的默认习惯。所属机器人存稳定 id，<b>留空 = 全局通用</b>；唯一键是 <code>(所属机器人, 昵称)</code>，同一个昵称可以给不同机器人各配一行。绑定表存于 <code class="path" id="cu-path">config/chat_users.yaml</code>。</p>
      <div class="panel">
        <div class="btnrow">
          <button id="cu-add">+ 新增条目</button>
          <button class="ghost" id="cu-refresh">刷新</button>
          <span class="mmeta" id="cu-count"></span>
        </div>
        <div id="cu-warning"></div>
        <div id="cu-list"></div>
      </div>
      <div class="panel">
        <strong>真源目录（下拉候选来源）</strong>
        <div id="cu-roots" style="margin-top:8px;"></div>
      </div>
    </section>

    <!-- 2. Chat Bot Rule > 群消息列表（与用户列表同构 + 照搬旧平台回复概率） -->
    <section id="view-chat-groups" class="view" hidden>
      <h2>Chat Bot Rule › 群消息列表</h2>
      <p class="mmeta">一行 = 一个群（<b>群名称</b>）对应的 <b>Soul / User / Rule</b> 组合 + <b>所属机器人</b> + 备注，字段与「用户列表」一致，只是把昵称换成群名称；三个下拉候选同样<b>实时来自 Obsidian vault 里的 MD 文档名</b>。同一群可给不同机器人各配一行（唯一键 = 所属机器人 + 群名称），留空 = 全局通用。额外照搬了 <code>127.0.0.1:5000</code>「群聊消息接收 › 群聊回复概率」的实现逻辑，但把旧平台手填的「回复触发关键词」改成<b>从 <code>Rule/</code> 里选一篇规则文档</b>作为触发条件。绑定表存于 <code class="path" id="cg-path">config/chat_groups.yaml</code>。</p>
      <div class="panel">
        <div class="btnrow">
          <button id="cg-add">+ 新增群条目</button>
          <button class="ghost" id="cg-refresh">刷新</button>
          <span class="mmeta" id="cg-count"></span>
        </div>
        <div id="cg-warning"></div>
        <div id="cg-list"></div>
      </div>
      <div class="panel">
        <strong>群聊回复概率 · 照搬旧平台判定链（触发条件改用 Rule 规则）</strong>
        <div class="chain">
          ① <b>基本触发条件</b>：接收所有群消息 OR 被@ OR 命中该群选的 <b>Rule 规则</b>；三者都不满足就直接忽略，概率根本不参与。<br>
          ② <b>规则优先</b>：命中规则 且 开启「命中 Rule 规则时忽略概率」→ 必定回复，跳过概率。<br>
          ③ <b>概率判定</b>：否则 <code>random.randint(1,100) ≤ 回复概率</code> → 回复；0 = 总不回复，100 = 总是回复（旧平台默认 100）。<br>
          ④ <b>触发词来源</b>：所选（可多篇）Rule 文档的 frontmatter <code>keywords: [...]</code> 或正文 <code>## 触发词</code> 段，在「Rule 管理」里维护；多篇触发词合并成一个词表，任一命中即开门；所有文档都没配触发词 = 规则触发通道不启用（不误回复）。<br>
          ⑤ <b>移植差异</b>：旧平台是全局单值 + 手填关键词，这里改为<b>按群配置 + 选 Rule 文档（回复规则 / 触发规则均可多选）</b>；修掉旧平台「不夹逼 0-100、空串静默变 0、非数字静默变 100」的边界问题；默认关键词由占位符 <code>['1']</code> 改为不选规则。
        </div>
        <p class="note">当前版本只做配置维护与试算，尚未接入真实群消息接收；适配器接入后由 <code>group_reply.decide_reply()</code> 判定是否回复。</p>
      </div>
      <div class="panel">
        <strong>回复判定试算</strong>
        <div class="row" style="margin-top:8px;">
          <select id="cg-try-group" style="min-width:170px;"></select>
          <select id="cg-try-bot" style="min-width:140px;"></select>
          <input id="cg-try-content" placeholder="模拟群消息正文，如：@机器人 你好" style="flex:1;min-width:180px;">
          <input id="cg-try-robot" placeholder="机器人名（@匹配，可空）" style="width:150px;">
          <button id="cg-try">模拟判定</button>
        </div>
        <p class="note" style="margin-top:6px;">所属机器人决定用哪一行群配置（留空 = 全局通用）；机器人名只用于识别 @，留空时自动取所选机器人的登记昵称。</p>
        <p class="note" style="margin-top:4px;">「回复结果」会直接给出最终发出去的内容：命中 <code>## 固定回复</code> 时显示原文（不调模型）；否则标注由模型生成，可按需点「生成回复预览」调模型跑一次完整链路（只预览，不发送到微信）。</p>
        <div id="cg-decide" class="decide">（选一个已登记的群，输入消息后点「模拟判定」；不选群则用默认策略试算）</div>
      </div>
      <div class="panel">
        <strong>真源目录（下拉候选来源）</strong>
        <div id="cg-roots" style="margin-top:8px;"></div>
      </div>
    </section>

    <!-- 2. Chat Bot Rule > Rule 管理（文档库：vault 根级 Rule/） -->
    <section id="view-rule" class="view" hidden>
      <h2>Chat Bot Rule › Rule 管理</h2>
      <p class="mmeta">Rule 是<b>回复规则知识库</b>：在里面限定该说什么、不该说什么、回复语气与格式等。真源目录 <code class="path" id="rule-path">Rule/</code>（vault 根级，与 3B-Memory 平级）：一篇 MD = 一份规则，支持新增 / 编辑 / 改名 / 删除，改动直接写入 Obsidian。frontmatter 的 <code>bots</code> 留空 = 全局通用。</p>
      <div class="panel">
        <div class="btnrow" style="margin-bottom:10px;">
          <button id="rule-add">+ 新增 Rule</button>
          <label for="rule-bot" class="mmeta">机器人筛选</label>
          <select id="rule-bot"></select>
          <button class="ghost" id="rule-refresh">刷新</button>
          <span class="mmeta" id="rule-count"></span>
        </div>
        <div id="rule-warning"></div>
        <div id="rule-list"></div>
      </div>
      <div class="panel">
        <strong>怎么用</strong>
        <div class="kv" style="margin-top:8px;"><b>① 写规则</b>点「+ 新增 Rule」，Markdown 正文里写限定条件与话术约束</div>
        <div class="kv"><b>② 绑定用户</b>到「用户列表」把某个昵称的 Rule 下拉选成这份文档</div>
        <div class="kv"><b>③ 分机器人</b>用 frontmatter 的 <code>bots</code> 绑定，一份规则可复用给多个机器人</div>
        <div class="kv"><b>当前状态</b>只做文档的维护与绑定，尚未把规则文本注入 ChatEngine 的 prompt</div>
      </div>
    </section>

    <!-- 3. Memory System > Soul（文档库：3B-Memory/Soul） -->
    <section id="view-soul" class="view" hidden>
      <h2>Memory System › Soul</h2>
      <p class="mmeta">Soul 是 <b>人格 / 角色设定</b>。真源目录 <code class="path" id="soul-path">3B-Memory/Soul/</code>：一篇 MD = 一个 Soul，支持新增 / 编辑 / 改名 / 删除，改动直接写入 Obsidian。frontmatter 的 <code>bots</code> 决定它属于哪些机器人——<b>留空 = 全局通用</b>，填写后仅对应机器人可用。</p>
      <div class="panel">
        <div class="btnrow" style="margin-bottom:10px;">
          <button id="soul-add">+ 新增 Soul</button>
          <label for="soul-bot" class="mmeta">机器人筛选</label>
          <select id="soul-bot"></select>
          <button class="ghost" id="soul-refresh">刷新</button>
          <span class="mmeta" id="soul-count"></span>
        </div>
        <div id="soul-warning"></div>
        <div id="soul-list"></div>
      </div>
      <div class="panel">
        <strong>关联记忆维度（只读聚合 · 来自核心记忆 frontmatter，不编造）</strong>
        <div id="soul-entities" style="margin-top:8px;"></div>
      </div>
    </section>

    <!-- 3. Memory System > Users（文档库：3B-Memory/Users） -->
    <section id="view-users" class="view" hidden>
      <h2>Memory System › Users</h2>
      <p class="mmeta">Users 是 <b>用户画像 / 偏好设定</b>。真源目录 <code class="path" id="users-path">3B-Memory/Users/</code>：一篇 MD = 一个 User，同样支持新增 / 编辑 / 改名 / 删除，并用 <code>bots</code> 绑定机器人。不同机器人因此可以对应完全不同的 Soul 与 Users 组合。</p>
      <div class="panel">
        <div class="btnrow" style="margin-bottom:10px;">
          <button id="users-add">+ 新增 User</button>
          <label for="users-bot" class="mmeta">机器人筛选</label>
          <select id="users-bot"></select>
          <button class="ghost" id="users-refresh">刷新</button>
          <span class="mmeta" id="users-count"></span>
        </div>
        <div id="users-warning"></div>
        <div id="users-list"></div>
      </div>
      <div class="panel">
        <strong>关联记忆维度（只读聚合 · 来自核心记忆 frontmatter，不编造）</strong>
        <div id="users-entities" style="margin-top:8px;"></div>
      </div>
    </section>

    <!-- 3. Memory System > 核心记忆（原 Memory System 面板整套迁入） -->
    <section id="view-core" class="view" hidden>
      <h2>Memory System › 核心记忆</h2>
      <p class="mmeta">长期记忆唯一真源 = <b>Obsidian</b>，存放于 <code class="path" id="core-path">3B-Memory/Permanent memory/&lt;机器人ID&gt;/</code>：机器人在 <b>Permanent memory 下面各占一层目录</b>，目录下再按 <code>&lt;会话&gt;__&lt;Soul&gt;/</code> 分，一条记忆一篇笔记。选「全部机器人」看汇总视图；不带机器人 ID 的顶层路径是迁移前的 legacy 数据，仍可读但不再写入。保留旧平台 50 条上限 / 淘汰评分逻辑，注入改为 top-k 检索。</p>
      <div class="panel" style="margin-bottom:12px;">
        <strong>系统状态</strong>
        <div id="mem-status" style="margin-top:8px;"></div>
      </div>
      <div class="panel">
        <div class="row" style="margin-bottom:10px;">
          <label>机器人</label>
          <select id="mem-bot" style="min-width:160px;"></select>
          <label>会话ID</label>
          <input id="mem-session" value="default" style="width:160px;">
          <span class="mmeta">核心记忆 <b id="mem-count">0</b> 条</span>
          <button class="ghost" id="mem-refresh">刷新</button>
          <button class="ghost" id="mem-summarize">立即总结</button>
        </div>
        <div id="mem-list"></div>
      </div>
      <div class="panel" style="margin-top:12px;">
        <strong>从 127.0.0.1:5000 迁移旧核心记忆</strong>
        <div class="row" style="margin-top:8px;">
          <input id="mem-migrate-root" style="flex:1;" value="runtime/wechat">
          <button class="ghost" id="mem-migrate">导入 vault</button>
        </div>
        <p class="note" id="mem-migrate-result"></p>
      </div>
    </section>

    <!-- 3. Memory System > 临时记忆（从原面板拆出） -->
    <section id="view-temp" class="view" hidden>
      <h2>Memory System › 临时记忆</h2>
      <p class="mmeta">对话流水存放于 <code class="path" id="temp-path">3B-Memory/Temporary memory/&lt;机器人ID&gt;/</code>：与核心记忆同构，机器人各占一层目录。每轮对话逐行 append，是核心记忆的待压缩原料。保留旧平台 <b>30 行触发 / 60 秒轮询 / 「/总结」</b>，总结成功后清空流水。本地文件直写 vault 磁盘目录，不走 MCP，保持轻量。</p>
      <div class="panel" style="margin-bottom:12px;">
        <strong>流水状态</strong>
        <div id="temp-status" style="margin-top:8px;"></div>
      </div>
      <div class="panel">
        <div class="row" style="margin-bottom:10px;">
          <label>机器人</label>
          <select id="temp-bot" style="min-width:160px;"></select>
          <label>会话ID</label>
          <input id="temp-session" value="default" style="width:160px;">
          <button class="ghost" id="temp-refresh">刷新</button>
          <button class="ghost" id="temp-summarize">立即总结</button>
          <button class="ghost" id="temp-clear">清空临时记忆</button>
        </div>
        <div id="temp-list"></div>
      </div>
    </section>

    <!-- 4. 设置 > Chat 模型配置（从 127.0.0.1:5000 旧平台迁入，已排除辅助模型） -->
    <section id="view-models" class="view" hidden>
      <h2>设置 · Chat 模型配置</h2>
      <p class="mmeta">以下供应商从 <code>127.0.0.1:5000</code> 旧平台「Chat 模型配置」区块迁入（已排除「辅助模型」部分）。支持新增 / 编辑 / 删除，改动即时写入 settings.yaml。</p>
      <div class="btnrow">
        <button id="model-add">+ 新增模型</button>
        <span class="mmeta">API Key 可用 <code>${ENV}</code> 占位符引用环境变量（不写明文）</span>
      </div>
      <div id="model-list"></div>
    </section>

    <!-- 模型新增/编辑弹窗 -->
    <div id="modal" class="modal" hidden>
      <div class="modal-box">
        <span class="x" id="modal-x" title="关闭">×</span>
        <h3 id="modal-title">编辑模型</h3>
        <div class="field"><label>名称</label><input id="f-name" type="text" placeholder="如 deepseek / my-3b"></div>
        <div class="field"><label>类型</label><input id="f-type" type="text" placeholder="openai / mock"></div>
        <div class="field"><label>Base URL</label><input id="f-base" type="text" placeholder="https://.../v1"></div>
        <div class="field"><label>API Key</label><input id="f-key" type="text" placeholder="${DEEPSEEK_API_KEY} 或明文"></div>
        <div class="field"><label>模型名</label><input id="f-model" type="text" placeholder="gpt-4o-mini"></div>
        <div class="field"><label>温度</label><input id="f-temp" type="number" step="0.1" min="0" max="2"></div>
        <div class="field"><label>最大 Token</label><input id="f-max" type="number" step="1" min="1"></div>
        <div class="field check"><label>强制去除括号</label><input id="f-rmp" type="checkbox"></div>
        <p class="note" id="modal-hint"></p>
        <div class="actions">
          <button class="ghost" id="modal-cancel">取消</button>
          <button id="modal-save">保存</button>
        </div>
      </div>
    </div>

    <!-- 5. 设置 > Obsidian 链接状态 -->
    <section id="view-obsidian" class="view" hidden>
      <h2>设置 · Obsidian 链接状态</h2>
      <p class="mmeta">走标准 MCP 协议实时握手并校验仓库身份。API Key 一律<b>不写明文</b>：运行时自动从插件 data.json 读取，或填 <code>${ENV}</code> 引用环境变量。</p>
      <div class="panel">
        <div class="row" style="margin-bottom:10px;">
          <button id="obs-refresh">刷新状态</button>
          <button class="ghost" id="obs-edit">编辑配置</button>
          <span class="mmeta" id="obs-updated"></span>
        </div>
        <div id="obs-status"></div>
      </div>
    </section>

    <!-- Obsidian 配置编辑弹窗 -->
    <div id="obs-modal" class="modal" hidden>
      <div class="modal-box">
        <span class="x" id="obs-modal-x" title="关闭">×</span>
        <h3>编辑 Obsidian 配置</h3>
        <div class="field"><label>Endpoint（MCP 路径 /mcp/）</label><input id="f-obs-endpoint" type="text" placeholder="http://127.0.0.1:27122/mcp/"></div>
        <div class="field"><label>目标仓库名</label><input id="f-obs-vaultname" type="text" placeholder="WechatBot-KB"></div>
        <div class="field"><label>本地仓库路径（可填相对包根路径）</label><input id="f-obs-vault" type="text" placeholder="vault/WechatBot-KB"></div>
        <div class="field"><label>API Key（仅 ${ENV} 占位符）</label><input id="f-obs-key" type="text" placeholder="留空 = 自动从插件 data.json 读取"></div>
        <p class="note" id="obs-modal-hint"></p>
        <div class="actions">
          <button class="ghost" id="obs-modal-cancel">取消</button>
          <button id="obs-modal-save">保存</button>
        </div>
      </div>
    </div>

    <!-- Soul / Users 文档新增 / 编辑弹窗 -->
    <div id="doc-modal" class="modal" hidden>
      <div class="modal-box wide">
        <span class="x" id="doc-modal-x" title="关闭">×</span>
        <h3 id="doc-modal-title">新增设定文档</h3>
        <div class="field"><label>名称（文件名）</label><input id="f-doc-name" type="text" placeholder="如 温柔助手 / 3B 客服"></div>
        <div class="field"><label>描述</label><input id="f-doc-desc" type="text" placeholder="一句话说明（可选）"></div>
        <div class="field"><label>绑定机器人</label><input id="f-doc-bots" type="text" placeholder="留空 = 全局通用；多个用英文逗号分隔"></div>
        <div class="chips" id="doc-robot-chips"></div>
        <div class="field" id="f-doc-keywords-wrap" hidden><label>触发词（仅 Rule）</label><input id="f-doc-keywords" type="text" placeholder="如：你好, 报价, 咨询（英文/中文逗号或空格分隔）"></div>
        <div class="hint" id="f-doc-keywords-hint" hidden>群消息列表把这篇 Rule 选作触发规则时（可同时选多篇、词表合并），消息包含任一触发词即命中规则。留空 = 这篇不贡献触发词；也可在正文写 <code>## 触发词</code> 段代替。</div>
        <div class="field area"><label>Markdown 正文</label><textarea id="f-doc-body" placeholder="# 设定 / 回复规则&#10;&#10;在这里写 Soul / User / Rule 的内容，支持 Markdown。"></textarea></div>
        <p class="note" id="doc-modal-hint"></p>
        <div class="actions">
          <button class="ghost" id="doc-modal-cancel">取消</button>
          <button id="doc-modal-save">保存</button>
        </div>
      </div>
    </div>

    <!-- Chat Bot Rule > 机器人列表 新增 / 编辑弹窗 -->
    <div id="robot-modal" class="modal" hidden>
      <div class="modal-box">
        <span class="x" id="robot-modal-x" title="关闭">×</span>
        <h3 id="robot-modal-title">新增机器人</h3>
        <div class="field"><label>机器人名字</label><input id="f-cr-name" type="text" placeholder="如 小助手（微信里显示的昵称）"></div>
        <div class="field"><label>应用程序</label><select id="f-cr-app"></select></div>
        <div class="field"><label>Soul（默认人格）</label><select id="f-cr-soul"></select></div>
        <div class="field"><label>默认习惯 User</label><select id="f-cr-user"></select></div>
        <div class="field"><label>私聊回复概率</label><select id="f-cr-dm"></select></div>
        <div class="hint">私聊没有「触发词」这类网关，登记了就是随时可回，所以用概率控制打扰程度：<b>100% = 全应答</b>（收到就回），50% ≈ 看心情，0% = 只留档不回。群聊概率在「群消息列表」里按群单独配。</div>
        <p class="note" id="robot-modal-hint"></p>
        <div class="actions">
          <button class="ghost" id="robot-modal-cancel">取消</button>
          <button id="robot-modal-save">保存</button>
        </div>
      </div>
    </div>

    <!-- Chat Bot Rule > 用户列表 新增 / 编辑弹窗 -->
    <div id="user-modal" class="modal" hidden>
      <div class="modal-box">
        <span class="x" id="user-modal-x" title="关闭">×</span>
        <h3 id="user-modal-title">新增用户条目</h3>
        <div class="field"><label>昵称</label><input id="f-cu-nickname" type="text" placeholder="如 张三 / 客服号A"></div>
        <div class="field"><label>所属机器人</label><select id="f-cu-robot"></select></div>
        <div class="field"><label>Soul</label><select id="f-cu-soul"></select></div>
        <div class="field"><label>User</label><select id="f-cu-user"></select></div>
        <div class="field multi"><label>Rule（回复规则 · 可多选）</label><div id="f-cu-rules" class="multi-ref"></div></div>
        <div class="field area"><label>备注</label><textarea id="f-cu-note" class="short" placeholder="可选，如客户等级 / 使用场景"></textarea></div>
        <p class="note" id="user-modal-hint"></p>
        <div class="actions">
          <button class="ghost" id="user-modal-cancel">取消</button>
          <button id="user-modal-save">保存</button>
        </div>
      </div>
    </div>

    <!-- Chat Bot Rule > 群消息列表 新增 / 编辑弹窗 -->
    <div id="group-modal" class="modal" hidden>
      <div class="modal-box wide">
        <span class="x" id="group-modal-x" title="关闭">×</span>
        <h3 id="group-modal-title">新增群条目</h3>
        <div class="sec">基本绑定（与用户列表一致）</div>
        <div class="field"><label>群名称</label><input id="f-cg-name" type="text" placeholder="如 产品交流群 / 客户群A"></div>
        <div class="field"><label>所属机器人</label><select id="f-cg-robot"></select></div>
        <div class="field"><label>Soul</label><select id="f-cg-soul"></select></div>
        <div class="field"><label>User</label><select id="f-cg-user"></select></div>
        <div class="field multi"><label>Rule（回复规则 · 可多选）</label><div id="f-cg-rules" class="multi-ref"></div></div>
        <div class="field area"><label>备注</label><textarea id="f-cg-note" class="short" placeholder="可选，如群用途 / 使用场景"></textarea></div>
        <div class="sec">群聊回复策略（照搬 127.0.0.1:5000，触发条件改用 Rule 规则）</div>
        <div class="field"><label>群聊回复概率</label><select id="f-cg-prob"></select></div>
        <div class="hint">满足基本触发条件后实际回复的概率；<b>100% = 总是回复，0% = 总不回复</b>。中间几档人为拉开区分度：10% 几乎不打扰、30% 偶尔搭话、50% 看心情、70% 积极但会漏。私聊概率在「机器人列表」里按机器人配。</div>
        <div class="field check"><label>命中 Rule 规则时忽略概率</label><input id="f-cg-ignore" type="checkbox" checked></div>
        <div class="hint">开启后，命中规则必定回复，无视上方概率（此选项优先于回复概率）。</div>
        <div class="field check"><label>接收所有群聊消息</label><input id="f-cg-all" type="checkbox"></div>
        <div class="field check"><label>被@时回复</label><input id="f-cg-at" type="checkbox"></div>
        <div class="field check"><label>Rule 规则触发回复</label><input id="f-cg-rulereply" type="checkbox" checked></div>
        <div class="field multi"><label>触发规则（门禁判定 · 可多选）</label><div id="f-cg-rule-triggers" class="multi-ref"></div></div>
        <div class="hint"><b>上面两个 Rule 不是重复项</b>：上方「回复规则」决定机器人<b>说什么</b>（注入模型 prompt，可多选、按顺序同时生效）；这里「触发规则」只决定<b>要不要开口</b>（只读各文档的 keywords / <code>## 触发词</code> 段做门禁，也可多选，多篇触发词合并后任一命中即触发）。删掉上方回复规则会让机器人完全没有规则约束；删掉这里则规则触发通道不启用。候选都来自 vault 的 <code>Rule/</code> 目录，可选同一篇。</div>
        <p class="note" id="group-modal-hint"></p>
        <div class="actions">
          <button class="ghost" id="group-modal-cancel">取消</button>
          <button id="group-modal-save">保存</button>
        </div>
      </div>
    </div>
  </main>
</div>
<script>
const $ = (s, r=document) => r.querySelector(s);
const $$ = (s, r=document) => [...r.querySelectorAll(s)];
async function api(path, opts){
  // 统一超时：没有超时的 fetch 一旦卡住，页面会停在「空」的状态且无法自愈
  const o = Object.assign({}, opts || {});
  const ms = o.timeout || 60000; delete o.timeout;
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ms);
  try {
    const r = await fetch(path, Object.assign({ signal: ctl.signal }, o));
    const text = await r.text();
    if(!r.ok) throw new Error('HTTP '+r.status+' '+(text||'').slice(0,140));
    return text ? JSON.parse(text) : {};
  } finally { clearTimeout(timer); }
}
function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

const PARENT_OF = {overview:'console', 'bot-runtime':'console',
                   'chat-robots':'chatbot', 'chat-users':'chatbot', 'chat-groups':'chatbot', rule:'chatbot',
                   soul:'memory', users:'memory', core:'memory', temp:'memory',
                   models:'settings', obsidian:'settings'};
const PARENTS = ['console','chatbot','memory','settings'];
let currentView = 'overview';
function showView(v){
  closeAllModals();
  currentView = v;
  // 离开「机器人运行状态」就停掉 5 秒轮询，避免在别的页面空转打接口
  if(v !== 'bot-runtime' && botPollTimer){ clearInterval(botPollTimer); botPollTimer = null; }
  $$('.navitem').forEach(b => b.classList.toggle('active', b.dataset.view===v));
  const p = PARENT_OF[v] || '';
  PARENTS.forEach(name=>{
    const btn = $('#nav-'+name), sub = $('#sub-'+name), on = (p===name);
    btn.classList.toggle('active', on);
    btn.classList.toggle('expanded', on);
    sub.hidden = !on;
  });
  $$('.view').forEach(s => s.hidden = (s.id !== 'view-'+v));
  const loaders = {overview:loadOverview, 'bot-runtime':loadBotPage, 'chat-robots':loadChatRobots,
                   'chat-users':loadChatUsers, 'chat-groups':loadChatGroups,
                   rule:()=>loadDocs('rule'),
                   soul:()=>loadDocs('soul'), users:()=>loadDocs('users'),
                   core:loadMemory, temp:loadTemp, models:loadModels, obsidian:loadObsidian};
  if(loaders[v]) loaders[v]();
}
function toggleParent(name, def){
  const sub = $('#sub-'+name);
  if(PARENT_OF[currentView]===name && !sub.hidden){
    sub.hidden = true; $('#nav-'+name).classList.remove('expanded'); return;
  }
  showView(def);   // 展开即进入默认子页：Chat Bot Rule -> 机器人列表 / Memory System -> 核心记忆 / 设置 -> 模型配置
}

async function loadOverview(){
  const d = await api('/api/overview');
  $('#ov-status').textContent = '运行中';
  $('#ov-model').textContent = d.active_model;
  $('#ov-providers').textContent = d.providers.length;
  $('#ov-memory').textContent = d.memory_count;
  $('#ov-adapters').textContent = (d.adapters||[]).join(', ');
  const log = $('#ov-logs'); log.innerHTML='';
  (d.logs||[]).slice().reverse().forEach(e=>{
    const div=document.createElement('div'); div.className='log';
    div.textContent = '['+e.ts+'] '+e.session+': '+e.msg;
    log.appendChild(div);
  });
  if(!(d.logs||[]).length){ log.textContent='（暂无对话事件；消息适配器接入后这里会显示）'; }
  renderTokens(d.tokens);
  if(tokenDaysPref !== 7) loadTokenDays(tokenDaysPref);   // 记住上次选的天数
}

/* ---------- Token 消耗 ---------- */
function fmtN(n){ return Number(n||0).toLocaleString('en-US'); }
function tokLine(label, o){
  o = o || {};
  return '<span>' + label + ' <b>' + fmtN(o.total) + '</b>'
       + ' <span class="mmeta">入 ' + fmtN(o.prompt) + ' / 出 ' + fmtN(o.completion)
       + ' · ' + fmtN(o.calls) + ' 次</span></span>';
}
function renderTokens(u){
  if(!u) return;
  const today = u.today || {}, week = u.week || {}, total = u.total || {};

  $('#ov-tokens').textContent = fmtN(today.total);
  $('#ov-tokens-sub').textContent = '入 ' + fmtN(today.prompt) + ' / 出 ' + fmtN(today.completion)
    + ' · ' + fmtN(today.calls) + ' 次调用';
  $('#ov-token-updated').textContent = '更新于 ' + (u.updated || '-');

  $('#ov-token-summary').innerHTML = '<div class="tokline">'
    + tokLine('今日', today) + tokLine('近 ' + (u.days||7) + ' 天', week) + tokLine('累计', total)
    + (u.estimated_week ? '<span class="mmeta">其中 ' + fmtN(u.estimated_week) + ' 次按字数估算</span>' : '')
    + '</div>';

  // 按供应商
  const ps = u.providers || [];
  if(!ps.length){
    $('#ov-token-providers').innerHTML =
      '<div class="log">（还没有真实模型调用；mock 是离线回声，不消耗 token）</div>';
  } else {
    const rows = ps.map(p => '<tr><td>' + esc(p.provider || '-') + '</td>'
      + '<td class="mmeta">' + esc(p.model || '-') + '</td>'
      + '<td class="num">' + fmtN(p.calls) + '</td>'
      + '<td class="num">' + fmtN(p.prompt) + '</td>'
      + '<td class="num">' + fmtN(p.completion) + '</td>'
      + '<td class="num"><b>' + fmtN(p.total) + '</b></td></tr>').join('');
    $('#ov-token-providers').innerHTML = '<table class="toktbl"><thead><tr>'
      + '<th>供应商</th><th>模型</th><th class="num">调用</th><th class="num">输入</th>'
      + '<th class="num">输出</th><th class="num">合计</th></tr></thead><tbody>'
      + rows + '</tbody></table>';
  }

  // 按天趋势：折线图（输入 / 输出两条线，hover 看当日明细）
  $$('#ov-token-seg .seg').forEach(b => b.classList.toggle('active', (+b.dataset.days) === (u.days || 7)));
  renderTokenChart(u.series || [], u.days || 7);
}

/* ---------- Token 折线图（内联 SVG，无外部依赖） ---------- */
const TOK_COLORS = {prompt: '#185fa5', completion: '#d97706'};
let tokenDaysPref = 7;                            // 天数切换记在本地，刷新后保持
try {
  const v = +(localStorage.getItem('wb_tok_days') || 7);
  if([7, 14, 30].indexOf(v) >= 0) tokenDaysPref = v;
} catch(e){}

function fmtAxis(n){
  n = Number(n || 0);
  if(n >= 100000000) return (n / 100000000).toFixed(1).replace(/[.]0$/, '') + '亿';
  if(n >= 10000) return (n / 10000).toFixed(1).replace(/[.]0$/, '') + '万';
  return fmtN(Math.round(n));
}
function niceScale(maxV, steps){
  const raw = Math.max(maxV, 1) / steps;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  const mult = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
  const step = Math.max(1, mult * mag);           // token 数不出现小数刻度
  return {max: step * steps, step: step};
}
function renderTokenChart(series, days){
  const el = $('#ov-token-days');
  if(!el) return;
  const pts = (series || []).map(s => ({
    date: String(s.date || ''), total: +s.total || 0,
    prompt: +s.prompt || 0, completion: +s.completion || 0, calls: +s.calls || 0
  }));
  const sum = pts.reduce((a, p) => a + p.total, 0);
  if(!pts.length || !sum){
    el.innerHTML = '<div class="chartempty">最近 ' + days + ' 天没有真实模型调用记录'
      + '（mock 是离线回声，不消耗 token）</div>';
    return;
  }

  const W = 680, H = 220, L = 54, R = 16, T = 16, B = 30;
  const iw = W - L - R, ih = H - T - B, n = pts.length;
  const maxV = Math.max(...pts.map(p => Math.max(p.prompt, p.completion)), 1);
  const sc = niceScale(maxV, 4);
  const xAt = i => L + (n === 1 ? iw / 2 : i * iw / (n - 1));
  const yAt = v => T + ih - (Math.min(v, sc.max) / sc.max) * ih;

  let grid = '';
  for(let k = 0; k <= 4; k++){
    const v = sc.step * k, y = yAt(v).toFixed(1);
    grid += '<line x1="' + L + '" y1="' + y + '" x2="' + (L + iw) + '" y2="' + y + '" stroke="#eef2f7"/>'
          + '<text x="' + (L - 8) + '" y="' + y + '" dy="3.5" text-anchor="end" font-size="11" fill="#9aa5b1">'
          + fmtAxis(v) + '</text>';
  }
  // X 轴标签抽稀：最多 8~9 个，最后一天必留；与末尾过近的抽稀点让位，避免两个日期叠在一起
  const every = Math.ceil(n / 8);
  const xidx = [];
  for(let i = 0; i < n; i += every) xidx.push(i);
  if(xidx[xidx.length - 1] !== n - 1){
    if(n - 1 - xidx[xidx.length - 1] < every * 0.6) xidx.pop();
    xidx.push(n - 1);
  }
  let xlab = '';
  xidx.forEach(i => {
    const first = i === 0, last = i === n - 1;
    const anchor = first ? 'start' : (last ? 'end' : 'middle');
    const x = xAt(i) + (first ? -2 : (last ? 2 : 0));
    xlab += '<text x="' + x.toFixed(1) + '" y="' + (H - 10) + '" text-anchor="' + anchor
          + '" font-size="11" fill="#9aa5b1">' + esc(pts[i].date.slice(5)) + '</text>';
  });

  const area = pts.map((p, i) => (i ? 'L' : 'M') + xAt(i).toFixed(1) + ' ' + yAt(p.prompt).toFixed(1)).join(' ')
    + ' L' + xAt(n - 1).toFixed(1) + ' ' + (T + ih) + ' L' + xAt(0).toFixed(1) + ' ' + (T + ih) + ' Z';
  const line = key => pts.map((p, i) => (i ? 'L' : 'M') + xAt(i).toFixed(1) + ' ' + yAt(p[key]).toFixed(1)).join(' ');
  const dots = key => pts.map((p, i) =>
    '<circle cx="' + xAt(i).toFixed(1) + '" cy="' + yAt(p[key]).toFixed(1) + '" r="2.6" fill="#fff" stroke="'
    + TOK_COLORS[key] + '" stroke-width="1.8"/>').join('');
  const hits = pts.map((p, i) => {
    const w = n === 1 ? iw : iw / (n - 1);
    const x = Math.max(L, xAt(i) - w / 2);
    return '<rect class="hit" data-i="' + i + '" x="' + x.toFixed(1) + '" y="' + T + '" width="'
      + w.toFixed(1) + '" height="' + ih + '" fill="transparent"/>';
  }).join('');

  el.innerHTML = '<div class="chartbox">'
    + '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="xMidYMid meet" role="img"'
    + ' aria-label="Token 消耗按天趋势">'
    + '<defs><linearGradient id="tokArea" x1="0" y1="0" x2="0" y2="1">'
    + '<stop offset="0%" stop-color="#185fa5" stop-opacity="0.20"/>'
    + '<stop offset="100%" stop-color="#185fa5" stop-opacity="0.01"/></linearGradient></defs>'
    + grid + xlab
    + '<path d="' + area + '" fill="url(#tokArea)"/>'
    + '<line id="tok-vline" x1="0" y1="' + T + '" x2="0" y2="' + (T + ih)
    + '" stroke="#94a3b8" stroke-dasharray="3 3" opacity="0"/>'
    + '<path d="' + line('prompt') + '" fill="none" stroke="' + TOK_COLORS.prompt
    + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
    + '<path d="' + line('completion') + '" fill="none" stroke="' + TOK_COLORS.completion
    + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
    + dots('prompt') + dots('completion')
    + '<circle id="tok-hover" r="4.5" fill="#fff" stroke="#0c447c" stroke-width="2" opacity="0"/>'
    + hits + '</svg>'
    + '<div class="charttip" id="tok-tip"></div></div>'
    + '<div class="chartlegend">'
    + '<span><i style="background:' + TOK_COLORS.prompt + '"></i>输入 token</span>'
    + '<span><i style="background:' + TOK_COLORS.completion + '"></i>输出 token</span>'
    + '<span class="mmeta">悬停查看当日合计</span></div>';

  const box = el.querySelector('.chartbox');
  const tip = el.querySelector('#tok-tip');
  const vline = el.querySelector('#tok-vline');
  const hover = el.querySelector('#tok-hover');
  const show = i => {
    const p = pts[i];
    const cx = xAt(i), cy = yAt(Math.max(p.prompt, p.completion));
    const w = box.clientWidth || W, k = w / W;
    const wd = '日一二三四五六'[new Date(p.date + 'T00:00:00').getDay()];
    tip.innerHTML = '<b>' + esc(p.date) + ' 周' + wd + '</b><br>合计 ' + fmtN(p.total)
      + ' · ' + fmtN(p.calls) + ' 次调用<br><span class="t">入</span> ' + fmtN(p.prompt)
      + ' <span class="t">出</span> ' + fmtN(p.completion);
    tip.style.left = Math.min(Math.max(cx * k, 76), Math.max(w - 76, 76)) + 'px';
    tip.style.top = Math.max(cy * k - 10, 58) + 'px';
    tip.classList.add('on');
    vline.setAttribute('x1', cx); vline.setAttribute('x2', cx); vline.setAttribute('opacity', 1);
    hover.setAttribute('cx', cx); hover.setAttribute('cy', cy); hover.setAttribute('opacity', 1);
  };
  el.querySelectorAll('rect.hit').forEach(r => r.addEventListener('mouseenter', () => show(+r.dataset.i)));
  box.addEventListener('mouseleave', () => {
    tip.classList.remove('on');
    vline.setAttribute('opacity', 0);
    hover.setAttribute('opacity', 0);
  });
}

/* 切换折线图天数：7 / 14 / 30，走已存在的 /api/usage/tokens?days=N */
async function loadTokenDays(n){
  tokenDaysPref = n;
  try { localStorage.setItem('wb_tok_days', String(n)); } catch(e){}
  const seg = $('#ov-token-seg');
  if(seg) $$('#ov-token-seg .seg').forEach(b => b.classList.toggle('active', (+b.dataset.days) === n));
  try{
    renderTokens(await api('/api/usage/tokens?days=' + n));
  }catch(e){
    const el = $('#ov-token-days');
    if(el) el.innerHTML = '<div class="chartempty">读取失败：' + esc(String(e)) + '</div>';
  }
}

/* ---------- Start Bot / Stop Bot ---------- */
const BOT_STATE_TEXT = {stopped:'未启动', starting:'启动中…', running:'运行中',
                        stopping:'停止中…', error:'异常', stalled:'心跳超时'};
let botPollTimer = null;

async function loadBotRuntime(){
  let d = null;
  try { d = await api('/api/bot/runtime'); }
  catch(e){ $('#bot-hint').textContent = '读取运行状态失败：'+e; return; }
  const st = BOT_STATE_TEXT[d.state] || d.state;
  const badge = $('#bot-state-badge');
  badge.textContent = st + (d.robot ? ' · '+d.robot.name : '');
  badge.className = 'mmeta';
  badge.style.color = (d.state==='running') ? 'var(--ok,#1a7f37)'
                     : (d.state==='error' ? 'var(--danger,#c62828)' : '');

  // 机器人下拉：候选来自机器人列表
  const sel = $('#bot-robot');
  if(sel && !sel.dataset.filled){
    try {
      const r = await api('/api/chat/robots');
      sel.innerHTML='';
      (r.robots||[]).forEach(x=>{
        const o=document.createElement('option'); o.value=x.name;
        o.textContent=x.name+'（'+(r.app_labels[x.app]||x.app)+'）'; sel.appendChild(o);
      });
      // 默认选中上次启动过的机器人（浏览器本地记住），避免默认落在列表第一项
      const last = localStorage.getItem('bot:lastRobot');
      if(last && [...sel.options].some(o=>o.value===last)) sel.value = last;
      sel.dataset.filled='1';
    } catch(e){}
  }
  if(d.robot && sel) sel.value = d.robot.name;

  // 启动失败但适配器已报出真实登录昵称：自动切到对应机器人，省去用户手选
  const nick = (d.adapter||{}).nickname || '';
  if(d.state==='error' && nick && sel && !d.robot){
    if([...sel.options].some(o=>o.value===nick)){
      if(sel.value !== nick){
        sel.value = nick;
        $('#bot-hint').textContent = '已自动切换到实际登录的微信「'+nick+'」，请再点一次 Start Bot。';
      }
    } else {
      $('#bot-hint').textContent = '实际登录的微信是「'+nick+'」，但机器人列表里没有这条，请先到机器人列表新增。';
    }
  }

  const rows = [];
  rows.push(kvRow('状态', esc(st) + (d.heartbeat_age!=null ? ' · 心跳 '+d.heartbeat_age+'s 前' : '')));
  if(d.robot) rows.push(kvRow('机器人', esc(d.robot.name)+' · <code class="path">'+esc(d.robot.id)+'</code>'
      + ' · 私聊概率 '+(d.robot.dm_reply_probability==null?100:d.robot.dm_reply_probability)+'%'));
  if(d.pid) rows.push(kvRow('适配器进程', 'pid '+d.pid+' · 已运行 '+d.uptime+'s'));
  if(d.adapter && Object.keys(d.adapter).length) rows.push(kvRow('适配器信息', esc(JSON.stringify(d.adapter))));
  rows.push(kvRow('监听会话', (d.listen_count||0)+' 个' + ((d.listen||[]).length
      ? ' · '+d.listen.map(x=>esc(x.name)+'('+(x.chat_type==='group'?'群':'私聊')+')').join('、') : '')));
  const s = d.stats||{};
  rows.push(kvRow('统计', '收到 '+s.inbound+' · 回复 '+s.replied+' · 忽略 '+s.ignored+' · 错误 '+s.errors));
  if(d.error) rows.push(kvRow('错误', '<span style="color:var(--danger,#c62828)">'+esc(d.error)+'</span>'));
  $('#bot-status').innerHTML = rows.join('');

  const ev = $('#bot-events'); ev.innerHTML='';
  const list = (d.events||[]).slice(0,12);
  if(!list.length){ ev.innerHTML='<div class="log">（暂无运行事件）</div>'; }
  list.forEach(e=>{
    const div=document.createElement('div'); div.className='log';
    div.textContent = '['+e.time+'] '+e.kind+' · '+e.text;
    ev.appendChild(div);
  });

  $('#bot-start').disabled = (d.state==='running'||d.state==='starting');
  $('#bot-stop').disabled = (d.state==='stopped');
  if(d.state==='running' && !botPollTimer && currentView==='bot-runtime'){
    botPollTimer = setInterval(loadBotRuntime, 5000);
  } else if(d.state!=='running' && botPollTimer){
    clearInterval(botPollTimer); botPollTimer=null;
  }
}
async function startBot(){
  const name = $('#bot-robot').value;
  $('#bot-hint').textContent = '正在启动（适配器进程要等微信窗口就绪，约 3~10 秒）…';
  try {
    const r = await api('/api/bot/runtime',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'start', name})});
    if(r.error || r.ok === false) throw new Error(r.error || '启动失败');
    localStorage.setItem('bot:lastRobot', name);
    $('#bot-hint').textContent = '已启动：'+(r.status&&r.status.robot?r.status.robot.name:name);
  } catch(e){
    $('#bot-hint').textContent = '启动失败：'+e.message;
  }
  loadBotRuntime();
}
async function stopBot(){
  try {
    const r = await api('/api/bot/runtime',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'stop'})});
    if(r.error) throw new Error(r.error);
    $('#bot-hint').textContent = '已停止。';
  } catch(e){ $('#bot-hint').textContent = '停止失败：'+e.message; }
  loadBotRuntime();
}

/* ---------- 消息合并等待（settings.yaml › bot.batch，心跳热同步） ---------- */
function loadBotPage(){ loadBotRuntime(); loadBotBatch(); }

async function loadBotBatch(){
  try {
    const d = await api('/api/bot/batch');
    const b = d.batch || {};
    $('#batch-silence').value = b.silence;
    $('#batch-maxwait').value = b.max_wait;
    $('#batch-maxitems').value = b.max_items;
    $('#batch-hint').textContent = '当前生效：静默 ' + b.silence + 's · 封顶 ' + b.max_wait
      + 's · 每批 ' + b.max_items + ' 条';
  } catch(e){ $('#batch-hint').textContent = '读取失败：'+e; }
}
async function saveBotBatch(){
  const body = {
    silence: $('#batch-silence').value,
    max_wait: $('#batch-maxwait').value,
    max_items: $('#batch-maxitems').value,
  };
  $('#batch-hint').textContent = '保存中…';
  try {
    const d = await api('/api/bot/batch', {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const b = d.batch || {};
    $('#batch-silence').value = b.silence;
    $('#batch-maxwait').value = b.max_wait;
    $('#batch-maxitems').value = b.max_items;
    $('#batch-hint').textContent = '已保存：静默 ' + b.silence + 's · 封顶 ' + b.max_wait
      + 's · 每批 ' + b.max_items + ' 条 · 运行中的适配器 5 秒内自动同步';
  } catch(e){ $('#batch-hint').textContent = '保存失败：'+e; }
}

/* 机器人筛选下拉：候选来自 /api/memory/robots（机器人列表 ∪ 记忆目录 ∪ 文档 bots ∪ 预设） */
let botOptions = null;
async function ensureBotOptions(force){
  // 注意：空数组也会被缓存，所以只在「拿到非空结果」时才写缓存；
  // 否则一次网络抖动（例如服务刚重启）会让下拉在整个页面生命周期里一直是空的。
  if(!force && botOptions && botOptions.length) return botOptions;
  try {
    const d = await api('/api/memory/robots');
    if(d && Array.isArray(d.robots) && d.robots.length) botOptions = d.robots;
    else if(!botOptions) botOptions = [];
  } catch(e){ /* 失败不写缓存，下次进页面自动重试 */ }
  return botOptions || [];
}
function fillBotSelect(sel, current){
  const s = $(sel); if(!s) return;
  const cur = (current==null) ? s.value : current;
  s.innerHTML='';
  const mk=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; s.appendChild(o); };
  mk('', '（全部机器人 / legacy）');
  (botOptions||[]).forEach(r=>{
    const id=String(r.id||''), name=String(r.name||id);
    if(id) mk(id, name+' · '+id.slice(0,6));
  });
  if(!(botOptions||[]).length){
    const o=document.createElement('option'); o.value=''; o.disabled=true;
    o.textContent='（未取到机器人，点「刷新」重试）'; s.appendChild(o);
  }
  s.value = cur || '';
}
function botQuery(sel){ return 'bot='+encodeURIComponent(($(sel)&&$(sel).value)||''); }

async function loadMemory(){
  const sid = $('#mem-session').value.trim() || 'default';
  $('#mem-status').innerHTML = '<p class="note">加载中…</p>';
  try {
    await ensureBotOptions(); fillBotSelect('#mem-bot');
    const [d, st] = await Promise.all([
      api('/api/memory?session_id='+encodeURIComponent(sid)+'&'+botQuery('#mem-bot')),
      api('/api/memory/status?'+botQuery('#mem-bot'))]);
  // 核心记忆页状态（临时记忆相关行已拆到「临时记忆」页）
  const r = st.rules || {}, p = st.paths || {};
  $('#core-path').textContent = p.permanent || '3B-Memory/Permanent memory/';
  $('#mem-status').innerHTML =
    kvRow('长期真源', badge(st.source==='obsidian','Obsidian') + (st.core_reachable?'':' '+badge(false,'不可达')))
    + kvRow('当前范围', st.bot ? '机器人 <code>'+st.bot+'</code>' : '全部机器人（含 legacy）')
    + kvRow('存放目录', '<code class="path">'+(p.permanent||'-')+'</code>')
    + kvRow('核心记忆总量', st.core_count+' / '+st.core_max+' 条')
    + kvRow('淘汰评分', r.eviction)
    + kvRow('注入方式', r.injection)
    + kvRow('生成方式', r.temp_lines_trigger+' 行触发 / 每 '+r.poll_interval_sec+' 秒轮询 / 「/总结」命令');
  // 该会话的核心记忆
  $('#mem-count').textContent = (d.core||[]).length;
  const box = $('#mem-list'); box.innerHTML='';
  if(d.error){ box.innerHTML = '<p class="note">读取核心记忆失败：'+d.error+'</p>'; }
  (d.core||[]).forEach(m=>{
    const card=document.createElement('div'); card.className='mcard';
    const title=document.createElement('div'); title.className='mname';
    title.textContent = '重要度 '+m.importance+' · '+m.created;
    card.appendChild(title);
    const meta=document.createElement('div'); meta.className='mmeta'; meta.textContent=m.path;
    card.appendChild(meta);
    const body=document.createElement('div'); body.className='mem-row'; body.textContent=m.summary;
    card.appendChild(body);
    box.appendChild(card);
  });
  if(!(d.core||[]).length && !d.error){ box.textContent='（该会话暂无核心记忆。发几条消息后点「立即总结」即可生成）'; }
  } catch(e){
    $('#mem-status').innerHTML = '<p class="note" style="color:#b23b3b;">加载失败：'
      + esc(e && e.message || e) + '（点「刷新」重试）</p>';
  }
}

async function loadTemp(){
  const sid = $('#temp-session').value.trim() || 'default';
  $('#temp-status').innerHTML = '<p class="note">加载中…</p>';
  try {
  await ensureBotOptions(); fillBotSelect('#temp-bot');
  const [d, st] = await Promise.all([
    api('/api/memory/temp?session_id='+encodeURIComponent(sid)+'&'+botQuery('#temp-bot')),
    api('/api/memory/status?'+botQuery('#temp-bot'))]);
  const t = st.temp||{}, p = st.paths||{}, r = st.rules||{};
  $('#temp-path').textContent = p.temporary_vault_rel || p.temporary || '-';
  $('#temp-status').innerHTML =
    kvRow('存放目录', '<code class="path">'+(p.temporary_vault_rel || p.temporary || '-')+'</code>')
    + kvRow('物理路径', '<code class="path">'+(p.temporary||'-')+'</code>')
    + kvRow('写入方式', t.source==='vault' ? badge(true,'本地直写 vault 磁盘') : badge(false,'本地回退目录'))
    + kvRow('流水规模', t.total_lines+' 行 · '+t.files+' 个会话维度 · 触发阈值 '+(t.trigger||r.temp_lines_trigger)+' 行')
    + kvRow('总结触发', r.temp_lines_trigger+' 行 / 每 '+r.poll_interval_sec+' 秒轮询 / 「/总结」命令')
    + kvRow('压缩去向', '<code class="path">'+(p.permanent||'-')+'</code>');
  const box = $('#temp-list'); box.innerHTML='';
  const head=document.createElement('div'); head.className='kv';
  const b=document.createElement('b'); b.textContent='会话 '+sid; head.appendChild(b);
  head.appendChild(document.createTextNode('共 '+(d.total||0)+' 行流水 · '+(d.source||'-')));
  box.appendChild(head);
  (t.scopes||[]).forEach(s=>{
    const row=document.createElement('div'); row.className='mem-row';
    row.textContent = (s.bot ? '['+s.bot+'] ' : '[legacy] ') + s.user+' / '+s.persona+' · '+s.lines+' 行 · '+s.file;
    box.appendChild(row);
  });
  const sub=document.createElement('div'); sub.className='kv'; sub.style.marginTop='10px';
  sub.textContent='— 当前会话流水内容（最新在后）—'; box.appendChild(sub);
  (d.lines||[]).forEach(line=>{
    const row=document.createElement('div'); row.className='flow'; row.textContent=line;
    box.appendChild(row);
  });
  if(!(d.lines||[]).length){ const e=document.createElement('p'); e.className='note';
    e.textContent='（该会话暂无临时流水。去 Chat Bot 发几条消息，或切换上方会话ID）'; box.appendChild(e); }
  } catch(err){
    $('#temp-status').innerHTML = '<p class="note" style="color:#b23b3b;">加载失败：'
      + esc(err && err.message || err) + '（点「刷新」重试）</p>';
  }
}

/* ===== Chat Bot Rule › 机器人列表：机器人名字 -> 应用程序 / Soul ===== */
let crState = {robots:[], options:{soul:[],user:[]}, apps:[], app_labels:{}, roots:{}, tiers:[], loaded:false};
let crEditing = null;   // 条目 id；null = 新增

async function loadChatRobots(){
  let d = {robots:[], total:0, options:{soul:[],user:[]}, apps:[], app_labels:{}, defaults:{},
           roots:{}, path:'', error:'', probability_tiers:[]};
  let ok = true;
  try { d = await api('/api/chat/robots'); }
  catch(e){ d.error = '接口请求失败：'+e; ok = false; }
  crState = {robots:d.robots||[], options:d.options||{soul:[],user:[]}, apps:d.apps||[],
             app_labels:d.app_labels||{}, roots:d.roots||{},
             tiers:d.probability_tiers||[], loaded:ok};
  $('#cr-path').textContent = d.path || 'config/chat_robots.yaml';
  $('#cr-count').textContent = '共 '+(d.total||0)+' 个机器人';
  $('#cr-warning').innerHTML = d.error
    ? '<p class="note" style="color:#b23b3b;">'+esc(d.error)+'</p>' : '';
  const r = crState.roots, o = crState.options;
  $('#cr-roots').innerHTML =
      kvRow('Soul', '<code class="path">'+esc(r.soul||'-')+'/</code> · '+(o.soul||[]).length+' 个可选')
    + kvRow('Users（机器人习惯）', '<code class="path">'+esc(r.users||'-')+'/</code> · '+(o.user||[]).length+' 个可选')
    + kvRow('应用程序', crState.apps.map(a=>esc(a.name)).join('、') || '—');
  renderChatRobots();
}
function renderChatRobots(){
  const box=$('#cr-list'); box.innerHTML='';
  const rows=crState.robots;
  if(!rows.length){ box.innerHTML='<p class="note">（暂无机器人。点「+ 新增机器人」登记微信昵称并给它选 Soul）</p>'; return; }
  const t=document.createElement('table'); t.className='tbl';
  t.innerHTML='<thead><tr><th>机器人名字</th><th>应用程序</th><th>Soul</th><th>默认习惯 User</th><th>私聊回复概率</th><th>操作</th></tr></thead>';
  const tb=document.createElement('tbody');
  rows.forEach(x=>{
    const tr=document.createElement('tr');
    const tdName=document.createElement('td'); tdName.textContent=x.name;
    const idDiv=document.createElement('div'); idDiv.className='mmeta';
    idDiv.textContent='ID '+x.id+'（记忆目录名）'; tdName.appendChild(idDiv);
    tr.appendChild(tdName);
    [crState.app_labels[x.app]||x.app||'—', x.soul||'—', x.user||'—'].forEach(v=>{
      const td=document.createElement('td'); td.textContent=v||'—';
      if(!v || v==='—') td.className='empty';
      tr.appendChild(td);
    });
    const tdProb=document.createElement('td'); tdProb.className='num';
    const prob=x.dm_reply_probability==null?100:x.dm_reply_probability;
    tdProb.textContent=prob+'%';
    tdProb.title = prob>=100?'全应答：私聊收到就回'
                 : prob<=0?'只留档不回'
                 : '私聊按 '+prob+'% 掷点，其余只留档不回';
    tr.appendChild(tdProb);
    const act=document.createElement('td'); act.className='act';
    const ed=document.createElement('button'); ed.className='ghost'; ed.textContent='编辑';
    ed.onclick=()=>openRobotEdit(x.id);
    const dl=document.createElement('button'); dl.className='ghost'; dl.textContent='删除';
    dl.onclick=()=>deleteRobot(x.id,x.name);
    act.appendChild(ed); act.appendChild(dl); tr.appendChild(act);
    tb.appendChild(tr);
  });
  t.appendChild(tb); box.appendChild(t);
}
function fillAppSelect(current){
  const sel=$('#f-cr-app'); sel.innerHTML='';
  crState.apps.forEach(a=>{ const o=document.createElement('option'); o.value=a.id; o.textContent=a.name; sel.appendChild(o); });
  if(current && !crState.apps.some(a=>a.id===current)){
    const o=document.createElement('option'); o.value=current; o.textContent='（未知应用）'+current; sel.appendChild(o);
  }
  sel.value = current || (crState.apps[0] && crState.apps[0].id) || '';
}
async function openRobotAdd(){
  if(!crState.loaded) await loadChatRobots();   // 防止页面刚打开就点「新增」时候选还没加载
  crEditing=null;
  $('#robot-modal-title').textContent='新增机器人';
  $('#f-cr-name').value='';
  fillAppSelect('');
  fillRefSelect('f-cr-soul', crState.options.soul, '');
  fillRefSelect('f-cr-user', crState.options.user, '');
  fillProbSelect('f-cr-dm', crState.tiers, 100);
  $('#robot-modal-hint').textContent='机器人名字填它在应用程序里显示的昵称（如微信昵称）；Soul / 默认习惯候选来自 vault 的 3B-Memory/Soul/ 与 3B-Memory/Users/，先去对应页面新增文档才会出现选项。默认习惯是该机器人自己的行为约定，用户/群列表里的 User 可覆盖它。私聊回复概率 100% = 全应答，调低后私聊只按概率回，未回复的消息仍会写进临时记忆。';
  closeAllModals(); $('#robot-modal').hidden=false; $('#f-cr-name').focus();
}
async function openRobotEdit(id){
  if(!crState.loaded) await loadChatRobots();
  const row=crState.robots.find(x=>x.id===id); if(!row) return;
  crEditing=id;
  $('#robot-modal-title').textContent='编辑机器人 · '+row.name;
  $('#f-cr-name').value=row.name;
  fillAppSelect(row.app);
  fillRefSelect('f-cr-soul', crState.options.soul, row.soul||'');
  fillRefSelect('f-cr-user', crState.options.user, row.user||'');
  fillProbSelect('f-cr-dm', crState.tiers, row.dm_reply_probability);
  $('#robot-modal-hint').textContent='改名按内部 ID 定位，不会丢失登记，也不会改变记忆目录名；改 Soul / 默认习惯只更新引用，不修改 vault 里的 MD 文档。私聊回复概率改完立即生效（下一次判定就用新挡位）。';
  closeAllModals(); $('#robot-modal').hidden=false;
}
function closeRobotModal(){ $('#robot-modal').hidden=true; }
async function saveRobot(){
  const payload={ name:$('#f-cr-name').value.trim(), app:$('#f-cr-app').value,
                  soul:$('#f-cr-soul').value, user:$('#f-cr-user').value,
                  dm_reply_probability:Number($('#f-cr-dm').value) };
  if(!payload.name){ alert('机器人名字不能为空'); return; }
  if(crEditing) payload.id=crEditing;
  const res=await api('/api/chat/robots',{method:crEditing?'PUT':'POST',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if(res.error){ alert(res.error); return; }
  closeRobotModal(); loadChatRobots();
}
async function deleteRobot(id,name){
  if(!confirm('确认删除机器人「'+name+'」？只删除这条登记，vault 里的 Soul 文档不受影响。')) return;
  const res=await api('/api/chat/robots?id='+encodeURIComponent(id),{method:'DELETE'});
  if(res.error){ alert(res.error); return; }
  loadChatRobots();
}

/* ===== Chat Bot Rule › 用户列表：昵称 -> Soul / User / Rule / 备注 ===== */
let cuState = {users:[], options:{soul:[],user:[],rule:[]}, robots:[], roots:{}, loaded:false};
let cuEditing = null;   // 条目 id；null = 新增

async function loadChatUsers(){
  let d = {users:[], total:0, options:{soul:[],user:[],rule:[]}, roots:{}, path:'', error:''};
  let ok = true;
  try { d = await api('/api/chat/users'); }
  catch(e){ d.error = '接口请求失败：'+e; ok = false; }
  cuState = {users:d.users||[], options:d.options||{soul:[],user:[],rule:[]},
             robots:d.robots||[], roots:d.roots||{}, loaded:ok};
  $('#cu-path').textContent = d.path || 'config/chat_users.yaml';
  $('#cu-count').textContent = '共 '+(d.total||0)+' 条';
  $('#cu-warning').innerHTML = d.error
    ? '<p class="note" style="color:#b23b3b;">'+d.error+'</p>' : '';
  const r = cuState.roots, o = cuState.options;
  $('#cu-roots').innerHTML =
      kvRow('Soul', '<code class="path">'+(r.soul||'-')+'/</code> · '+(o.soul||[]).length+' 个可选')
    + kvRow('User', '<code class="path">'+(r.users||'-')+'/</code> · '+(o.user||[]).length+' 个可选')
    + kvRow('Rule', '<code class="path">'+(r.rule||'-')+'/</code> · '+(o.rule||[]).length+' 个可选');
  renderChatUsers();
}
function renderChatUsers(){
  const box=$('#cu-list'); box.innerHTML='';
  const rows=cuState.users;
  if(!rows.length){ box.innerHTML='<p class="note">（暂无条目。点「+ 新增条目」把昵称绑定到 Soul / User / Rule）</p>'; return; }
  const t=document.createElement('table'); t.className='tbl';
  t.innerHTML='<thead><tr><th>昵称</th><th>所属机器人</th><th>Soul</th><th>User</th><th>Rule（可多选）</th><th>备注</th><th>操作</th></tr></thead>';
  const tb=document.createElement('tbody');
  rows.forEach(x=>{
    const tr=document.createElement('tr');
    const tdNick=document.createElement('td'); tdNick.textContent=x.nickname||'—'; tr.appendChild(tdNick);
    const tdBot=document.createElement('td');
    tdBot.textContent=robotLabel(cuState.robots, x.robot||'');
    if(!x.robot) tdBot.className='empty';
    tr.appendChild(tdBot);
    ['soul','user','rule','note'].forEach(k=>{
      const td=document.createElement('td');
      const v=(k==='rule' && Array.isArray(x.rules) && x.rules.length)
              ? x.rules.join('、') : (x[k]||'');
      td.textContent = v || '—'; if(!v) td.className='empty';
      tr.appendChild(td);
    });
    const act=document.createElement('td'); act.className='act';
    const ed=document.createElement('button'); ed.className='ghost'; ed.textContent='编辑';
    ed.onclick=()=>openUserEdit(x.id);
    const dl=document.createElement('button'); dl.className='ghost'; dl.textContent='删除';
    dl.onclick=()=>deleteUser(x.id,x.nickname);
    act.appendChild(ed); act.appendChild(dl); tr.appendChild(act);
    tb.appendChild(tr);
  });
  t.appendChild(tb); box.appendChild(t);
}
function fillRefSelect(id, values, current){
  const sel=$('#'+id); sel.innerHTML='';
  const mk=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; sel.appendChild(o); };
  mk('', '（未指定）');
  (values||[]).forEach(v=>mk(v,v));
  if(current && !(values||[]).includes(current)) mk(current, '（失效引用）'+current);
  sel.value = current || '';
}
/* 多选 Rule：勾选卡片；current 可为数组（新）或单个字符串（旧） */
function fillRefMulti(id, values, current){
  const box=$('#'+id); if(!box) return;
  box.innerHTML='';
  const list=(values||[]).map(String);
  const cur=(Array.isArray(current)?current:(current?[current]:[])).map(String).filter(Boolean);
  const tools=document.createElement('div'); tools.className='mr-tools';
  const pickAll=document.createElement('a'); pickAll.textContent='全选';
  pickAll.onclick=()=>{ $$('input[type=checkbox]',box).forEach(i=>{ i.checked=true; }); };
  const pickNone=document.createElement('a'); pickNone.textContent='清空选择';
  pickNone.onclick=()=>{ $$('input[type=checkbox]',box).forEach(i=>{ i.checked=false; }); };
  tools.appendChild(pickAll); tools.appendChild(pickNone); box.appendChild(tools);
  const mk=(v,label,stale)=>{
    const lab=document.createElement('label'); lab.className='mr-item';
    const inp=document.createElement('input'); inp.type='checkbox'; inp.value=v;
    inp.checked=cur.includes(v);
    const sp=document.createElement('span'); sp.textContent=label;
    if(stale) sp.className='mr-stale';
    lab.appendChild(inp); lab.appendChild(sp); box.appendChild(lab);
  };
  if(!list.length && !cur.length){
    const e=document.createElement('div'); e.className='mr-empty';
    e.textContent='（vault 的 Rule/ 目录里暂无文档）'; box.appendChild(e);
  }
  list.forEach(v=>mk(v,v,false));
  cur.filter(v=>!list.includes(v)).forEach(v=>mk(v,'（失效引用）'+v,true));
}
function readRefMulti(id){
  const box=$('#'+id); if(!box) return [];
  return $$('input[type=checkbox]:checked',box).map(i=>i.value);
}
/* 「所属机器人」下拉：值是稳定 bot_id，留空 = 全局通用 */
function fillRobotSelect(id, robots, current){
  const sel=$('#'+id); if(!sel) return;
  sel.innerHTML='';
  const mk=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; sel.appendChild(o); };
  mk('', '（全局通用）');
  (robots||[]).forEach(r=>mk(r.id, r.name));
  if(current && !(robots||[]).some(r=>r.id===current)) mk(current, '（失效机器人）'+current);
  sel.value = current || '';
}
function robotLabel(robots, id){
  if(!id) return '全局通用';
  const r=(robots||[]).find(x=>x.id===id);
  return r ? r.name : id;
}
/* 回复概率下拉：挡位由后端下发（0/10/30/50/70/100），不在这里写死数字。
   旧配置里的 45 / 80 这类非挡位值会额外补一项，避免保存时被悄悄改掉。 */
function fillProbSelect(id, tiers, current){
  const sel=$('#'+id); if(!sel) return;
  sel.innerHTML='';
  const list=tiers||[];
  const mk=(v,t,hint)=>{ const o=document.createElement('option'); o.value=String(v);
    o.textContent=t; if(hint) o.title=hint; sel.appendChild(o); };
  list.forEach(t=>mk(t.value, t.label+(t.hint?' · '+t.hint:''), t.hint));
  const cur=(current==null||current==='')?null:Number(current);
  if(cur!=null && !list.some(t=>Number(t.value)===cur)) mk(cur, cur+'%（自定义）', '旧配置里的非挡位值');
  sel.value = String(cur!=null?cur:(list.length?list[list.length-1].value:100));
}
async function openUserAdd(){
  if(!cuState.loaded) await loadChatUsers();   // 防止页面刚打开就点「新增」时候选还没加载
  cuEditing=null;
  $('#user-modal-title').textContent='新增用户条目';
  $('#f-cu-nickname').value=''; $('#f-cu-note').value='';
  fillRobotSelect('f-cu-robot', cuState.robots, '');
  fillRefSelect('f-cu-soul', cuState.options.soul, '');
  fillRefSelect('f-cu-user', cuState.options.user, '');
  fillRefMulti('f-cu-rules', cuState.options.rule, []);
  $('#user-modal-hint').textContent='所属机器人留空 = 全局通用；同一昵称可以给不同机器人各配一行。Soul / User 单选，Rule 可勾选多篇（按顺序同时生效、冲突时以后选的为准）；候选来自 vault 里的 Soul / Users / Rule 文档。';
  closeAllModals(); $('#user-modal').hidden=false; $('#f-cu-nickname').focus();
}
async function openUserEdit(id){
  if(!cuState.loaded) await loadChatUsers();
  const row=cuState.users.find(x=>x.id===id); if(!row) return;
  cuEditing=id;
  $('#user-modal-title').textContent='编辑用户 · '+row.nickname;
  $('#f-cu-nickname').value=row.nickname; $('#f-cu-note').value=row.note||'';
  fillRobotSelect('f-cu-robot', cuState.robots, row.robot||'');
  fillRefSelect('f-cu-soul', cuState.options.soul, row.soul||'');
  fillRefSelect('f-cu-user', cuState.options.user, row.user||'');
  fillRefMulti('f-cu-rules', cuState.options.rule, row.rules||row.rule||[]);
  $('#user-modal-hint').textContent='昵称可改；Soul / User 单选，Rule 可勾选多篇；改动只更新绑定，不会修改 vault 里的 MD 文档。';
  closeAllModals(); $('#user-modal').hidden=false;
}
function closeUserModal(){ $('#user-modal').hidden=true; }
async function saveUser(){
  const payload={ nickname:$('#f-cu-nickname').value.trim(), robot:$('#f-cu-robot').value,
                  soul:$('#f-cu-soul').value, user:$('#f-cu-user').value,
                  rules:readRefMulti('f-cu-rules'), note:$('#f-cu-note').value.trim() };
  if(!payload.nickname){ alert('昵称不能为空'); return; }
  if(cuEditing) payload.id=cuEditing;
  const res=await api('/api/chat/users',{method:cuEditing?'PUT':'POST',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if(res.error){ alert(res.error); return; }
  closeUserModal(); loadChatUsers();
}
async function deleteUser(id,nickname){
  if(!confirm('确认删除用户条目「'+nickname+'」？只删除绑定关系，vault 里的 Soul / User / Rule 文档不受影响。')) return;
  const res=await api('/api/chat/users?id='+encodeURIComponent(id),{method:'DELETE'});
  if(res.error){ alert(res.error); return; }
  loadChatUsers();
}

/* ===== Chat Bot Rule › 群消息列表：群名称 -> Soul / User / Rule / 备注 + 回复策略 ===== */
let cgState = {groups:[], options:{soul:[],user:[],rule:[]}, robots:[], roots:{}, defaults:{}, tiers:[], loaded:false};
let cgEditing = null;   // 条目 id；null = 新增

async function loadChatGroups(){
  let d = {groups:[], total:0, options:{soul:[],user:[],rule:[]}, roots:{}, defaults:{}, path:'', error:''};
  let ok = true;
  try { d = await api('/api/chat/groups'); }
  catch(e){ d.error = '接口请求失败：'+e; ok = false; }
  cgState = {groups:d.groups||[], options:d.options||{soul:[],user:[],rule:[]},
             robots:d.robots||[], roots:d.roots||{}, defaults:d.defaults||{},
             tiers:d.probability_tiers||[], loaded:ok};
  $('#cg-path').textContent = d.path || 'config/chat_groups.yaml';
  $('#cg-count').textContent = '共 '+(d.total||0)+' 条';
  $('#cg-warning').innerHTML = d.error
    ? '<p class="note" style="color:#b23b3b;">'+esc(d.error)+'</p>' : '';
  const r = cgState.roots, o = cgState.options;
  $('#cg-roots').innerHTML =
      kvRow('Soul', '<code class="path">'+esc(r.soul||'-')+'/</code> · '+(o.soul||[]).length+' 个可选')
    + kvRow('User', '<code class="path">'+esc(r.users||'-')+'/</code> · '+(o.user||[]).length+' 个可选')
    + kvRow('Rule', '<code class="path">'+esc(r.rule||'-')+'/</code> · '+(o.rule||[]).length+' 个可选');
  renderChatGroups();
  fillTryGroupSelect();
  fillRobotSelect('cg-try-bot', cgState.robots, $('#cg-try-bot') ? $('#cg-try-bot').value : '');
}
function cgCell(v, num){
  const td=document.createElement('td');
  const s=(v==null||v==='')?'—':String(v);
  td.textContent=s;
  if(s==='—') td.className='empty'; else if(num) td.className='num';
  return td;
}
function renderChatGroups(){
  const box=$('#cg-list'); box.innerHTML='';
  const rows=cgState.groups;
  if(!rows.length){ box.innerHTML='<p class="note">（暂无群条目。点「+ 新增群条目」把群名称绑定到 Soul / User / Rule，并设置该群的回复概率与触发 Rule 规则）</p>'; return; }
  const t=document.createElement('table'); t.className='tbl';
  t.innerHTML='<thead><tr><th>群名称</th><th>所属机器人</th><th>Soul</th><th>User</th><th>Rule（可多选）</th><th>触发规则（可多选）</th><th>回复概率</th><th>触发策略</th><th>备注</th><th>操作</th></tr></thead>';
  const tb=document.createElement('tbody');
  rows.forEach(x=>{
    const tr=document.createElement('tr');
    tr.appendChild(cgCell(x.group_name));
    const tdBot=document.createElement('td');
    tdBot.textContent=robotLabel(cgState.robots, x.robot||'');
    if(!x.robot) tdBot.className='empty';
    tr.appendChild(tdBot);
    tr.appendChild(cgCell(x.soul)); tr.appendChild(cgCell(x.user));
    tr.appendChild(cgCell(Array.isArray(x.rules) && x.rules.length
                          ? x.rules.join('、') : x.rule));
    tr.appendChild(cgCell(Array.isArray(x.rule_triggers) && x.rule_triggers.length
                          ? x.rule_triggers.join('、') : x.rule_trigger));
    tr.appendChild(cgCell(x.reply_probability+'%', true));
    const flags=[];
    if(x.accept_all) flags.push('接收全部');
    if(x.at_reply) flags.push('被@');
    if(x.rule_reply) flags.push('规则触发'+(x.rule_ignore_probability?'(忽略概率)':''));
    tr.appendChild(cgCell(flags.length?flags.join(' · '):''));
    tr.appendChild(cgCell(x.note));
    const act=document.createElement('td'); act.className='act';
    const ed=document.createElement('button'); ed.className='ghost'; ed.textContent='编辑';
    ed.onclick=()=>openGroupEdit(x.id);
    const dl=document.createElement('button'); dl.className='ghost'; dl.textContent='删除';
    dl.onclick=()=>deleteGroup(x.id,x.group_name);
    act.appendChild(ed); act.appendChild(dl); tr.appendChild(act);
    tb.appendChild(tr);
  });
  t.appendChild(tb); box.appendChild(t);
}
function fillGroupForm(x){
  const d = Object.assign({}, cgState.defaults||{}, x||{});
  $('#f-cg-name').value=x?(x.group_name||''):'';
  $('#f-cg-note').value=x?(x.note||''):'';
  fillRobotSelect('f-cg-robot', cgState.robots, x?(x.robot||''):'');
  fillRefSelect('f-cg-soul', cgState.options.soul, x?(x.soul||''):'');
  fillRefSelect('f-cg-user', cgState.options.user, x?(x.user||''):'');
  fillRefMulti('f-cg-rules', cgState.options.rule, x?(x.rules||x.rule||[]):[]);
  fillRefMulti('f-cg-rule-triggers', cgState.options.rule,
               x?(x.rule_triggers||x.rule_trigger||[]):[]);
  fillProbSelect('f-cg-prob', cgState.tiers,
                 d.reply_probability!=null?d.reply_probability:100);
  $('#f-cg-ignore').checked=!!d.rule_ignore_probability;
  $('#f-cg-all').checked=!!d.accept_all;
  $('#f-cg-at').checked=!!d.at_reply;
  $('#f-cg-rulereply').checked=!!d.rule_reply;
}
async function openGroupAdd(){
  if(!cgState.loaded) await loadChatGroups();   // 防止页面刚打开就点「新增」时候选还没加载
  cgEditing=null;
  $('#group-modal-title').textContent='新增群条目';
  fillGroupForm(null);
  $('#group-modal-hint').textContent='Soul / User 单选，回复规则与触发规则均可勾选多篇；候选来自 vault 的 Rule/ 真源目录，触发词在所选文档里维护（多篇会合并）。回复策略照搬旧平台，按群独立生效。';
  closeAllModals(); $('#group-modal').hidden=false; $('#f-cg-name').focus();
}
async function openGroupEdit(id){
  if(!cgState.loaded) await loadChatGroups();
  const row=cgState.groups.find(x=>x.id===id); if(!row) return;
  cgEditing=id;
  $('#group-modal-title').textContent='编辑群条目 · '+row.group_name;
  fillGroupForm(row);
  $('#group-modal-hint').textContent='群名称可改；回复规则与触发规则都可勾选多篇，按顺序注入 / 合并触发词；改动只更新绑定与回复策略，不会修改 vault 里的 MD 文档。';
  closeAllModals(); $('#group-modal').hidden=false;
}
function closeGroupModal(){ $('#group-modal').hidden=true; }
async function saveGroup(){
  const rawProb=$('#f-cg-prob').value.trim();
  const prob=rawProb===''?null:Number(rawProb);
  if(prob!==null && (!Number.isInteger(prob)||prob<0||prob>100)){ alert('回复概率必须是 0-100 的整数'); return; }
  const payload={ group_name:$('#f-cg-name').value.trim(), robot:$('#f-cg-robot').value,
                  soul:$('#f-cg-soul').value,
                  user:$('#f-cg-user').value, rules:readRefMulti('f-cg-rules'),
                  note:$('#f-cg-note').value.trim(), reply_probability:prob,
                  rule_ignore_probability:$('#f-cg-ignore').checked,
                  accept_all:$('#f-cg-all').checked, at_reply:$('#f-cg-at').checked,
                  rule_reply:$('#f-cg-rulereply').checked,
                  rule_triggers:readRefMulti('f-cg-rule-triggers') };
  if(!payload.group_name){ alert('群名称不能为空'); return; }
  if(cgEditing) payload.id=cgEditing;
  const res=await api('/api/chat/groups',{method:cgEditing?'PUT':'POST',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if(res.error){ alert(res.error); return; }
  closeGroupModal(); loadChatGroups();
}
async function deleteGroup(id,name){
  if(!confirm('确认删除群条目「'+name+'」？只删除绑定与回复策略，vault 里的 Soul / User / Rule 文档不受影响。')) return;
  const res=await api('/api/chat/groups?id='+encodeURIComponent(id),{method:'DELETE'});
  if(res.error){ alert(res.error); return; }
  loadChatGroups();
}
function fillTryGroupSelect(){
  const sel=$('#cg-try-group'); if(!sel) return;
  const cur=sel.value; sel.innerHTML='';
  const mk=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; sel.appendChild(o); };
  mk('', '（默认策略 · 未登记群）');
  // 同一群可给不同机器人各配一行，按下拉只列去重后的群名称，机器人另选
  [...new Set(cgState.groups.map(g=>g.group_name))].forEach(n=>mk(n,n));
  if(cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
}
/* 回复结果卡片：把「最终会不会回 / 回什么」放在判定链明细之前 */
function replyResultCard(rp, res){
  const will = !!rp.will_reply;
  const rules = (rp.rules||[]).length ? esc(rp.rules.join('、')) : '（未选回复规则）';
  let body = '';
  if(rp.source==='fixed'){
    body = '<div class="rr-text">'+esc(rp.text)+'</div>'
         + '<div class="rr-note">来源：Rule「'+esc(rp.rule||'-')+'」的 <code>## 固定回复</code>'
         + ' · 命中原文「'+esc(rp.trigger||'')+'」 · '+esc(rp.note||'')+'</div>';
  }else if(rp.source==='model'){
    body = '<div class="rr-note" style="margin-top:0;">'+esc(rp.note||'')
         + '<br>回复规则：'+rules+' · 共读到 '+(rp.fixed_rule_count||0)+' 条固定回复规则。'
         + '<br>需要看实际话术，点下面按钮用模型跑一次完整链路（不发送到微信、不触发能力包；会写入临时/短期记忆）。</div>'
         + '<button class="ghost" id="cg-reply-gen">生成回复预览</button>'
         + ' <span id="cg-reply-state" class="mmeta"></span>'
         + '<div id="cg-reply-body"></div>';
  }else{
    body = '<div class="rr-note" style="margin-top:0;">'+esc(rp.note||'本条不会回复')+'</div>';
  }
  if(rp.overridden){
    body += '<div class="rr-note rr-warn">⚠ 判定链结论是「将忽略」，但真实链路命中「## 固定回复」会绕过门禁与概率直接回复，所以最终<b>会回复</b>。</div>';
  }
  return '<div class="reply-card'+(will?'':' no')+'">'
       + '<div class="rr-head">回复结果 '+badge(will, will?'将回复':'将忽略')
       + '<span class="mmeta" style="font-weight:400;">'+esc(res.group_name||'')+'</span></div>'
       + body + '</div>';
}
/* 按需调模型生成真实话术：复用 /api/bot/simulate（send=False，不发微信、不触发能力包） */
async function generateGroupReply(){
  const state=$('#cg-reply-state'), out=$('#cg-reply-body');
  if(!state || !out) return;
  const botId=$('#cg-try-bot').value;
  const rb=(cgState.robots||[]).find(x=>x.id===botId);
  const robotName=(rb && rb.name) || $('#cg-try-robot').value.trim();
  const payload={ robot_name:robotName, chat_name:$('#cg-try-group').value||'（试算群）',
                  chat_type:'group', sender:'试算', attr:'friend',
                  content:$('#cg-try-content').value };
  state.textContent='生成中…（调用模型，可能需要几秒）'; out.innerHTML='';
  try{
    const res=await api('/api/bot/simulate',{method:'POST', timeout:120000,
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
    state.textContent='';
    if(res.error || res.ok===false){
      out.innerHTML='<div class="rr-note rr-warn">预览失败：'+esc(res.error||'未知错误')+'</div>';
      return;
    }
    out.innerHTML = res.reply
      ? '<div class="rr-text" style="margin-top:8px;">'+esc(res.reply)+'</div>'
        + '<div class="rr-note">模型生成结果（仅预览，未发送、未触发能力包）。</div>'
      : '<div class="rr-note">'+esc((res.decision&&res.decision.reason)||'')
        + ' → 这条在完整链路里没有产生回复。</div>';
  }catch(e){
    state.textContent='';
    out.innerHTML='<div class="rr-note rr-warn">预览失败：'+esc(e&&e.message||e)+'</div>';
  }
}
async function tryGroupDecide(){
  const payload={ group_name:$('#cg-try-group').value, robot:$('#cg-try-bot').value,
                  content:$('#cg-try-content').value,
                  robot_name:$('#cg-try-robot').value.trim() };
  const res=await api('/api/chat/groups/decide',{method:'POST',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  const box=$('#cg-decide');
  if(res.error){ box.innerHTML='<span class="tag bad">失败</span>'+esc(res.error); return; }
  const d=res.decision, rp=res.reply_preview||{};
  box.innerHTML = replyResultCard(rp, res)
    + '<div class="row" style="margin-bottom:6px;"><b>判定链明细</b></div>'
    + kvRow('所属机器人', res.robot ? esc(res.robot) : '全局通用')
    + kvRow('判定结果', esc(d.reason))
    + kvRow('① 基本触发', (d.basic_trigger_met?badge(true,'满足'):badge(false,'不满足'))+' · 触发来源：'+esc(d.trigger))
    + kvRow('触发明细', '接收所有='+d.accept_all+' · 被@='+d.at_triggered+' · 规则触发='+d.rule_triggered
            + (d.rule_keywords_hit.length?(' · 命中「'+esc(d.rule_keywords_hit.join('、'))+'」'):''))
    + kvRow('触发 Rule', (d.rule_trigger?esc(d.rule_trigger):'（未指定）')
            + ' · 触发词：'+(d.rule_keywords.length?esc(d.rule_keywords.join('、')):'（无）')
            + (d.rule_trigger&&d.rule_doc_found===false?badge(false,'文档未读到'):''))
    + (((res.rule_docs||[]).length>1)
        ? kvRow('逐篇明细', (res.rule_docs||[]).map(x=>
            esc(x.name)+'：'+(x.found
              ? (x.keywords.length?esc(x.keywords.join('、')):'无触发词')
              : '未读到')).join('<br>'))
        : '')
    + kvRow('② 规则绕过', (d.rule_ignore_probability?'开启':'关闭')
            + (d.bypass_probability?badge(true,'已绕过概率'):''))
    + kvRow('③ 概率判定', d.reply_probability+'%'
            + (d.roll!=null?(' · 掷出 '+d.roll):' · 未掷骰（未进入概率判定）'))
    + kvRow('处理后正文', '<code class="path">'+esc(d.content||'（空）')+'</code>');
}

/* ===== Soul / Users / Rule 文档库：真源 = vault 里的 MD 文件 ===== */
const DOC_LABEL = {soul:'Soul', users:'User', rule:'Rule'};
const docState = {soul:{docs:[], robots:[], root:''}, users:{docs:[], robots:[], root:''},
                  rule:{docs:[], robots:[], root:''}};
let docEditing = null;   // {kind, name}；name=null 表示新增

const DOC_ROOT_FALLBACK = {soul:'3B-Memory/Soul', users:'3B-Memory/Users', rule:'Rule'};
async function loadDocs(kind){
  const bot = $('#'+kind+'-bot').value || '';
  const isRule = (kind==='rule');
  let d = {docs:[], robots:[], total:0, root:DOC_ROOT_FALLBACK[kind], warning:''};
  let ent = {souls:[], users:[]};
  try {
    if(isRule){
      d = await api('/api/memory/docs?kind='+kind+'&bot='+encodeURIComponent(bot));
    } else {
      [d, ent] = await Promise.all([
        api('/api/memory/docs?kind='+kind+'&bot='+encodeURIComponent(bot)),
        api('/api/memory/entities')
      ]);
    }
  } catch(e) {
    d.warning = '接口请求失败：'+e;
  }
  if(d.error){ $('#'+kind+'-list').innerHTML='<p class="note" style="color:#b23b3b;">'+d.error+'</p>'; return; }
  docState[kind] = {docs:d.docs||[], robots:d.robots||[], root:d.root||DOC_ROOT_FALLBACK[kind]};
  $('#'+kind+'-path').textContent = d.root ? d.root+'/' : '-';
  fillDocBotSelect(kind, d.robots||[], bot);
  $('#'+kind+'-warning').innerHTML = d.warning
    ? '<p class="note" style="color:#b23b3b;">读取 Obsidian 失败：'+d.warning+'</p>' : '';
  $('#'+kind+'-count').textContent = '共 '+(d.total||0)+' 篇文档';
  renderDocList(kind, d.docs||[]);
  if(!isRule) renderEntityTable('#'+kind+'-entities',
    kind==='soul' ? (ent.souls||[]) : (ent.users||[]),
    kind==='soul' ? '人格 Soul' : '用户 User',
    kind==='soul' ? '关联用户' : '关联人格');
}
function fillDocBotSelect(kind, robots, current){
  // 注意：不要跟「核心记忆 / 临时记忆」页面的 fillBotSelect(sel, current) 同名。
  // 同一个 <script> 里重名函数声明会互相覆盖，后定义的赢，前面那页会直接报
  // "##xxx-bot is not a valid selector" 并静默变空。
  const sel = $('#'+kind+'-bot'); if(!sel) return;
  sel.innerHTML='';
  const mk=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; sel.appendChild(o); };
  mk('', '全部机器人'); mk('global', '全局通用');
  robots.forEach(r=>mk(r.id, r.name+' ('+r.id+')'));
  sel.value = current || '';
}
function renderDocList(kind, docs){
  const box=$('#'+kind+'-list'); box.innerHTML='';
  if(!docs.length){ box.innerHTML='<p class="note">（暂无文档。点上方「+ 新增」创建，或切换机器人筛选条件）</p>'; return; }
  docs.forEach(x=>{
    const card=document.createElement('div'); card.className='mcard';
    const title=document.createElement('div'); title.className='mname'; title.textContent=x.name+'.md';
    card.appendChild(title);
    const desc=document.createElement('div'); desc.className='mmeta'; desc.textContent=x.description||'（无描述）';
    card.appendChild(desc);
    const tags=document.createElement('div'); tags.className='doc-bots';
    if(!(x.bots||[]).length){
      const s=document.createElement('span'); s.className='tag global'; s.textContent='全局通用'; tags.appendChild(s);
    } else (x.bots||[]).forEach(b=>{
      const s=document.createElement('span'); s.className='tag bot'; s.textContent=b; tags.appendChild(s);
    });
    card.appendChild(tags);
    if(kind==='rule'){
      const kw=document.createElement('div'); kw.className='mmeta';
      const words=x.keywords||[];
      kw.textContent='触发词：'+(words.length?words.join('、'):'（未配置，不参与群消息触发）');
      card.appendChild(kw);
    }
    const path=document.createElement('div'); path.className='mmeta';
    path.textContent=x.path+' · 更新 '+(x.updated||'-');
    card.appendChild(path);
    const body=document.createElement('div'); body.className='doc-body';
    body.textContent=x.preview||'（正文为空）'; card.appendChild(body);
    const row=document.createElement('div'); row.className='row'; row.style.marginTop='10px';
    const ed=document.createElement('button'); ed.className='ghost'; ed.textContent='编辑';
    ed.onclick=()=>openDocEdit(kind,x.name);
    const dl=document.createElement('button'); dl.className='ghost'; dl.textContent='删除';
    dl.onclick=()=>deleteDoc(kind,x.name);
    row.appendChild(ed); row.appendChild(dl); card.appendChild(row);
    box.appendChild(card);
  });
}
function renderRobotChips(kind){
  const box=$('#doc-robot-chips'); box.innerHTML='';
  const lead=document.createElement('span'); lead.className='mmeta'; lead.textContent='已有机器人：'; box.appendChild(lead);
  const robots=docState[kind].robots||[];
  if(!robots.length){
    const s=document.createElement('span'); s.className='mmeta'; s.textContent='（暂无，可直接输入新 ID）'; box.appendChild(s); return;
  }
  robots.forEach(r=>{
    const c=document.createElement('span'); c.className='chip'; c.textContent=r.id;
    c.title=r.name+' · 来源 '+r.source;
    c.onclick=()=>{
      const inp=$('#f-doc-bots');
      const cur=inp.value.split(',').map(s=>s.trim()).filter(Boolean);
      if(!cur.includes(r.id)) cur.push(r.id);
      inp.value=cur.join(', ');
    };
    box.appendChild(c);
  });
}
function openDocAdd(kind){
  docEditing={kind, name:null};
  $('#doc-modal-title').textContent='新增 '+DOC_LABEL[kind]+' 文档';
  $('#f-doc-name').value=''; $('#f-doc-name').readOnly=false;
  $('#f-doc-desc').value=''; $('#f-doc-bots').value=''; $('#f-doc-body').value='';
  $('#f-doc-keywords').value='';
  $('#f-doc-keywords-wrap').hidden = kind!=='rule';
  $('#f-doc-keywords-hint').hidden = kind!=='rule';
  $('#doc-modal-hint').textContent='文件名即名称（允许中文）；保存后写入 '
    +(docState[kind].root||DOC_ROOT_FALLBACK[kind])+'/。';
  renderRobotChips(kind);
  closeAllModals(); $('#doc-modal').hidden=false; $('#f-doc-name').focus();
}
async function openDocEdit(kind, name){
  const d=await api('/api/memory/doc?kind='+kind+'&name='+encodeURIComponent(name));
  if(d.error){ alert(d.error); return; }
  const x=d.doc;
  docEditing={kind, name};
  $('#doc-modal-title').textContent='编辑 '+DOC_LABEL[kind]+' · '+name;
  $('#f-doc-name').value=x.name; $('#f-doc-name').readOnly=false;
  $('#f-doc-desc').value=x.description||'';
  $('#f-doc-bots').value=(x.bots||[]).join(', ');
  $('#f-doc-body').value=x.body||'';
  $('#f-doc-keywords').value=(x.keywords||[]).join(', ');
  $('#f-doc-keywords-wrap').hidden = kind!=='rule';
  $('#f-doc-keywords-hint').hidden = kind!=='rule';
  $('#doc-modal-hint').textContent='修改名称即重命名 vault 里的 MD 文件；真源路径 '+x.path+'。';
  renderRobotChips(kind);
  closeAllModals(); $('#doc-modal').hidden=false;
}
function closeDocModal(){ $('#doc-modal').hidden=true; }
async function saveDoc(){
  if(!docEditing) return;
  const payload={
    kind:docEditing.kind,
    name:docEditing.name||$('#f-doc-name').value.trim(),
    new_name:$('#f-doc-name').value.trim(),
    description:$('#f-doc-desc').value.trim(),
    bots:$('#f-doc-bots').value.split(',').map(s=>s.trim()).filter(Boolean),
    body:$('#f-doc-body').value,
    keywords: docEditing.kind==='rule' ? $('#f-doc-keywords').value.trim() : null,
  };
  if(!payload.new_name){ alert('名称不能为空'); return; }
  const opts={headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)};
  const res = docEditing.name
    ? await api('/api/memory/doc',{...opts, method:'PUT'})
    : await api('/api/memory/doc',{...opts, method:'POST'});
  if(res.error){ alert(res.error); return; }
  const kind=docEditing.kind;
  closeDocModal(); loadDocs(kind);
}
async function deleteDoc(kind, name){
  if(!confirm('确认删除「'+name+'.md」？该 MD 文件会从 Obsidian vault 中移除（无本地副本）。')) return;
  const res=await api('/api/memory/doc?kind='+kind+'&name='+encodeURIComponent(name),{method:'DELETE'});
  if(res.error){ alert(res.error); return; }
  loadDocs(kind);
}

function renderEntityTable(sel, rows, col1, col2){
  const box=$(sel); box.innerHTML='';
  if(!rows.length){ box.textContent='（暂无维度。发几条消息或点「立即总结」后即可出现）'; return; }
  const t=document.createElement('table'); t.className='tbl';
  const th=document.createElement('thead');
  th.innerHTML='<tr><th>'+col1+'</th><th>核心记忆</th><th>临时流水</th><th>'+col2+'</th><th>最近记忆</th></tr>';
  t.appendChild(th);
  const tb=document.createElement('tbody');
  rows.forEach(x=>{
    const tr=document.createElement('tr');
    [x.name, x.core+' 条', x.temp_lines+' 行', (x.peers||[]).join(', ')||'—', x.last||'—'].forEach((v,i)=>{
      const td=document.createElement('td'); if(i===1||i===2) td.className='num';
      td.textContent=v; tr.appendChild(td);
    });
    tb.appendChild(tr);
  });
  t.appendChild(tb); box.appendChild(t);
}

async function clearMemory(){
  const sid = $('#temp-session').value.trim() || 'default';
  if(!confirm('确认清空会话「'+sid+'」的临时记忆流水？核心记忆（Obsidian）会保留。')) return;
  const bot = ($('#temp-bot') && $('#temp-bot').value) || '';
  await api('/api/memory/clear',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({session_id:sid, bot})});
  loadTemp();
}
async function summarizeMemory(inputSel){
  const sid = $(inputSel).value.trim() || 'default';
  const botSel = inputSel==='#mem-session' ? '#mem-bot' : '#temp-bot';
  const bot = ($(botSel) && $(botSel).value) || '';
  const res = await api('/api/memory/summarize',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({session_id:sid, bot})});
  alert(res.ok ? ('总结完成：'+res.lines+' 条流水 → 核心记忆（重要度 '+res.importance+'）')
               : ('总结未完成：'+res.reason));
  loadMemory(); loadTemp();   // 流水清空 + 核心记忆 +1，两页都刷新
}
async function migrateMemory(){
  const root = $('#mem-migrate-root').value.trim();
  if(!confirm('将把旧平台 CoreMemory/*.json 的核心记忆导入 Obsidian vault，确认继续？')) return;
  const bot = ($('#mem-bot') && $('#mem-bot').value) || '';
  const res = await api('/api/memory/migrate',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({root, bot})});
  $('#mem-migrate-result').textContent = '导入 '+res.imported+' 条，跳过 '+res.skipped+' 条'
    + (res.errors && res.errors.length ? '；错误：'+res.errors.join(' / ') : '');
  loadMemory();
}

let modelData = {};
async function loadModels(){
  const d = await api('/api/models');
  modelData = {};
  const box = $('#model-list'); box.innerHTML='';
  d.providers.forEach(p=>{
    modelData[p.name] = p;
    const card=document.createElement('div'); card.className='mcard'+(p.is_active?' active':'');
    const name=document.createElement('div'); name.className='mname'; name.textContent=p.name+(p.is_active?' （当前）':'');
    card.appendChild(name);
    const meta=document.createElement('div'); meta.className='mmeta'; meta.textContent='type='+p.type+' · model='+p.model;
    card.appendChild(meta);
    const items = [
      ['base_url', p.base_url || '-'],
      ['api_key', p.api_key_display],
      ['temperature', p.temperature],
      ['max_tokens', p.max_tokens],
      ['remove_parentheses', p.remove_parentheses],
    ];
    items.forEach(([k,v])=>{
      const kv=document.createElement('div'); kv.className='kv';
      const b=document.createElement('b'); b.textContent=k;
      kv.appendChild(b); kv.appendChild(document.createTextNode(String(v)));
      card.appendChild(kv);
    });
    const row=document.createElement('div'); row.className='row'; row.style.marginTop='10px';
    const sw=document.createElement('button'); sw.className='ghost'; sw.textContent = p.is_active?'已激活':'切换'; sw.disabled = p.is_active;
    sw.onclick=()=>switchModel(p.name);
    const ed=document.createElement('button'); ed.className='ghost'; ed.textContent='编辑'; ed.onclick=()=>openEdit(p.name);
    const dl=document.createElement('button'); dl.className='ghost'; dl.textContent='删除'; dl.onclick=()=>deleteModel(p.name);
    row.appendChild(sw); row.appendChild(ed); row.appendChild(dl);
    card.appendChild(row);
    box.appendChild(card);
  });
}
async function switchModel(name){
  await api('/api/models/switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});
  loadModels();
}

let editingName = null;
function openAdd(){
  editingName = null;
  $('#modal-title').textContent = '新增模型';
  $('#f-name').value=''; $('#f-name').readOnly=false;
  $('#f-type').value='openai'; $('#f-base').value=''; $('#f-key').value='';
  $('#f-model').value=''; $('#f-temp').value=0.7; $('#f-max').value=1024; $('#f-rmp').checked=false;
  $('#modal-hint').textContent='';
  closeAllModals();
  $('#modal').hidden=false;
}
function openEdit(name){
  const p = modelData[name]; if(!p) return;
  editingName = name;
  $('#modal-title').textContent = '编辑模型 · '+name;
  $('#f-name').value=name; $('#f-name').readOnly=true;
  $('#f-type').value=p.type||'openai'; $('#f-base').value=p.base_url||'';
  $('#f-key').value=p.api_key||''; $('#f-model').value=p.model||'';
  $('#f-temp').value=(p.temperature!=null?p.temperature:0.7); $('#f-max').value=(p.max_tokens!=null?p.max_tokens:1024);
  $('#f-rmp').checked=!!p.remove_parentheses;
  $('#modal-hint').textContent = p.api_key_secret ? '（API Key 留空则保留现有密钥，密钥不回显）' : '';
  closeAllModals();
  $('#modal').hidden=false;
}
function closeModal(){ $('#modal').hidden=true; }
function closeAllModals(){ $('#modal').hidden=true; $('#obs-modal').hidden=true;
  $('#doc-modal').hidden=true; $('#robot-modal').hidden=true;
  $('#user-modal').hidden=true; $('#group-modal').hidden=true; }
async function saveModel(){
  const payload = {
    name: $('#f-name').value.trim(),
    type: $('#f-type').value.trim(),
    base_url: $('#f-base').value.trim(),
    api_key: $('#f-key').value.trim(),
    model: $('#f-model').value.trim(),
    temperature: $('#f-temp').value==='' ? null : Number($('#f-temp').value),
    max_tokens: $('#f-max').value==='' ? null : Number($('#f-max').value),
    remove_parentheses: $('#f-rmp').checked,
  };
  if(!payload.name){ alert('名称不能为空'); return; }
  let res;
  if(editingName){
    res = await api('/api/models/'+encodeURIComponent(editingName),{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  } else {
    res = await api('/api/models',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  }
  if(res.error){ alert(res.error); return; }
  closeModal(); loadModels();
}
async function deleteModel(name){
  if(!confirm('确认删除模型「'+name+'」？')) return;
  const res = await api('/api/models/'+encodeURIComponent(name),{method:'DELETE'});
  if(res.error){ alert(res.error); return; }
  loadModels();
}

function kvRow(k,v){ return '<div class="kv"><b>'+k+'</b>'+v+'</div>'; }
function badge(ok,text){ return '<span class="tag '+(ok?'ok':'bad')+'">'+text+'</span>'; }
let obsData = {};
async function loadObsidian(){
  const d = await api('/api/obsidian/status');
  obsData = d;
  $('#obs-updated').textContent = '更新于 '+d.checked_at;
  const id = d.identity || {};
  let h='';
  h += kvRow('MCP 端点', d.endpoint);
  h += kvRow('握手', (d.authenticated?badge(true,'已鉴权'):badge(false,'未通过')) + ' · 延迟 '+(d.latency_ms!=null?d.latency_ms+' ms':'-'));
  h += kvRow('可用工具', d.tools_count ? d.tools_count+' 个' : '-');
  if(!d.authenticated && d.detail){ h += '<p class="note" style="color:#b23b3b;">'+d.detail+'</p>'; }
  h += kvRow('目标仓库', d.vault || '-');
  h += kvRow('仓库身份校验', d.identity
      ? (id.ok ? badge(true,'通过 · 是目标仓库') : badge(false,'未通过 · 禁止写入'))
      : badge(false,'未执行'));
  if(d.identity && !id.ok){ h += '<p class="note" style="color:#b23b3b;">'+id.reason+'</p>'; }
  if(d.identity && id.ok){
    h += kvRow('服务端根目录', (id.serving_root||[]).join(', ') || '（空）');
  }
  h += kvRow('API Key', (d.key.configured?badge(true,'已就绪'):badge(false,'未配置'))
      + ' · 来源：'+d.key.source);
  h += kvRow('连接器', d.connector);
  h += kvRow('本地仓库路径', d.vault_path + (d.vault_exists?badge(true,'存在'):badge(false,'不存在')));
  h += kvRow('记忆根目录', d.memory_root);
  h += kvRow('Soul 目录', '<code class="path">'+(d.soul_root||'-')+'</code>');
  h += kvRow('Users 目录', '<code class="path">'+(d.users_root||'-')+'</code>');
  h += kvRow('Rule 目录', '<code class="path">'+(d.rule_root||'-')+'</code>（vault 根级）');
  h += kvRow('核心记忆目录', '<code class="path">'+(d.permanent_root||'-')+'</code>');
  h += kvRow('临时记忆目录', '<code class="path">'+(d.temporary_root||'-')+'</code>');
  $('#obs-status').innerHTML = h;
}
function openObsEdit(){
  $('#f-obs-endpoint').value = obsData.endpoint || '';
  $('#f-obs-vaultname').value = obsData.vault || '';
  $('#f-obs-vault').value = obsData.vault_path || '';
  $('#f-obs-key').value = '';
  $('#obs-modal-hint').textContent = 'API Key 不写明文：留空则自动从目标仓库的插件 data.json 读取；'
    + '也可填 ${ENV_NAME} 引用环境变量。当前来源：'+(obsData.key?obsData.key.source:'-');
  closeAllModals();
  $('#obs-modal').hidden = false;
}
function closeObsModal(){ $('#obs-modal').hidden = true; }
async function saveObsConfig(){
  const payload = {
    endpoint: $('#f-obs-endpoint').value.trim(),
    vault: $('#f-obs-vaultname').value.trim(),
    vault_path: $('#f-obs-vault').value.trim(),
    api_key: $('#f-obs-key').value.trim(),
  };
  const res = await api('/api/obsidian',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  if(res.error){ alert(res.error); return; }
  closeObsModal(); loadObsidian();
}
$('#obs-refresh').onclick = loadObsidian;
$('#obs-edit').onclick = openObsEdit;
$('#obs-modal-x').onclick = closeObsModal;
$('#obs-modal-cancel').onclick = closeObsModal;
$('#obs-modal-save').onclick = saveObsConfig;
$('#obs-modal').addEventListener('click', e => { if(e.target.id==='obs-modal') closeObsModal(); });
$('#model-add').onclick = openAdd;
$('#modal-x').onclick = closeModal;
$('#modal-cancel').onclick = closeModal;
$('#modal-save').onclick = saveModel;
$('#modal').addEventListener('click', e => { if(e.target.id==='modal') closeModal(); });

$('#mem-refresh').onclick = () => { ensureBotOptions(true).then(loadMemory); };
$('#bot-start').onclick = startBot;
$('#bot-stop').onclick = stopBot;
$('#bot-refresh').onclick = loadBotRuntime;
$('#batch-save').onclick = saveBotBatch;
$$('#ov-token-seg .seg').forEach(b => b.onclick = () => loadTokenDays(+b.dataset.days));
$('#mem-bot').onchange = loadMemory;
$('#temp-bot').onchange = loadTemp;
$('#cg-try-bot').onchange = () => {
  // 选了所属机器人后，@ 匹配名缺省填它的登记昵称（可手动覆盖）
  const bot = $('#cg-try-bot').value, input = $('#cg-try-robot');
  if(!input.value.trim() && bot){
    const r = (cgState.robots||[]).find(x=>x.id===bot);
    if(r) input.value = r.name;
  }
};
$('#mem-summarize').onclick = () => summarizeMemory('#mem-session');
$('#mem-migrate').onclick = migrateMemory;
$('#temp-refresh').onclick = () => { ensureBotOptions(true).then(loadTemp); };
$('#temp-clear').onclick = clearMemory;
$('#temp-summarize').onclick = () => summarizeMemory('#temp-session');
$('#soul-refresh').onclick = () => loadDocs('soul');
$('#users-refresh').onclick = () => loadDocs('users');
$('#soul-bot').onchange = () => loadDocs('soul');
$('#users-bot').onchange = () => loadDocs('users');
$('#soul-add').onclick = () => openDocAdd('soul');
$('#users-add').onclick = () => openDocAdd('users');
$('#rule-add').onclick = () => openDocAdd('rule');
$('#rule-refresh').onclick = () => loadDocs('rule');
$('#rule-bot').onchange = () => loadDocs('rule');
$('#doc-modal-x').onclick = closeDocModal;
$('#doc-modal-cancel').onclick = closeDocModal;
$('#doc-modal-save').onclick = saveDoc;
$('#doc-modal').addEventListener('click', e => { if(e.target.id==='doc-modal') closeDocModal(); });
$('#cr-add').onclick = openRobotAdd;
$('#cr-refresh').onclick = loadChatRobots;
$('#robot-modal-x').onclick = closeRobotModal;
$('#robot-modal-cancel').onclick = closeRobotModal;
$('#robot-modal-save').onclick = saveRobot;
$('#robot-modal').addEventListener('click', e => { if(e.target.id==='robot-modal') closeRobotModal(); });
$('#cu-add').onclick = openUserAdd;
$('#cu-refresh').onclick = loadChatUsers;
$('#user-modal-x').onclick = closeUserModal;
$('#user-modal-cancel').onclick = closeUserModal;
$('#user-modal-save').onclick = saveUser;
$('#user-modal').addEventListener('click', e => { if(e.target.id==='user-modal') closeUserModal(); });
$('#cg-add').onclick = openGroupAdd;
$('#cg-refresh').onclick = loadChatGroups;
$('#cg-try').onclick = tryGroupDecide;
$('#cg-try-content').addEventListener('keydown', e => { if(e.key==='Enter') tryGroupDecide(); });
// 回复结果卡片是每次试算重建的 innerHTML，用事件委托绑定「生成回复预览」
$('#cg-decide').addEventListener('click', e => {
  if(e.target && e.target.id==='cg-reply-gen') generateGroupReply();
});
$('#group-modal-x').onclick = closeGroupModal;
$('#group-modal-cancel').onclick = closeGroupModal;
$('#group-modal-save').onclick = saveGroup;
$('#group-modal').addEventListener('click', e => { if(e.target.id==='group-modal') closeGroupModal(); });
$('#nav-console').onclick = () => toggleParent('console', 'overview');
$('#nav-chatbot').onclick = () => toggleParent('chatbot', 'chat-robots');
$('#nav-memory').onclick = () => toggleParent('memory', 'core');
$('#nav-settings').onclick = () => toggleParent('settings', 'models');
$$('.navitem').forEach(b => { if(b.dataset.parent) return; b.onclick = () => showView(b.dataset.view); });
(function initialView(){
  // 支持 #core / #temp 这类深链，刷新后停在同一个子页，也便于自动化排查
  let h = (location.hash || '').replace(/^#/, '');
  if(h === 'console') h = 'overview';   // 旧深链 #console 兼容到「系统概览」
  showView(h && document.getElementById('view-' + h) ? h : 'overview');
})();
</script>
</body>
</html>"""
