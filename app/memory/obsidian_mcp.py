"""Memory System · Obsidian MCP 客户端（唯一真源的传输层）。

设计要点
--------
1. 密钥「不写明文」：运行时按 环境变量 > ${ENV} 占位符 > 插件 data.json
   的顺序解析，绝不把密钥写回 settings.yaml，也不写日志。
2. 仓库身份校验（fail-closed）：两个 vault 的 Local REST API 都配了 27123，
   谁被 Obsidian 打开谁占用端口。写操作前必须确认「当前服务的是目标 vault」，
   否则拒绝写入，避免把记忆写进错误的知识库。
3. 只依赖 httpx，走标准 MCP streamableHttp：initialize -> session -> tools/call。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import httpx

from app import paths
from app.core.config import get_config
from app.core.logging import logger


class ObsidianError(RuntimeError):
    """MCP 调用失败。"""


class VaultMismatch(ObsidianError):
    """当前 MCP 端点服务的不是目标 vault —— 禁止写入（fail-closed）。"""


def _sse_parse(text: str) -> dict:
    """解析 streamableHttp 响应：可能是 SSE(data: ...) 或纯 JSON。"""
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    return json.loads(payload)
                except json.JSONDecodeError:
                    continue
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


def _text_of(result: dict):
    """提取 tools/call 返回里的文本内容。"""
    content = (result.get("result") or {}).get("content") or []
    if content and isinstance(content[0], dict):
        return content[0].get("text", "")
    return ""


def _json_of(result: dict):
    """文本内容多为 JSON 字符串，尝试解析，失败则原样返回。"""
    txt = _text_of(result)
    try:
        return json.loads(txt)
    except (json.JSONDecodeError, TypeError):
        return txt


class ObsidianMCP:
    """Obsidian Local REST API (MCP) 客户端。"""

    def __init__(self, cfg: dict = None):
        c = cfg if cfg is not None else (get_config().get("obsidian") or {})
        ep = paths.overlay("3B_OBSIDIAN_ENDPOINT",
                           c.get("endpoint") or "http://127.0.0.1:27123/mcp/")
        self.endpoint = ep.rstrip("/") + "/"
        self.vault = c.get("vault") or ""
        # 相对路径按包根解析；绝对路径（开发机旧配置）原样使用
        self.vault_path = paths.resolve_optional(c.get("vault_path") or "",
                                                 env="3B_VAULT_PATH")
        self.plugin_data = c.get("plugin_data") or ".obsidian/plugins/obsidian-local-rest-api/data.json"
        self.api_key_env = c.get("api_key_env") or "OBSIDIAN_API_KEY"
        self.memory_root = (c.get("memory_root") or "3B-Memory").strip("/")
        # 3B-Memory 的子目录：Soul / Users（MCP 文档库）
        #                     Permanent memory（MCP 笔记）/ Temporary memory（本地直写）
        self.soul_dir = (c.get("soul_dir") or "Soul").strip("/")
        self.users_dir = (c.get("users_dir") or "Users").strip("/")
        self.permanent_dir = (c.get("permanent_dir") or "Permanent memory").strip("/")
        self.temporary_dir = (c.get("temporary_dir") or "Temporary memory").strip("/")
        # Rule 是 vault 根级目录（WechatBot-KB/Rule），不是 3B-Memory 的子目录
        self.rule_dir = (c.get("rule_dir") or "Rule").strip("/")
        self.soul_root = f"{self.memory_root}/{self.soul_dir}"
        self.users_root = f"{self.memory_root}/{self.users_dir}"
        self.permanent_root = f"{self.memory_root}/{self.permanent_dir}"
        self.temporary_root = f"{self.memory_root}/{self.temporary_dir}"
        self.rule_root = self.rule_dir
        self._session = None
        self._key = None
        self._key_source = ""
        self._timeout = 10

    # ---------- 密钥解析（不写明文） ----------
    def resolve_key(self) -> tuple[str, str]:
        """返回 (key, source)。优先级：环境变量 > ${ENV} 占位 > 插件 data.json。"""
        env_key = os.getenv(self.api_key_env) or os.getenv("OBSIDIAN_API_KEY")
        if env_key:
            return env_key, f"环境变量 {self.api_key_env}"

        raw = get_config().get("obsidian", {}).get("api_key")
        if isinstance(raw, str) and raw.startswith("${") and raw.endswith("}"):
            name = raw[2:-1]
            v = os.getenv(name)
            if v:
                return v, f"环境变量 {name}（settings.yaml 占位符）"

        p = Path(self.vault_path) / self.plugin_data
        try:
            key = (json.loads(p.read_text(encoding="utf-8")) or {}).get("apiKey")
            if key:
                return key, f"插件配置 {p.name}（自动读取，未落盘）"
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取插件密钥失败: {type(e).__name__}: {e}")
        return "", "未配置"

    def key_status(self) -> dict:
        key, source = self.resolve_key()
        return {
            "configured": bool(key),
            "source": source,
            "env_name": self.api_key_env,
            # 绝不返回密钥本身，也不做部分脱敏展示
        }

    # ---------- MCP 会话 ----------
    def _headers(self) -> dict:
        if not self._key:
            self._key, self._key_source = self.resolve_key()
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._key:
            h["Authorization"] = f"Bearer {self._key}"
        if self._session:
            h["Mcp-Session-Id"] = self._session
        return h

    def initialize(self, force: bool = False) -> dict:
        if self._session and not force:
            return {"ok": True, "session": self._session, "reused": True}
        self._key, self._key_source = self.resolve_key()
        if not self._key:
            raise ObsidianError("未找到 Obsidian API Key（环境变量 / 插件配置均未命中）")
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "3b-ai-system", "version": "1.0"},
            },
        }
        t0 = time.time()
        try:
            r = httpx.post(self.endpoint, headers=self._headers(), json=body, timeout=self._timeout)
        except httpx.HTTPError as e:
            self._session = None
            raise ObsidianError(
                f"无法连接 Obsidian MCP {self.endpoint}（{type(e).__name__}: {e}）。"
                f"请在 Obsidian 中打开目标仓库 {self.vault or '(未指定)'}。"
            )
        latency = int((time.time() - t0) * 1000)
        if r.status_code in (401, 403):
            self._session = None
            raise ObsidianError(
                f"HTTP {r.status_code}：API Key 被拒绝。通常是「当前 27123 端口服务的是另一个 vault」，"
                f"请在 Obsidian 中打开目标仓库 {self.vault or '(未指定)'}，或把两个 vault 的插件端口错开。"
            )
        if r.status_code != 200:
            raise ObsidianError(f"initialize 失败 HTTP {r.status_code}: {r.text[:200]}")
        self._session = r.headers.get("mcp-session-id") or r.headers.get("Mcp-Session-Id")
        info = (_sse_parse(r.text).get("result") or {}).get("serverInfo") or {}
        # MCP 要求客户端在 initialize 后发送 initialized 通知
        if self._session:
            try:
                httpx.post(
                    self.endpoint, headers=self._headers(),
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    timeout=self._timeout,
                )
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "session": self._session, "server": info, "latency_ms": latency, "reused": False}

    def _rpc(self, method: str, params: dict, _retry: bool = True) -> dict:
        self.initialize()
        r = httpx.post(
            self.endpoint, headers=self._headers(),
            json={"jsonrpc": "2.0", "id": int(time.time() * 1000) % 100000, "method": method, "params": params},
            timeout=self._timeout,
        )
        # session 过期时强制重连并重试一次
        if r.status_code in (400, 404) and _retry:
            self._session = None
            self.initialize(force=True)
            return self._rpc(method, params, _retry=False)
        if r.status_code in (401, 403):
            raise ObsidianError(f"HTTP {r.status_code}：鉴权失败（端口可能已切换到另一个 vault）")
        if r.status_code != 200:
            raise ObsidianError(f"{method} HTTP {r.status_code}: {r.text[:200]}")
        d = _sse_parse(r.text)
        if d.get("error"):
            raise ObsidianError(f"MCP error: {str(d['error'])[:200]}")
        return d

    def list_tools(self) -> list:
        return (self._rpc("tools/list", {}).get("result") or {}).get("tools") or []

    def call(self, name: str, args: dict | None = None, parse_json: bool = True):
        d = self._rpc("tools/call", {"name": name, "arguments": args or {}})
        res = d.get("result") or {}
        if res.get("isError"):
            raise ObsidianError(f"工具 {name} 返回错误: {str(_text_of(d))[:200]}")
        return _json_of(d) if parse_json else _text_of(d)

    # ---------- 仓库身份校验（fail-closed） ----------
    def _disk_root_entries(self) -> list:
        """本地目标 vault 根目录的可见条目（用于与 MCP 返回比对）。"""
        p = Path(self.vault_path)
        if not p.is_dir():
            return []
        out = []
        for x in sorted(p.iterdir()):
            if x.name.startswith("."):
                continue
            out.append(x.name + "/" if x.is_dir() else x.name)
        # 排除程序自己生成的记忆目录，避免自证循环
        return [x for x in out if x.rstrip("/") != self.memory_root]

    def verify_vault(self) -> dict:
        """确认当前 MCP 端点服务的确实是目标 vault。

        两层校验：
          ① 用目标 vault 的 Key 握手（每个 vault 的 Key 不同，401 即说明端口被别的仓库占用）
          ② vault_list("") 根目录条目与本地磁盘目录比对
        """
        result = {
            "ok": False, "vault": self.vault, "endpoint": self.endpoint,
            "serving_root": [], "disk_root": [], "reason": "",
        }
        result["disk_root"] = self._disk_root_entries()
        try:
            init = self.initialize()
        except ObsidianError as e:
            result["reason"] = str(e)
            return result
        try:
            listing = self.call("vault_list", {"path": ""})
            files = listing.get("files", []) if isinstance(listing, dict) else []
            result["serving_root"] = list(files)
        except ObsidianError as e:
            result["reason"] = f"vault_list 失败: {e}"
            return result
        disk = set(result["disk_root"])
        serving = set(x.rstrip("/") for x in result["serving_root"])
        # 磁盘上有文件但 MCP 一条都匹配不上 -> 判定为别的仓库
        if disk and not (disk & serving):
            result["reason"] = (
                f"端点当前服务的仓库与配置的目标 {self.vault} 不一致"
                f"（服务端根目录 {sorted(serving)}，本地目标 {sorted(disk)}）。"
                f"请在 Obsidian 中打开 {self.vault}，或把两个 vault 的插件端口错开。"
            )
            return result
        result["ok"] = True
        result["reason"] = "仓库身份校验通过"
        result["server"] = init.get("server") or {}
        return result

    def _assert_writable(self):
        v = self.verify_vault()
        if not v["ok"]:
            raise VaultMismatch(v["reason"])
        return v

    # ---------- 读写封装（写操作强制身份校验） ----------
    def vault_list(self, path: str = ""):
        return self.call("vault_list", {"path": path})

    def vault_read(self, path: str, as_text: bool = True):
        """读取笔记。

        Local REST API 的 vault_read 返回 JSON 对象：
        {content: 原始markdown全文, frontmatter: 已解析字典, stat, path, ...}
        as_text=True  -> 返回 content（原始 markdown，供程序解析）
        as_text=False -> 返回完整 dict（含插件解析好的 frontmatter）
        """
        d = self.call("vault_read", {"path": path})
        if isinstance(d, dict):
            return d.get("content", "") if as_text else d
        return (d if isinstance(d, str) else "") if as_text else {"content": d}

    def vault_write(self, path: str, content: str):
        self._assert_writable()
        return self.call("vault_write", {"path": path, "content": content})

    def vault_append(self, path: str, content: str):
        self._assert_writable()
        return self.call("vault_append", {"path": path, "content": content})

    def vault_delete(self, path: str):
        self._assert_writable()
        return self.call("vault_delete", {"path": path})

    def search_simple(self, query: str):
        return self.call("search_simple", {"query": query})

    def search_query(self, jsonlogic: dict):
        return self.call("search_query", {"query": jsonlogic})

    # ---------- 状态汇总（只读，不需 fail-closed） ----------
    def status(self) -> dict:
        out = {
            "checked_at": time.strftime("%H:%M:%S"),
            "endpoint": self.endpoint,
            "vault": self.vault,
            "vault_path": self.vault_path,
            "vault_exists": bool(self.vault_path) and Path(self.vault_path).is_dir(),
            "memory_root": self.memory_root,
            "soul_root": self.soul_root,
            "users_root": self.users_root,
            "permanent_root": self.permanent_root,
            "temporary_root": self.temporary_root,
            "rule_root": self.rule_root,
            "key": self.key_status(),
            "reachable": False, "authenticated": False,
            "tools_count": 0, "identity": None, "latency_ms": None,
            "detail": "",
        }
        t0 = time.time()
        try:
            init = self.initialize()
            out["reachable"] = True
            out["authenticated"] = True
            out["latency_ms"] = init.get("latency_ms") or int((time.time() - t0) * 1000)
            out["server"] = init.get("server") or {}
            out["tools_count"] = len(self.list_tools())
        except ObsidianError as e:
            out["detail"] = str(e)
            out["latency_ms"] = int((time.time() - t0) * 1000)
            return out
        except Exception as e:  # noqa: BLE001
            out["detail"] = f"{type(e).__name__}: {e}"
            return out
        out["identity"] = self.verify_vault()
        return out


# 全局单例（配置变更时可用 ObsidianMCP() 重新构造）
mcp = None


def get_mcp(refresh: bool = False) -> ObsidianMCP:
    global mcp
    if mcp is None or refresh:
        mcp = ObsidianMCP()
    return mcp
