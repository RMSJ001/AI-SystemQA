"""Chat Bot · 运行时：Start Bot / Stop Bot、适配器进程管理、消息入站处理。

为什么单独跑一个进程（v1.0 决定）
--------------------------------
微信收发依赖旧平台的 `wxbot.py`，它 import 的是 **cp312 编译扩展**
（wechatauto / numpy / cv2 / pywin32 / comtypes），控制台跑在 3.13 上装不进来。
所以：

    控制台进程 (3.13, FastAPI :8080)  ──HTTP──  adapter 进程 (3.12, wxbot.py)

adapter 只做 I/O：收消息 → POST /api/bot/inbound → 拿到 reply → SendMsg。
判定、Soul/User/Rule、模型、记忆全部留在控制台，业务不分裂。

进程模型对齐旧平台：单实例锁（由 adapter 侧 `wxbot.acquire_instance_lock` 保证，
旧平台与本平台共用同一把锁，避免两边同时监听导致「每条消息回两遍」）+ 心跳判活。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from app import paths
from app.bot.capabilities import emit_replied
from app.bot.engine import SUMMARY_COMMANDS
from app.bot.prompt_builder import PromptBuilder
from app.bot.router import Router
from app.core.config import get_config
from app.core.logging import logger
from app.memory.manager import get_manager
from app.memory.store import MemoryStore
from app.models.client import client

# 离线包内默认位置（相对包根）。开发机 settings.yaml 里仍写 E:/... 绝对路径，
# resolve() 会原样使用，两边互不影响。
DEFAULT_WORKDIR = "runtime/wechat"
# 兼容兜底：源码树直接跑、且配置被清空时，若旧平台目录还在就继续用它
LEGACY_WORKDIR = r"E:/Tools/wechatbot-new-offline/wechatbot-new-offline-2.2.8.5"
HEARTBEAT_TIMEOUT = 15          # 秒；超过视为适配器失联（旧平台也是 15 秒）
STARTUP_TIMEOUT = 40            # 秒；等第一次心跳的上限（旧平台要等微信窗口就绪）

_GROUP_KINDS = ("group", "chatroom", "群聊", "群")
_PRIVATE_KINDS = ("private", "friend", "dm", "私聊", "好友")


def detect_chat_type(chat: dict, is_group_name=None) -> str:
    """判定一条入站消息是私聊还是群聊（适配器优先，配置兜底）。

    优先级：
      1. 适配器显式上报 `is_group: true/false` —— 最可靠（它读的是会话 wxid，
         群会话以 `@chatroom` 结尾，不受备注名 / 改名影响）；
      2. 适配器上报 `type: group|private`；
      3. 两者都没有（老版本适配器）→ 名字命中群消息列表就按群处理；
      4. 都不匹配 → 私聊。

    第 3 步是这次「群消息被当私聊、跳过门禁直接回复」的兜底修复：
    即使适配器没升级，只要群在表里登记过，就不会再走错判定分支。
    """
    chat = chat or {}
    flag = chat.get("is_group")
    if isinstance(flag, bool):
        return "group" if flag else "private"
    kind = str(chat.get("type") or "").strip().lower()
    if kind in _GROUP_KINDS:
        return "group"
    if kind in _PRIVATE_KINDS:
        return "private"
    name = str(chat.get("name") or "").strip()
    if name and is_group_name and is_group_name(name):
        return "group"
    return "private"


class BotRuntime:
    """全局单例：一个控制台只跑一个机器人实例。"""

    def __init__(self, *, router=None, manager=None, store=None, engine=None,
                 builder=None):
        self.router = router or Router()
        self.manager = manager or get_manager()
        self.store = store or MemoryStore()
        self.engine = engine
        self.builder = builder or PromptBuilder()
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._state = "stopped"
        self._robot: dict | None = None
        self._token = ""
        self._started_at = 0.0
        self._last_hb = 0.0
        self._adapter_info: dict = {}
        self._error = ""
        self._events: deque = deque(maxlen=60)
        self._stats = {"inbound": 0, "replied": 0, "ignored": 0, "errors": 0}
        self._inferred_groups: set[str] = set()   # 已提示过「按配置推断为群」的会话名
        self._misrouted_groups: set[str] = set()  # 已提示过「登记的群被上报成私聊」的会话名

    # ---------- 配置 ----------
    @staticmethod
    def adapter_config() -> dict:
        b = (get_config().get("bot", {}) or {}).get("adapter", {}) or {}
        raw_workdir = paths.overlay(
            "3B_ADAPTER_WORKDIR", str(b.get("workdir") or DEFAULT_WORKDIR))
        workdir = paths.resolve(raw_workdir)
        # 源码树兼容：包内 runtime/wechat 不存在，但机器上有旧平台目录时继续用旧的
        if not workdir.is_dir() and not paths.overlay("3B_ADAPTER_WORKDIR", ""):
            legacy = paths.resolve(LEGACY_WORKDIR)
            if legacy.is_dir():
                workdir = legacy

        py = paths.overlay("3B_ADAPTER_PYTHON", str(b.get("python") or "").strip())
        if not py:
            cand = workdir / "python.exe"
            py = str(cand) if cand.exists() else "python"
        elif paths.has_sep(py):
            py = str(paths.resolve(py))     # 相对路径也相对包根，不依赖 cwd

        script = str(b.get("script") or "adapter/wx_adapter.py")
        if not os.path.isabs(script):
            script = str(paths.resolve(script))
        return {"workdir": str(workdir), "python": py, "script": script,
                "enabled": bool(b.get("enabled", True))}

    # ---------- 事件 ----------
    def _event(self, kind: str, text: str, **extra):
        item = {"ts": time.time(), "time": time.strftime("%H:%M:%S"),
                "kind": kind, "text": text, **extra}
        self._events.appendleft(item)
        if kind == "error":
            logger.warning(f"[bot] {text}")
        else:
            logger.info(f"[bot] {text}")

    def events(self) -> list:
        return list(self._events)

    # ---------- 状态 ----------
    def status(self) -> dict:
        alive = bool(self._proc and self._proc.poll() is None)
        hb_age = (time.time() - self._last_hb) if self._last_hb else None
        if self._state == "running" and (not alive or
                                         (hb_age is not None and hb_age > HEARTBEAT_TIMEOUT)):
            self._state = "error" if not alive else "stalled"
            if not alive:
                self._error = self._error or "适配器进程已退出"
        listen = self.router.listen_list(self._robot["id"]) if self._robot else []
        return {
            "state": self._state,
            "robot": dict(self._robot) if self._robot else None,
            "pid": self._proc.pid if alive else None,
            "started_at": self._started_at,
            "uptime": int(time.time() - self._started_at) if self._started_at else 0,
            "heartbeat_age": round(hb_age, 1) if hb_age is not None else None,
            "heartbeat_ok": bool(hb_age is not None and hb_age <= HEARTBEAT_TIMEOUT),
            "adapter": dict(self._adapter_info),
            "listen": listen,
            "listen_count": len(listen),
            "error": self._error,
            "stats": dict(self._stats),
            "events": self.events(),
            "config": self.adapter_config(),
        }

    # ---------- 启动 / 停止 ----------
    async def start(self, name: str = "") -> dict:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return {"ok": False, "error": "机器人已在运行，请先 Stop Bot"}

            cfg = self.adapter_config()
            if not cfg["enabled"]:
                return {"ok": False, "error": "settings.yaml 里 bot.adapter.enabled = false，适配器被禁用"}

            robot = None
            want = str(name or "").strip()
            if want:
                robot = self.router.robot(want)
                if robot is None:
                    self._state, self._error = "error", (
                        f"未登记的微信昵称：{want}。请到「Chat Bot Rule › 机器人列表」新增同名条目后再启动。")
                    self._event("error", self._error)
                    return {"ok": False, "error": self._error, "need_register": want}

            self._robot = robot
            self._token = uuid.uuid4().hex
            self._error = ""
            self._last_hb = 0.0
            self._adapter_info = {}
            self._started_at = time.time()
            self._state = "starting"
            self._event("info", f"正在启动适配器"
                               f"{'（' + robot['name'] + '）' if robot else '（等待微信昵称）'}")

            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
            env["WECHATBOT_TOKEN"] = self._token
            argv = [cfg["python"], cfg["script"],
                    "--endpoint", paths.endpoint(), "--token", self._token]
            if robot:
                argv += ["--expect-name", robot["name"]]
            try:
                self._proc = subprocess.Popen(
                    argv, cwd=cfg["workdir"], env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except FileNotFoundError:
                self._state, self._error = "error", (
                    f"找不到适配器解释器：{cfg['python']}。请在 settings.yaml 的 bot.adapter.python 指定旧平台自带的 python.exe。")
                self._event("error", self._error)
                return {"ok": False, "error": self._error}
            except Exception as e:  # noqa: BLE001
                self._state, self._error = "error", f"启动适配器失败：{e}"
                self._event("error", self._error)
                return {"ok": False, "error": self._error}

        threading.Thread(target=self._pump, daemon=True).start()
        self._event("info", f"适配器进程已拉起 pid={self._proc.pid}")

        # 等第一次心跳（适配器要先初始化微信接口，可能要几秒）
        deadline = time.time() + STARTUP_TIMEOUT
        while time.time() < deadline:
            await asyncio.sleep(0.5)
            if self._state in ("running", "error"):
                break
            if self._proc and self._proc.poll() is not None:
                break
        if self._state == "starting":
            self._state = "running" if self._last_hb else "error"
            if not self._last_hb:
                self._error = self._error or "适配器未在超时时间内上报心跳（检查微信是否已登录）"
                self._event("error", self._error)
        return {"ok": self._state == "running", "error": self._error,
                "status": self.status()}

    def _pump(self):
        """把适配器 stdout 收进事件流，进程退出时置错误状态。"""
        proc = self._proc
        if not proc or not proc.stdout:
            return
        for line in proc.stdout:
            line = (line or "").rstrip()
            if not line:
                continue
            self._event("adapter", line)
        code = proc.poll()
        if self._state not in ("stopped", "stopping"):
            self._state = "error"
            self._error = self._error or f"适配器进程退出（exit={code}）"
            self._event("error", self._error)

    async def stop(self) -> dict:
        with self._lock:
            proc, self._proc = self._proc, None
            self._state = "stopping"
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                for _ in range(30):
                    await asyncio.sleep(0.2)
                    if proc.poll() is not None:
                        break
                else:
                    proc.kill()
            except Exception as e:  # noqa: BLE001
                self._event("error", f"停止适配器异常：{e}")
        self._state = "stopped"
        self._robot = None
        self._token = ""
        self._started_at = 0.0
        self._last_hb = 0.0
        self._adapter_info = {}
        self._error = ""
        self._event("info", "机器人已停止")
        return {"ok": True, "status": self.status()}

    # ---------- 适配器回调 ----------
    def check_token(self, token: str) -> bool:
        return bool(self._token) and str(token or "") == self._token

    def heartbeat(self, info: dict | None = None) -> dict:
        self._last_hb = time.time()
        if info:
            self._adapter_info = {**self._adapter_info, **info}
        if self._state in ("starting", "stalled"):
            self._state = "running"
        return {"ok": True, "state": self._state}

    def bind_robot(self, wx_name: str) -> dict:
        """适配器上报微信昵称：登记过才允许继续，未登记则 fail-closed。"""
        name = str(wx_name or "").strip()
        # 无论校验是否通过都记下登录昵称：控制台可据此提示 / 自动切换机器人
        self._adapter_info["nickname"] = name
        robot = self.router.robot(name)
        if robot is None:
            msg = (f"未登记的微信昵称：{name}。请到「Chat Bot Rule › 机器人列表」"
                   f"新增同名条目后再启动。")
            self._state, self._error, self._robot = "error", msg, None
            self._event("error", msg)
            return {"ok": False, "error": msg, "need_register": name}
        if robot.get("app") != "wechat":
            msg = f"机器人「{name}」的应用程序是 {robot.get('app')}，不是微信，无法用微信适配器启动。"
            self._state, self._error, self._robot = "error", msg, None
            self._event("error", msg)
            return {"ok": False, "error": msg}
        if self._robot and self._robot["id"] != robot["id"]:
            msg = (f"登录的微信昵称是「{name}」，与控制台选定的"
                   f"「{self._robot['name']}」不一致。请确认登录账号。")
            self._state, self._error, self._robot = "error", msg, None
            self._event("error", msg)
            return {"ok": False, "error": msg}
        self._robot = robot
        self._event("info", f"机器人匹配成功：{name}（{robot['id']}）")
        return {"ok": True, "robot": robot,
                "listen": self.router.listen_list(robot["id"])}

    # ---------- 消息入站 ----------
    async def handle_inbound(self, payload: dict, *, send: bool = True) -> dict:
        """一条消息的完整处理链：路由 → 判定 → prompt → 模型 → 记忆 → 回复文本。"""
        self._stats["inbound"] += 1
        chat = payload.get("chat") or {}
        msg = payload.get("message") or {}
        name = str(chat.get("name") or "").strip()
        chat_type = detect_chat_type(chat, self.router.is_group)
        # 适配器没上报类型、靠群消息列表兜底认出来的：只提示一次，方便排查旧适配器
        if (chat_type == "group" and not isinstance(chat.get("is_group"), bool)
                and not str(chat.get("type") or "").strip()
                and name and name not in self._inferred_groups):
            self._inferred_groups.add(name)
            self._event("info", f"「{name}」未上报会话类型，按群消息列表识别为群聊")
        content = str(msg.get("content") or "").strip()
        attr = str(msg.get("attr") or "friend")
        sender = str(msg.get("sender") or "").strip()

        # 一批消息的逐条原文（适配器上报 `message.messages`）。老适配器只有 content，
        # 就退化成一整条，行为与改造前完全一致（向后兼容）。
        parts: list[dict] = []
        for m in (msg.get("messages") or []):
            if not isinstance(m, dict):
                continue
            t = str(m.get("text") or "").strip()
            if t:
                parts.append({"sender": str(m.get("sender") or "").strip(), "text": t})
        if not parts and content:
            parts = [{"sender": sender, "text": content}]
        texts = [p["text"] for p in parts]

        if not self._robot:
            return {"ok": False, "reply": None, "error": "机器人未运行"}
        bot_id = self._robot["id"]

        # 自己发的消息：只留档，不回复（旧平台同样直接 return）
        if attr == "self":
            self._record_parts(name, parts or [{"sender": sender, "text": content}],
                               "assistant", self._persona(""), bot_id, "self", chat_type)
            return {"ok": True, "reply": None, "skipped": "self"}

        if not content and not parts:
            return {"ok": True, "reply": None, "skipped": "empty"}

        route = self.router.resolve(bot_id, name, chat_type)
        persona = route.soul or "default"

        # 可观测性：适配器把「群消息列表里登记过的会话」上报成私聊时，群聊的
        # 回复概率 / 接收所有消息 / @ / Rule 门禁会整体被绕过，表现就是「每次都回」。
        # 只告警不改判定 —— 适配器显式上报优先是既定约定（见 tests/test_routing.py）。
        if (chat_type == "private" and name and self.router.is_group(name)
                and name not in self._misrouted_groups):
            self._misrouted_groups.add(name)
            self._event("warn", f"[{name}] 已在群消息列表登记，但适配器上报为私聊 → "
                                f"本条走私聊概率 {route.dm_probability}%，"
                                f"群聊回复概率与「接收所有消息」均未生效")

        # 固定回复优先：Rule 文档 `## 固定回复` 命中即直返，不调模型、不检索记忆。
        # 逐条匹配（群聊 content 带「张三：1」前缀，整块比较不会等于 `1`），
        # 命中即绕过群聊门禁与概率——配了固定回复却不回，比不回更让人困惑。
        rules = self.router.fixed_rules(route)
        fixed, fixed_hit = self.router.fixed_reply_batch(
            route, texts, rules=rules, fallback=content)
        if fixed:
            rule_label = "、".join(route.rules) or route.rule
            decision = {
                "reply": True, "chat_type": chat_type, "fixed": True,
                "fixed_trigger": fixed_hit, "batched": len(texts),
                "reason": (f"命中固定回复（Rule：{rule_label}，触发原文「{fixed_hit}」）"
                           "→ 直接回复，未调用模型"),
            }
        else:
            decision = self.router.decide(route, content, parts=texts)

        if not decision.get("reply"):
            self._stats["ignored"] += 1
            self._record_parts(name, parts, "user", persona, bot_id, "ignored", chat_type)
            self._event("ignore", f"[{name}] {decision.get('reason', '未回复')}")
            return {"ok": True, "reply": None, "decision": decision,
                    "route": route.as_dict()}

        try:
            if fixed:
                reply = fixed
                # 固定回复也要进短期上下文：否则下一轮模型不知道「自己刚才说过什么」，
                # 容易重复或自相矛盾（_generate 内部同样写 short）。
                key = f"{bot_id}::{name}::{persona}"
                self.store.add_short(key, "user", content)
                self.store.add_short(key, "assistant", reply)
            elif any(t.strip() in SUMMARY_COMMANDS for t in texts):
                # 旧平台 /总结：跳过条数检查，立即把临时记忆压成核心记忆
                res = await self.manager.summarize(name, persona, force=True, bot=bot_id)
                reply = (f"记忆总结完成：{res['lines']} 条流水 → 1 条核心记忆"
                         f"（重要度 {res['importance']}）" if res.get("ok")
                         else f"记忆总结未完成：{res.get('reason')}")
            else:
                reply = await self._generate(route, name, chat_type, sender, content, parts)
        except Exception as e:  # noqa: BLE001
            self._stats["errors"] += 1
            self._event("error", f"[{name}] 生成回复失败：{type(e).__name__}: {e}")
            return {"ok": False, "reply": None, "error": str(e),
                    "decision": decision, "route": route.as_dict()}

        self._stats["replied"] += 1
        self._record_parts(name, parts, "user", persona, bot_id, "replied", chat_type)
        self._safe_record(name, "assistant", reply, persona, bot_id, "replied")
        # 通用能力钩子：把这次回复的上下文交给该机器人自己的能力包（后台执行、
        # 异常隔离）。这里不认识任何具体能力；删掉 bots/<bot_id>/ 即完全关闭。
        # 模拟 / 预览（send=False）不触发，避免把试算写进业务账本。
        if send:
            emit_replied(bot=self._robot, chat_name=name, chat_type=chat_type,
                         sender=sender, parts=parts, content=content, reply=reply,
                         fixed=bool(fixed), decision=decision, route=route.as_dict())
        # 把判定原因带进事件：用户看到「又回了」时，在「机器人运行状态 › 事件」
        # 里能直接区分是被@ / 命中Rule / 私聊100% / 掷点通过，而不是靠猜。
        reason = str(decision.get("reason") or "")
        self._event("reply", f"[{name}] ← {reply[:60]}"
                            + ("（固定回复）" if fixed else "")
                            + (f" ｜判定：{reason[:90]}" if reason else ""),
                    reason=reason, chat_type=chat_type)
        return {"ok": True, "reply": reply, "decision": decision,
                "route": route.as_dict(), "send": bool(send)}

    @staticmethod
    def _persona(soul: str) -> str:
        return (soul or "").strip() or "default"

    @staticmethod
    def _part_text(part: dict, chat_type: str) -> str:
        """群聊留档带发言人（「张三：1」）；私聊不带（单人会话，前缀只会污染记忆）。"""
        s = str((part or {}).get("sender") or "").strip()
        t = str((part or {}).get("text") or "").strip()
        return f"{s}：{t}" if (chat_type == "group" and s) else t

    def _record_parts(self, session: str, parts: list, role: str, persona: str,
                      bot_id: str, tag: str, chat_type: str):
        """按条写临时记忆：一批 5 条就写 5 行，每行带自己的发言人。"""
        for p in parts or []:
            text = self._part_text(p, chat_type)
            if text:
                self._safe_record(session, role, text, persona, bot_id, tag)

    def _safe_record(self, session: str, role: str, content: str, persona: str,
                     bot_id: str, tag: str):
        """全量留档：所有消息都进临时记忆，用 tag 区分是否被回复。

        旧平台只记被回复的消息。这里按需求改成全量，但只有 tag=replied 的
        原文 + AI 回复会在总结时喂给模型，ignored 只汇成一行背景，
        既保留「全量读取」又不让噪声稀释总结质量。
        """
        try:
            self.manager.record(session, role, content, persona, bot=bot_id, tag=tag)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"写临时记忆失败（{session}/{role}）：{e}")

    async def _generate(self, route, name: str, chat_type: str, sender: str,
                        content: str, parts: list | None = None) -> str:
        """组装 prompt 并调用模型（含 top-k 记忆注入 + 短期上下文）。"""
        bot_id = route.robot_id
        persona = self._persona(route.soul)
        key = f"{bot_id}::{name}::{persona}"

        memory_messages = await asyncio.to_thread(
            self.manager.retrieve, name, content, self.manager.top_k, persona, bot=bot_id)
        history = self.store.get_short(key)

        if chat_type == "group":
            names: list[str] = []
            for p in (parts or []):
                s = str((p or {}).get("sender") or "").strip()
                if s and s not in names:
                    names.append(s)
            who = "、".join(names) or sender or "群成员"
            time_note = f"{time.strftime('%Y-%m-%d %H:%M:%S')} · 群聊 · 发言者：{who}"
            text = content
        else:
            time_note = time.strftime("%Y-%m-%d %H:%M:%S")
            text = content

        messages = self.builder.build_messages(
            history=history, current=text, memory_messages=memory_messages,
            soul=route.soul, user=route.user, rule=route.rules,
            bot_name=self._robot["name"] if self._robot else "", time_note=time_note)

        reply = await client.chat(messages)
        self.store.add_short(key, "user", text)
        self.store.add_short(key, "assistant", reply)
        return reply

    # ---------- 本地联调 ----------
    async def simulate(self, *, robot_name: str = "", chat_name: str = "",
                       content: str = "", chat_type: str = "private",
                       sender: str = "", attr: str = "friend",
                       messages: list | None = None) -> dict:
        """不接微信，用一条假消息跑完整链路（页面 / 测试用）。

        `messages=[{"sender","text"}]` 可模拟「一批合并消息」，验证按条判定与固定回复。
        """
        prev = self._robot
        if not self._robot:
            robot = self.router.robot(robot_name) if robot_name else None
            if robot is None:
                return {"ok": False,
                        "error": (f"机器人未启动，且「{robot_name}」不在机器人列表里"
                                  if robot_name else "机器人未启动，请先 Start Bot")}
            self._robot = robot
        try:
            payload = {
                "chat": {"name": chat_name, "type": chat_type,
                         "is_group": chat_type == "group"},
                "message": {"content": content, "sender": sender or chat_name,
                            "attr": attr, "messages": messages or []},
            }
            return await self.handle_inbound(payload, send=False)
        finally:
            self._robot = prev      # 试跑不能把运行时状态改成「已绑定机器人」


_runtime: BotRuntime | None = None
_runtime_lock = threading.Lock()


def get_runtime() -> BotRuntime:
    global _runtime
    if _runtime is None:
        with _runtime_lock:
            if _runtime is None:
                _runtime = BotRuntime()
    return _runtime
