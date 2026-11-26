"""Chat Bot · 适配器接口：各消息平台接入需实现 send / receive。"""
from abc import ABC, abstractmethod


class Adapter(ABC):
    name = "base"

    @abstractmethod
    async def send(self, text: str):
        ...

    @abstractmethod
    async def receive(self, handler):
        # handler(message: str) -> str  处理入站消息并返回回复
        ...
