"""版本信息 · 单一真源 version.json（开发期）+ build.json（打包期注入）。

其它模块一律通过 `from app.version import info, __version__` 取版本，
禁止在代码里再写一份版本字面量。升级 / 回滚 / 多机一致性校验都基于这里。
"""
from __future__ import annotations

import json

from app import paths

_FALLBACK = {
    "version": "0.0.0-dev",
    "codename": "source-tree",
    "config_schema": 0,
    "data_schema": 0,
    "min_upgrade_from": "0.0.0",
    "runtime": {},
    "protected_paths": [],
    "replaced_on_upgrade": [],
}


def _read(name: str) -> dict:
    p = paths.ROOT / name
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 - 源码树缺文件属正常，用内置兜底
        return {}


def _vtuple(v: str) -> tuple:
    """把 1.2.0 / 1.2.0-rc1 转成可比较元组；非法段按 0 处理。"""
    out = []
    for part in str(v or "").split(".")[:4]:
        num = ""
        for ch in part:
            if not ch.isdigit():
                break
            num += ch
        out.append(int(num) if num else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out[:4])


def info() -> dict:
    """合并后的完整版本信息，可直接 JSON 序列化给 /api/version。"""
    v = {**_FALLBACK, **_read("version.json")}
    b = _read("build.json")
    return {
        "version": v.get("version", _FALLBACK["version"]),
        "codename": v.get("codename", ""),
        "build": b.get("build", "source"),
        "built_at": b.get("built_at", ""),
        "built_on": b.get("built_on", ""),
        "channel": "release" if b else "source-tree",
        "config_schema": v.get("config_schema", 0),
        "data_schema": v.get("data_schema", 0),
        "min_upgrade_from": v.get("min_upgrade_from", "0.0.0"),
        "runtime": v.get("runtime", {}),
        "protected_paths": v.get("protected_paths", []),
        "replaced_on_upgrade": v.get("replaced_on_upgrade", []),
        "summary": v.get("summary", ""),
        "paths": paths.describe(),
    }


def compatibility(current_version: str) -> dict:
    """判断能否从 current_version 升到本版本（供 3bctl upgrade 调用）。"""
    me = info()
    ok = _vtuple(current_version) >= _vtuple(me["min_upgrade_from"])
    return {
        "ok": ok,
        "current": current_version,
        "target": me["version"],
        "min_upgrade_from": me["min_upgrade_from"],
        "reason": "" if ok else (
            f"当前版本 {current_version} 低于最低可升级版本 "
            f"{me['min_upgrade_from']}，请先做数据迁移或全新安装"),
    }


__version__ = _read("version.json").get("version", _FALLBACK["version"])
