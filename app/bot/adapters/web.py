"""Chat Bot · Web 适配器：进程内适配器，供总控台 API / 冒烟测试使用。"""
from app.bot.adapters.base import Adapter


class WebAdapter(Adapter):
    name = "web"

    def __init__(self):
        self._handler = None

    async def send(self, text: str):
        # 骨架阶段：直接回传，由前端/控制台展示
        return text

    async def receive(self, handler):
        self._handler = handler

    async def push(self, message: str):
        if self._handler:
            return await self._handler(message)
        return None
