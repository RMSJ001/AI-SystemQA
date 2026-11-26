"""机器人能力包 · 通用发现 / 绑定 / 分发层（不含任何业务语义）。

设计边界
--------
平台核心只需在事件发生时调用一次 ``emit_replied(...)``，其余全在这里：

* 能力包放在 ``<ROOT>/bots/<bot_id>/<capability>/`` 下，目录名即机器人 ID；
* 每个包一个 ``manifest.yaml``::

      name: some-capability
      event: bot.replied          # 可选，默认 bot.replied
      enabled: true               # 可选，默认 true
      entry: handler.py           # 可选，默认 handler.py
      callable: on_event          # 可选，默认 on_event
      bots: [机器人ID]             # 可选，写了则必须包含所在目录的 ID

* ``on_event(ctx: dict) -> None`` 是同步函数，在后台线程池执行；
  单个能力包抛异常只记日志，绝不影响回复主链路；
* emit 时按 ``ctx["bot_id"]`` 精确匹配，别的机器人不会触发；
* 删掉能力包目录 = 能力消失，平台核心不需要再改任何文件。

这一层只认识「机器人 ID / 事件名 / 入口文件」，不认识任何具体能力，
也不往 ctx 里塞业务字段 —— ctx 是平台通用上下文的一个只读快照。
"""
from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from app import paths
from app.core.logging import logger

BOTS_DIRNAME = "bots"
MANIFEST_NAME = "manifest.yaml"
DEFAULT_EVENT = "bot.replied"
DEFAULT_ENTRY = "handler.py"
DEFAULT_CALLABLE = "on_event"
_VALID_BOT_ID = re.compile(r"^[\w.-]{1,64}$", re.UNICODE)


def reply_context(*, bot: dict | None, chat_name: str, chat_type: str,
                  sender: str, parts: list, content: str, reply: str,
                  fixed: bool, decision: dict | None, route: dict | None) -> dict:
    """把一次成功回复组装成通用上下文快照（供所有能力包共用）。"""
    bot = bot or {}
    bot_id = str(bot.get("id") or "")
    bot_name = str(bot.get("name") or "")
    parts = [dict(p) for p in (parts or []) if isinstance(p, dict)]
    senders: list[str] = []
    for p in parts:
        s = str(p.get("sender") or "").strip()
        if s and s not in senders:
            senders.append(s)
    if not senders and str(sender or "").strip():
        senders = [str(sender).strip()]
    blob = "\x1f".join([
        bot_id, str(chat_name or ""), "\x1e".join(senders),
        str(content or ""), str(reply or ""),
    ])
    return {
        "event": DEFAULT_EVENT,
        "bot_id": bot_id,
        "bot_name": bot_name,
        "chat_name": str(chat_name or ""),
        "chat_type": str(chat_type or ""),
        "sender": str(sender or ""),
        "senders": senders,
        "parts": parts,
        "content": str(content or ""),
        "reply": str(reply or ""),
        "fixed": bool(fixed),
        "decision": dict(decision or {}),
        "route": dict(route or {}),
        "ts": time.time(),
        "event_key": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32],
    }


