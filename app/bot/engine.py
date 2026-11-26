"""Chat Bot · 对话编排引擎：核心记忆 top-k 检索 -> 调模型 -> 临时记忆 -> 发事件。

与旧平台（127.0.0.1:5000）对齐的记忆生命周期见 app/memory/manager.py：
  - 长期真源：Obsidian（核心记忆笔记），不再写本地 SQLite
  - 短期上下文：内存窗口（多轮对话）
  - 临时记忆：本地流水，30 行 / 60 秒 / 「/总结」触发压缩进 vault
  - 注入：top-k 相关性检索（唯一改动点，旧平台为全量拼接）
"""
import re

from app.core.eventbus import bus
from app.core.logging import logger
from app.memory.manager import get_manager
from app.memory.retriever import Retriever
from app.memory.store import MemoryStore
from app.models.client import client
from app.models.registry import registry

SUMMARY_COMMANDS = {"/总结", "/ms", "/memory-summary"}


class ChatEngine:
    def __init__(self, store=None, retriever=None, client_instance=None, manager_instance=None):
        self.store = store or MemoryStore()
        self.manager = manager_instance or get_manager()
        self.retriever = retriever or Retriever(self.store, manager_instance=self.manager)
        self.client = client_instance or client

    async def chat(self, session_id: str, message: str, provider: str = None,
                   *, bot=None) -> str:
        """bot = 机器人 ID；传了则记忆读写落到该机器人自己的目录（v0.9）。"""
        msg = (message or "").strip()

        # 旧平台命令：/总结 —— 立即把临时记忆压缩成核心记忆（跳过条数检查）
        if msg in SUMMARY_COMMANDS:
            result = await self.manager.summarize(session_id, force=True,
                                                  provider=provider, bot=bot)
            if result.get("ok"):
                reply = (f"记忆总结完成：{result['lines']} 条流水 → 1 条核心记忆"
                         f"（重要度 {result['importance']}），已写入 Obsidian。")
            else:
                reply = f"记忆总结未完成：{result.get('reason')}"
            await bus.publish("message", session_id=session_id, message=msg, reply=reply)
            return reply

        # 1. 检索核心记忆 top-k（替代旧平台全量注入）
        context = self.retriever.retrieve(session_id, msg, k=self.manager.top_k, bot=bot)
        # 2. 组装消息（长期上下文 + 本次短期历史 + 当前输入）
        history = self.store.get_short(session_id)
        messages = list(context) + list(history) + [{"role": "user", "content": msg}]
        # 3. 调用模型
        reply = await self.client.chat(messages, provider=provider)
        # 3.5 迁移自旧平台「Chat 模型配置」：强制移除括号当中的内容
        if self._remove_parentheses(provider):
            reply = re.sub(r"[（(][^）)]*[）)]", "", reply)
        # 4. 持久化：短期上下文留内存；长期不再写 SQLite，改走临时记忆流水
        self.store.add_short(session_id, "user", msg)
        self.store.add_short(session_id, "assistant", reply)
        await self.manager.on_message(session_id, "user", msg, bot=bot)
        await self.manager.on_message(session_id, "assistant", reply, bot=bot)
        # 5. 广播事件
        await bus.publish("message", session_id=session_id, message=msg, reply=reply)
        logger.info(f"会话 {session_id} 完成一轮对话")
        return reply

    @staticmethod
    def _remove_parentheses(provider: str = None) -> bool:
        """读取当前/指定供应商的 remove_parentheses 开关（迁移自旧平台全局开关）。"""
        p = registry.providers.get(provider or registry.active)
        return bool(p.get("remove_parentheses")) if p else False
