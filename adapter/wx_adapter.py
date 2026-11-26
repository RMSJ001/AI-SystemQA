"""微信适配器：只做「收消息 / 发消息」的 I/O 进程。

必须用**旧平台自带的 Python 3.12** 运行（`wxbot.py` 依赖 cp312 编译扩展）：
    E:/Tools/wechatbot-new-offline/wechatbot-new-offline-2.2.8.5/python.exe

职责边界（刻意做得很薄）：
    收消息 -> POST /api/bot/inbound -> 拿到 reply -> wx.SendMsg
判定要不要回、用哪套 Soul/User/Rule、调哪个模型、怎么写记忆，全部在控制台（:8080）。
本进程不读配置、不碰 vault、不维护业务状态，崩了重启即可。

与旧平台共用同一把 `.bot_instance.lock`：两边同时跑会让每条消息各回一遍，
所以这里复用 `wxbot.acquire_instance_lock`，抢不到就退出。

自检（不依赖微信，验证与控制台的连通性）：
    python.exe wx_adapter.py --endpoint http://127.0.0.1:8080 --token XXX --dry-run
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request

QUEUE_WAITING_TIME = 7.0   # 秒；旧平台同款静默窗口，多条消息合并成一条再回
BATCH_MAX_WAIT = 12.0      # 秒；一批从第一条起算的最长等待
BATCH_MAX_ITEMS = 12       # 条；一批最多这么多，超了先发一批


# ---------------------------------------------------------------- HTTP

def _post(url: str, payload: dict, token: str, timeout: float = 90.0) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("X-Bot-Token", token)
    # 明确不走系统代理：本机回环被代理接管会变成 absolute-form 请求，直接 404
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": f"HTTP {e.code}: {body[:200]}"}


def log(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- 保持唤醒（关屏不锁）
# 持续向 Windows 声明本会话「不睡眠、不触发锁屏」，使 wechatauto 在无人值守时
# 仍能操控微信窗口。SetThreadExecutionState 是用户态调用，无需管理员权限。
# 默认同时阻止显示器关闭(ES_DISPLAY_REQUIRED)，彻底避免「一关屏就锁」；
# 若已在 Windows 设置里把「离开后要求登录」设为「从不」，可设环境变量
# WX_KEEP_DISPLAY_ON=0 允许显示器关闭，实现真正的关屏不锁。
_KEEP_AWAKE_STOP = threading.Event()
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002


def keep_awake_loop():
    try:
        set_state = ctypes.windll.kernel32.SetThreadExecutionState
    except Exception:  # noqa: BLE001
        set_state = None
    flags = _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED
    if os.environ.get("WX_KEEP_DISPLAY_ON", "1") != "0":
        flags |= _ES_DISPLAY_REQUIRED
    mode = "常亮防锁" if (flags & _ES_DISPLAY_REQUIRED) else "允许关屏(需系统已设不锁)"
    log(f"保持唤醒线程启动：{mode}")
    while not _KEEP_AWAKE_STOP.is_set():
        if set_state is not None:
            try:
                set_state(flags)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(30)


# ---------------------------------------------------------------- 合并缓冲

class Buffer:
    """同一会话静默 N 秒后再合并发送（旧平台 QUEUE_WAITING_TIME 行为）。

    与旧平台的差异（合并这件事本身保留：连发「在吗」「帮我」「看个东西」只该回一次）：
      - `max_wait`：一批从第一条起算，到点强制 flush。旧平台是纯 debounce，
        群里连续说话会不断重置定时器，导致机器人在活跃群里长时间不响应；
      - `max_items`：一批最多 12 条，超了先发一批，避免攒出几千字挤爆上下文；
      - 每条消息的 `sender` / `text` / `ts` 都随批上行，不再被压平成一个字符串。
    """

    def __init__(self, flush_cb, wait: float = QUEUE_WAITING_TIME,
                 max_wait: float = BATCH_MAX_WAIT, max_items: int = BATCH_MAX_ITEMS):
        self.flush_cb = flush_cb
        self.wait = wait
        self.max_wait = max_wait
        self.max_items = max_items
        self._items: dict[str, list] = {}
        self._first: dict[str, float] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def push(self, chat: str, text: str, meta: dict):
        ready = None
        with self._lock:
            items = self._items.setdefault(chat, [])
            if not items:
                self._first[chat] = time.time()
            items.append({"text": text,
                          "sender": str((meta or {}).get("sender") or ""),
                          "is_group": bool((meta or {}).get("is_group")),
                          "ts": time.time()})
            t = self._timers.pop(chat, None)
            if t is not None:
                t.cancel()
            first = self._first.get(chat) or time.time()
            if (len(items) >= self.max_items
                    or time.time() - first >= self.max_wait):
                ready = self._take(chat)
            else:
                timer = threading.Timer(self.wait, self._flush, args=(chat,))
                timer.daemon = True
                self._timers[chat] = timer
                timer.start()
        if ready:
            self.flush_cb(chat, ready)      # 锁外回调，避免回调里再进锁

    def _take(self, chat: str) -> list:
        """取出并清空某个会话的批次（必须持锁调用）。"""
        items = self._items.pop(chat, [])
        self._first.pop(chat, None)
        t = self._timers.pop(chat, None)
        if t is not None:
            t.cancel()
        return items

    def _flush(self, chat: str):
        with self._lock:
            items = self._take(chat)
        if items:
            self.flush_cb(chat, items)

    def flush_all(self):
        with self._lock:
            chats = list(self._items)
        for c in chats:
            self._flush(c)

    def apply(self, cfg: dict):
        """热同步控制台下发的合并参数（心跳每 5 秒捎带一次），非法值忽略。

        改参数只影响「之后新到 / 新起的计时」；已经在等的那一批仍按旧窗口到期，
        这比在改动瞬间强行 flush 更不容易把半句话拆成两批。
        """
        if not isinstance(cfg, dict):
            return

        def num(key, lo, hi, cur, cast=float):
            try:
                v = float(cfg.get(key))
            except (TypeError, ValueError):
                return cur
            if v != v:                     # NaN
                return cur
            return cast(min(max(v, lo), hi))

        wait = num("silence", 0.5, 60.0, self.wait)
        max_wait = max(num("max_wait", 1.0, 120.0, self.max_wait), wait)
        max_items = num("max_items", 1, 50, self.max_items, int)
        if (wait, max_wait, max_items) == (self.wait, self.max_wait, self.max_items):
            return
        self.wait, self.max_wait, self.max_items = wait, max_wait, max_items
        log(f"合并参数已同步：静默 {wait:g}s / 封顶 {max_wait:g}s / 每批 {max_items} 条")


# ---------------------------------------------------------------- 主流程

class Adapter:
    def __init__(self, endpoint: str, token: str, expect_name: str = ""):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.expect_name = expect_name
        self.wx = None
        self.nickname = ""
        self.listen: list = []
        self.stop_flag = threading.Event()
        self.outbox: queue.Queue = queue.Queue()
        self.buffer = Buffer(self._send_merged)
        self.worker = threading.Thread(target=self._worker_loop, daemon=True)
        self.hb = threading.Thread(target=self._heartbeat_loop, daemon=True)

    # ---------- 与控制台通信 ----------
    def fetch_config(self, nickname: str) -> dict:
        return _post(f"{self.endpoint}/api/bot/config",
                     {"robot_name": nickname}, self.token, timeout=20)

    def _worker_loop(self):
        while not self.stop_flag.is_set():
            try:
                item = self.outbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                return
            chat = item["chat"]
            is_group = bool(item.get("is_group"))
            payload = {
                # is_group 必须上报：群会话的判定链（@ / 触发词 / 概率）和私聊完全不同，
                # 少这个字段会让群消息按「私聊登记即回」处理，绕过所有群策略。
                "chat": {"name": chat, "is_group": is_group,
                         "type": "group" if is_group else "private"},
                "message": {
                    "content": item.get("content") or "",
                    # 逐条上送是权威来源：固定回复按条全等匹配、群门禁按条判 @ 与触发词、
                    # 临时记忆按条留档，都需要「谁说了什么」。content 只是可读版。
                    "messages": item.get("messages") or [],
                    "sender": item.get("sender") or chat,
                    "attr": "friend", "type": "text",
                },
            }
            try:
                res = _post(f"{self.endpoint}/api/bot/inbound", payload, self.token)
            except Exception as e:  # noqa: BLE001
                log(f"调用控制台失败（{chat}）：{e}")
                continue
            reply = (res or {}).get("reply")
            if not reply:
                if (res or {}).get("error"):
                    log(f"控制台返回错误（{chat}）：{res['error']}")
                continue
            self._send(chat, reply)

    def _send(self, chat: str, text: str):
        try:
            ok = self.wx.SendMsg(text, who=chat)
            log(f"已回复 {chat}: {text[:60]}")
            return ok
        except Exception as e:  # noqa: BLE001
            log(f"发送失败（{chat}）：{e}")
            return None

    def _send_merged(self, chat: str, items: list):
        """把一批消息打包成一个入站事件：扁平 content + 结构化的 messages。

        `content` 是给 prompt / 老代码用的可读版（群聊带「发言者：」前缀）；
        `messages` 是权威来源，每条带自己的 sender / text / ts。
        """
        items = [i for i in (items or []) if str(i.get("text") or "").strip()]
        if not items:
            return
        is_group = any(bool(i.get("is_group")) for i in items)
        if is_group:
            lines = []
            for i in items:
                s = str(i.get("sender") or "").strip()
                t = str(i.get("text") or "").strip()
                lines.append(f"{s}：{t}" if s else t)
            content = "\n".join(lines)
        else:
            # 私聊不拼前缀：单人发言，拼上去只会污染 prompt 和固定回复的全等匹配
            content = "\n".join(str(i.get("text") or "").strip() for i in items)
        senders: list[str] = []
        for i in items:
            s = str(i.get("sender") or "").strip()
            if s and s not in senders:
                senders.append(s)
        self.outbox.put({
            "chat": chat,
            "content": content.strip(),
            "is_group": is_group,
            "messages": [{"sender": str(i.get("sender") or "").strip(),
                          "text": str(i.get("text") or "").strip(),
                          "ts": i.get("ts")} for i in items],
            "sender": ("、".join(senders) if senders
                       else ("群成员" if is_group else chat)),
        })

    def _heartbeat_loop(self):
        while not self.stop_flag.wait(5):
            try:
                res = _post(f"{self.endpoint}/api/bot/heartbeat",
                            {"nickname": self.nickname, "listen": self.listen,
                             "ts": time.time()}, self.token, timeout=10)
                # 心跳响应顺带下发合并参数：控制台改完 5 秒内生效，不必重启机器人
                self.buffer.apply((res or {}).get("batch"))
            except Exception:  # noqa: BLE001
                pass

    # ---------- 监听 ----------
    @staticmethod
    def _is_group_chat(chat) -> bool:
        """判断会话是不是群聊。

        首选 `chat._wxid`：群会话 wxid 以 `@chatroom` 结尾，比名字可靠
        （改备注、重名都不影响；`who` 是显示名，可能被改）。拿不到 wxid 时
        再看 who 与几个可能的布尔属性，都没有就按私聊处理（保守）。
        """
        for attr in ("_wxid", "wxid", "who"):
            v = str(getattr(chat, attr, "") or "")
            if v.endswith("@chatroom"):
                return True
        for attr in ("is_group", "isGroup", "is_chatroom", "is_chatroom_"):
            v = getattr(chat, attr, None)
            if isinstance(v, bool):
                return v
        return False

    def _on_message(self, msg, chat):
        try:
            who = getattr(chat, "who", "") or ""
            attr = getattr(msg, "attr", "")
            if attr == "self":
                return                      # 自己发的，不回
            if attr != "friend":
                return                      # tickle / 非好友
            mtype = getattr(msg, "type", "text")
            content = getattr(msg, "content", "") or ""
            if mtype == "voice":
                try:
                    content = f"[语音消息] {msg.to_text()}"
                except Exception:  # noqa: BLE001
                    content = "[语音消息]"
            elif mtype == "link":
                try:
                    content = f"[卡片链接] {msg.get_url()}"
                except Exception:  # noqa: BLE001
                    content = "[卡片链接]"
            elif mtype != "text":
                content = f"[{mtype}消息] {content}".strip()
            if not str(content).strip():
                return
            self.buffer.push(who, str(content),
                             {"sender": getattr(msg, "sender", ""),
                              "is_group": self._is_group_chat(chat)})
        except Exception:  # noqa: BLE001
            log("监听回调异常:\n" + traceback.format_exc())

    def register(self, listen: list) -> list:
        ok, fail = [], []
        for item in listen:
            name = item.get("name")
            try:
                r = self.wx.AddListenChat(name, self._on_message)
            except Exception as e:  # noqa: BLE001
                log(f"监听 {name} 异常：{e}")
                r = None
            if r:
                ok.append(name)
                log(f"已监听：{name}（{item.get('chat_type')}）")
            else:
                fail.append(name)
                log(f"监听失败：{name}（会话不存在 / 未在最近会话里）")
        self.listen = ok
        return [{"name": n, "ok": n in ok} for n in [i.get("name") for i in listen]]

    # ---------- 入口 ----------
    def run(self, dry_run: bool = False) -> int:
        # 0) 自检模式不碰微信：任何 Python 版本都能跑，用来验证与控制台的连通
        if dry_run:
            cfg = self.fetch_config(self.expect_name or "（dry-run）")
            self.buffer.apply(cfg.get("batch"))
            log("dry-run 配置：" + json.dumps(cfg, ensure_ascii=False)[:400])
            _post(f"{self.endpoint}/api/bot/heartbeat",
                  {"nickname": self.expect_name, "dry_run": True}, self.token)
            return 0 if cfg.get("ok") else 2

        # 1) 抢单实例锁（与旧平台共用）
        sys.path.insert(0, os.getcwd())
        try:
            import wxbot
        except Exception as e:  # noqa: BLE001
            log(f"导入 wxbot 失败（需用旧平台的 3.12 解释器运行）：{e}")
            return 3

        lock_path = os.path.join(os.getcwd(), ".bot_instance.lock")
        lock, status = wxbot.acquire_instance_lock(lock_path)
        if status == "busy":
            log("已有一个机器人进程在运行（.bot_instance.lock 被占用）。"
                "同时跑两个实例会让每条消息各回一遍，本进程退出。")
            return 4
        if str(status).startswith("error:"):
            log(f"实例锁不可用（{status[6:]}），继续启动")

        try:
            log("正在初始化微信接口…")
            self.wx = wxbot.WeChat()
            self.nickname = getattr(self.wx, "nickname", "") or ""
            log(f"微信登录昵称：{self.nickname}")

            cfg = self.fetch_config(self.nickname)
            if not cfg.get("ok"):
                log(f"控制台拒绝启动：{cfg.get('error')}")
                return 2
            if self.expect_name and self.nickname != self.expect_name:
                log(f"登录昵称与控制台选定不一致：{self.nickname} != {self.expect_name}")
                return 2

            self.buffer.apply(cfg.get("batch"))   # 启动即用控制台的合并参数

            self.worker.start()
            self.hb.start()
            # 保持唤醒：bot 运行期间系统不睡眠、不触发锁屏（关屏不锁）
            _keep_awake = threading.Thread(target=keep_awake_loop, daemon=True)
            _keep_awake.start()
            self.register(cfg.get("listen") or [])
            _post(f"{self.endpoint}/api/bot/heartbeat",
                  {"nickname": self.nickname, "listen": self.listen}, self.token)

            log("开始监听（Ctrl+C / Stop Bot 结束）")
            self.wx.KeepRunning()
            while not self.stop_flag.is_set():
                time.sleep(1)
            return 0
        except KeyboardInterrupt:
            log("收到中断信号，退出")
            return 0
        except Exception:  # noqa: BLE001
            log("运行异常:\n" + traceback.format_exc())
            return 1
        finally:
            self.stop_flag.set()
            _KEEP_AWAKE_STOP.set()
            try:
                self.buffer.flush_all()
            except Exception:  # noqa: BLE001
                pass
            try:
                wxbot.release_instance_lock(lock)
            except Exception:  # noqa: BLE001
                pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="微信 I/O 适配器（只收发，不做业务）")
    ap.add_argument("--endpoint", default="http://127.0.0.1:8080")
    ap.add_argument("--token", default=os.environ.get("WECHATBOT_TOKEN", ""))
    ap.add_argument("--expect-name", default="")
    ap.add_argument("--dry-run", action="store_true",
                    help="不初始化微信，只验证与控制台的连通与配置分发")
    a = ap.parse_args(argv)
    if not a.token:
        log("缺少 --token（控制台 Start Bot 时会注入）")
        return 5
    return Adapter(a.endpoint, a.token, a.expect_name).run(dry_run=a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