class Capabilities:
    """按机器人 ID 发现并分发能力包。root 默认是 <包根>/bots。"""

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else (paths.ROOT / BOTS_DIRNAME)
        self._lock = threading.RLock()
        self._loaded = False
        self._caps: list[dict] = []
        self._errors: list[str] = []
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bot-cap")

    # ---------- 发现 ----------
    def _load_one(self, mf: Path) -> dict | None:
        cap_dir = mf.parent
        bot_id = cap_dir.parent.name
        if not _VALID_BOT_ID.match(bot_id):
            raise ValueError(f"机器人目录名不合法：{bot_id}")
        meta = yaml.safe_load(mf.read_text(encoding="utf-8")) or {}
        if not isinstance(meta, dict):
            raise ValueError("manifest 顶层必须是映射")
        if not meta.get("enabled", True):
            return None
        declared = meta.get("bots")
        if declared:
            ids = ([str(x) for x in declared] if isinstance(declared, (list, tuple, set))
                   else [str(declared)])
            if bot_id not in ids:
                raise ValueError(f"manifest.bots 不含所在目录的机器人 ID：{bot_id}")
        event = str(meta.get("event") or DEFAULT_EVENT).strip()
        entry = cap_dir / str(meta.get("entry") or DEFAULT_ENTRY)
        fn_name = str(meta.get("callable") or DEFAULT_CALLABLE)
        if not entry.is_file():
            raise FileNotFoundError(f"入口文件不存在：{entry.name}")
        mod_name = f"_botcap_{bot_id}_{cap_dir.name}_{uuid.uuid4().hex[:8]}"
        spec = importlib.util.spec_from_file_location(mod_name, entry)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载入口文件：{entry}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            raise AttributeError(f"入口缺少可调用对象 {fn_name}")
        return {
            "bot_id": bot_id,
            "name": str(meta.get("name") or cap_dir.name),
            "event": event,
            "dir": cap_dir,
            "fn": fn,
        }

    def _ensure_loaded(self):
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            if not self.root.is_dir():
                return
            for mf in sorted(self.root.glob(f"*/*/{MANIFEST_NAME}")):
                try:
                    cap = self._load_one(mf)
                    if cap:
                        self._caps.append(cap)
                        logger.info(
                            f"能力包已加载：{cap['bot_id']}/{cap['name']} "
                            f"(event={cap['event']})")
                except Exception as e:  # noqa: BLE001 - 单个包坏掉不影响其它包
                    msg = f"{mf.parent.parent.name}/{mf.parent.name}: {type(e).__name__}: {e}"
                    self._errors.append(msg)
                    logger.warning(f"能力包加载失败：{msg}")

    def describe(self) -> dict:
        """已加载能力快照（诊断用；不触发任何业务动作）。"""
        self._ensure_loaded()
        with self._lock:
            return {
                "root": str(self.root),
                "loaded": self._loaded,
                "capabilities": [
                    {"bot_id": c["bot_id"], "name": c["name"],
                     "event": c["event"], "dir": str(c["dir"])}
                    for c in self._caps
                ],
                "errors": list(self._errors),
            }

    # ---------- 分发 ----------
    @staticmethod
    def _invoke(cap: dict, ctx: dict):
        payload = dict(ctx)
        payload["capability_root"] = str(cap["dir"])
        try:
            cap["fn"](payload)
        except Exception as e:  # noqa: BLE001 - 能力包绝不拖垮回复链路
            logger.warning(
                f"能力包执行失败 {cap['bot_id']}/{cap['name']}: "
                f"{type(e).__name__}: {e}")

    def emit(self, event: str, ctx: dict, *, wait: bool = False) -> int:
        """把事件交给该机器人订阅的能力包。

        默认后台异步执行并立即返回；``wait=True`` 仅供测试/离线诊断同步等待。
        返回值是实际分发的能力包数量。
        """
        self._ensure_loaded()
        bot_id = str((ctx or {}).get("bot_id") or "")
        with self._lock:
            hits = [c for c in self._caps
                    if c["event"] == event and c["bot_id"] == bot_id]
        if not hits:
            return 0
        futures = [self._pool.submit(self._invoke, c, dict(ctx)) for c in hits]
        if wait:
            for f in futures:
                f.result()
        return len(futures)


_instance: Capabilities | None = None
_instance_lock = threading.Lock()


def get_capabilities() -> Capabilities:
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = Capabilities()
    return _instance


def reset_capabilities():
    """清空单例（测试 / 配置热更新用）。"""
    global _instance
    with _instance_lock:
        _instance = None


def emit_replied(**kw) -> int:
    """平台核心唯一需要调用的接口：一次回复产出的事件通知。"""
    return get_capabilities().emit(DEFAULT_EVENT, reply_context(**kw))
