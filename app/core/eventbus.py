"""极简事件总线：支持同步/异步订阅者。"""
import asyncio
from typing import Callable, Dict, List


class EventBus:
    def __init__(self):
        self._subs: Dict[str, List[Callable]] = {}

    def subscribe(self, event: str, fn: Callable):
        self._subs.setdefault(event, []).append(fn)

    async def publish(self, event: str, *args, **kwargs):
        for fn in self._subs.get(event, []):
            result = fn(*args, **kwargs)
            if asyncio.iscoroutine(result):
                await result


bus = EventBus()
