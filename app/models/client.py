"""Chat 模型配置 · LLM 客户端：OpenAI 兼容接口 + 离线 mock 兜底。"""
import asyncio

import httpx
from app.core.logging import logger
from app.models import usage
from app.models.registry import registry


class ModelClient:
    def __init__(self, registry_instance=None):
        self.registry = registry_instance or registry

    async def chat(self, messages: list, provider: str = None) -> str:
        prov = self.registry.providers.get(provider or self.registry.active)
        if not prov:
            raise ValueError("没有可用的模型供应商")

        # 离线兜底：无需密钥即可跑通主链路（不消耗 token，也不计入用量统计）
        if prov.get("type") == "mock":
            last = messages[-1]["content"] if messages else ""
            return f"[mock:{prov.get('model')}] 收到：{last}"

        # OpenAI 兼容接口
        url = prov["base_url"].rstrip("/") + "/chat/completions"
        payload = {
            "model": prov.get("model"),
            "messages": messages,
            **prov.get("params", {}),
        }
        headers = {"Content-Type": "application/json"}
        ak = prov.get("api_key")
        # 未设置的 env 占位符（形如 ${NAME}）视为未配置，跳过鉴权头，避免发送非法 Bearer
        if ak and not str(ak).startswith("${"):
            headers["Authorization"] = f"Bearer {ak}"

        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(url, json=payload, headers=headers)
            r.raise_for_status()
            data = r.json()
        text = data["choices"][0]["message"]["content"]

        await self._record_usage(prov, provider, messages, text, data.get("usage") or {})
        return text

    async def _record_usage(self, prov: dict, provider: str, messages: list,
                            reply: str, u: dict):
        """记一笔 token 用量；接口没给 usage 时按字数估算并标记 estimated。"""
        pt, ct = u.get("prompt_tokens"), u.get("completion_tokens")
        estimated = pt is None or ct is None
        if pt is None:
            pt = usage.estimate_tokens("".join(
                str(m.get("content") or "") for m in (messages or [])))
        if ct is None:
            ct = usage.estimate_tokens(reply)
        try:
            await asyncio.to_thread(usage.record, prov.get("name") or provider or "",
                                    prov.get("model") or "", pt, ct, estimated)
        except Exception as e:  # noqa: BLE001
            # 统计失败绝不能影响对话本身
            logger.warning(f"token 用量记录失败：{e}")


client = ModelClient()
