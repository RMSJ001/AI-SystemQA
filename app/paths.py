"""路径与运行时解析 · 离线可移植层（v1.2.0）。

目标：同一份代码，既能在开发机（配置里写 E:/... 绝对路径）照常跑，
也能把整个目录拷到 VM / 其它电脑 / 任意盘符后直接跑，不依赖 WorkBuddy、
不依赖系统 Python、不依赖启动时的当前工作目录。

约定
----
* 配置里的**相对路径**一律相对「包根目录 ROOT」解析（不是 cwd）；
* 配置里的**绝对路径**原样使用 —— 这样开发机旧的 settings.yaml 不用改；
* 任何路径都可用 `3B_*` 环境变量临时覆盖，方便 VM 上换挂载点而不改 yaml。

环境变量
--------
3B_ROOT              包根目录（默认 = 本文件所在包的上一级）
3B_ADAPTER_WORKDIR   适配器工作目录（内含 python.exe 与 wxbot.py）
3B_ADAPTER_PYTHON    适配器解释器
3B_VAULT_PATH        Obsidian vault 目录
3B_OBSIDIAN_ENDPOINT Obsidian MCP 端点
3B_TEMP_DIR          临时记忆本地回退目录
3B_ENDPOINT          控制台地址（adapter 回连用）
3B_HOST / 3B_PORT    控制台监听地址 / 端口（覆盖 settings.yaml）
"""
from __future__ import annotations

import os
from pathlib import Path


def _detect_root() -> Path:
    v = os.environ.get("3B_ROOT", "").strip()
    if v:
        return Path(v.replace("\\", "/")).resolve()
    return Path(__file__).resolve().parents[1]


ROOT: Path = _detect_root()


def overlay(env: str, default: str = "") -> str:
    """取环境变量值；未设置或空白时回退 default。"""
    v = os.environ.get(env, "").strip()
    return v if v else default


def resolve(value, *, env: str = "") -> Path:
    """把配置路径解析为绝对路径。

    优先级：env 指定的环境变量 > value 本身；两者都空则返回 ROOT。
    绝对路径原样返回，相对路径基于 ROOT。
    """
    raw = (overlay(env, "") if env else "") or str(value or "").strip()
    if not raw:
        return ROOT
    p = Path(raw.replace("\\", "/"))
    return p if p.is_absolute() else (ROOT / p).resolve()


def resolve_optional(value, *, env: str = "") -> str:
    """同 resolve，但空值返回空串（用于「未配置」有语义的字段，如 vault_path）。"""
    raw = (overlay(env, "") if env else "") or str(value or "").strip()
    return str(resolve(raw)) if raw else ""


def has_sep(p: str) -> bool:
    """是否像是一个文件路径（含分隔符或盘符），而不是 PATH 上的命令名。"""
    return ("/" in p) or ("\\" in p) or (":" in p)


def endpoint(default: str = "http://127.0.0.1:8080") -> str:
    """控制台地址（adapter 回连用）。

    优先 3B_ENDPOINT，其次 settings.yaml 的 app.host/app.port，最后 default。
    0.0.0.0 / :: 这类监听通配地址在回连侧换成 127.0.0.1。
    """
    v = overlay("3B_ENDPOINT", "")
    if v:
        return v.rstrip("/")
    try:
        from app.core.config import get_config
        a = (get_config() or {}).get("app") or {}
        # 3B_HOST / 3B_PORT 也要参与回连地址计算：换端口部署时 adapter 不能仍连 8080
        host = overlay("3B_HOST", str(a.get("host") or "")).strip()
        port = overlay("3B_PORT", str(a.get("port") or "")).strip()
        if host and port:
            if host in ("0.0.0.0", "::", "[::]"):
                host = "127.0.0.1"
            return f"http://{host}:{port}"
    except Exception:  # noqa: BLE001 - 配置未加载完时退回默认，不能阻塞启动
        pass
    return default.rstrip("/")


def describe() -> dict:
    """给 /api/version 用的路径快照（不含任何密钥）。"""
    return {
        "root": str(ROOT),
        "cwd": os.getcwd(),
        "portable_root_env": overlay("3B_ROOT", ""),
        "console_python": os.sys.executable,
        "console_python_version": os.sys.version.split()[0],
    }
