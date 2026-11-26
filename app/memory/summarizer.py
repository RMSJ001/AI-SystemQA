"""Memory System · 记忆总结器（保留 127.0.0.1:5000 旧平台逻辑）。

旧平台 summarize_chat_logs() 的完整链路：
  1. 读临时日志全部行 -> full_logs
  2. summary_prompt  「请以{人格}的视角，用中文总结与{用户}的对话…（直接回复一段话）」
  3. 清洗 **重要度** / **摘要** / ## 记忆片段 [时间] 等残留
  4. importance_prompt「为以下记忆的重要性评分（1-5，直接回复数字）」
  5. re.search(r'[1-5]') 提取，解析失败默认 3
  6. 写入核心记忆（本平台改为 vault 笔记）

差异仅两点：存储介质换成 Obsidian；辅助模型分支按你的决策「不要」去掉，统一走当前 Chat 模型。
"""
from __future__ import annotations

import re

from app.core.logging import logger
from app.models.client import client
from app.models.registry import registry

SUMMARY_PROMPT = "请以{persona}的视角，用中文总结与{user}的对话，提取重要信息总结为一段话作为记忆片段（直接回复一段话）：\n{logs}"
IMPORTANCE_PROMPT = "为以下记忆的重要性评分（1-5，直接回复数字）：\n{summary}"
CLEAN_RE = re.compile(
    r"\*{0,2}(重要度|摘要)\*{0,2}[\s:]*\d*[\.]?\d*[\s\\]*|"
    r"## 记忆片段 \[\d{4}-\d{2}-\d{2}( [A-Za-z]+)? \d{2}:\d{2}(:\d{2})?\]",
    flags=re.MULTILINE,
)


def format_memories_for_prompt(memories: list) -> str:
    """旧平台 format_json_memories_for_prompt() 原样格式（配合 top-k 使用）。"""
    return "".join(
        f"## 记忆片段 [{m.get('created', '')}]\n"
        f"**重要度**: {m.get('importance', 3)}\n"
        f"**摘要**: {m.get('summary', '')}\n\n"
        for m in memories
    )


def _is_mock(provider: str = None) -> bool:
    p = registry.providers.get(provider or registry.active) or {}
    return p.get("type") == "mock"


async def summarize_logs(user: str, persona: str, logs: list, provider: str = None) -> dict:
    """把临时记忆流水压缩成一条核心记忆：{summary, importance}。"""
    full_logs = "\n".join(logs)
    if _is_mock(provider):
        # 离线兜底：无密钥时仍可验证整条链路（与模型客户端 mock 一致）
        summary = f"与 {user} 的对话要点（{len(logs)} 条流水）：" + "；".join(
            re.sub(r"^\S+ \| \[[^\]]+\] ", "", x)[:40] for x in logs[:5]
        )
        return {"summary": summary, "importance": 3, "llm": False}

    summary_prompt = SUMMARY_PROMPT.format(persona=persona, user=user, logs=full_logs)
    summary = await client.chat([{"role": "user", "content": summary_prompt}], provider=provider)
    summary = CLEAN_RE.sub("", str(summary)).strip()

    importance_prompt = IMPORTANCE_PROMPT.format(summary=summary)
    resp = await client.chat([{"role": "user", "content": importance_prompt}], provider=provider)
    m = re.search(r"[1-5]", str(resp))
    if m:
        importance = min(max(int(m.group()), 1), 5)
    else:
        importance = 3
        logger.warning(f"重要度评分解析失败，使用默认值 3。原始响应：{str(resp)[:120]}")
    return {"summary": summary, "importance": importance, "llm": True}
