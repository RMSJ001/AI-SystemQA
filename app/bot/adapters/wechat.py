"""Chat Bot · 微信适配器（占位）：演示如何接入旧 wechatbot-new-offline。

旧系统位于 E:/Tools/wechatbot-new-offline/...，是单体程序。
重构后只需在此实现 send/receive，把消息桥接到 ChatEngine，
即可保留原有微信能力而无需改动引擎与记忆/模型逻辑。
"""
from app.bot.adapters.base import Adapter


class WeChatAdapter(Adapter):
    name = "wechat"

    async def send(self, text: str):
        raise NotImplementedError("wechat 适配器：在此桥接 wechatbot-new-offline")

    async def receive(self, handler):
        raise NotImplementedError("wechat 适配器：在此桥接 wechatbot-new-offline")
