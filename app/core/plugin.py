"""插件注册机制：用装饰器把各块的可插拔实现登记到注册表。"""
_registry: dict = {}


def register(kind: str, name: str):
    def deco(cls):
        _registry.setdefault(kind, {})[name] = cls
        return cls
    return deco


def get(kind: str, name: str):
    return _registry.get(kind, {}).get(name)


def all_of(kind: str) -> dict:
    return _registry.get(kind, {})
