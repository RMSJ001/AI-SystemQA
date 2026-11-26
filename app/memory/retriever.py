"""Memory System · 检索：核心记忆 top-k 注入（真源 = Obsidian vault）。

骨架阶段这里是「取近期长期记忆全量拼接」；接入 Obsidian 唯一真源后，
改为按相关性取 top-k，解决旧平台「vault 越大 token 越炸 + 无关记忆干扰」的缺陷。
扩展点保留：core_memory.retrieve() 内可替换成 embedding / 向量缓存，真源不变。
"""
from app.memory.manager import get_manager


class Retriever:
    def __init__(self, store=None, manager_instance=None):
        self.store = store  # 兼容保留（短期上下文 / 会话状态）
        self.manager = manager_instance or get_manager()

    def retrieve(self, session_id: str, query: str, k: int = 5, *, bot=None) -> list:
        return self.manager.retrieve(session_id, query, k=k, bot=bot)
