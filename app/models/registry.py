"""Chat 模型配置 · 模型注册表：多供应商、运行时热切换。"""
from app.core.config import get_config
from app.core.logging import logger


class ModelRegistry:
    def __init__(self):
        self.providers: dict = {}
        self.active: str = None
        self.load()

    def load(self):
        m = get_config().get("models", {})
        self.active = m.get("active")
        self.providers = {p["name"]: p for p in m.get("providers", [])}
        logger.info(f"模型注册表已加载：{list(self.providers.keys())}，当前激活={self.active}")

    def get_active(self) -> dict:
        return self.providers.get(self.active)

    def set_active(self, name: str) -> dict:
        if name not in self.providers:
            raise ValueError(f"未知模型供应商：{name}")
        self.active = name
        logger.info(f"已切换模型供应商 -> {name}")
        return self.get_active()

    def list(self):
        return list(self.providers.keys())


registry = ModelRegistry()
