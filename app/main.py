"""3B AI 系统 · 入口。"""
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import paths
from app.console.app import router as console_router
from app.core.config import load_config
from app.core.eventbus import bus
from app.core.logging import logger
from app.memory.manager import get_manager
from app.version import info as version_info


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("3B AI System 启动")
    # 旧平台逻辑：60 秒轮询临时记忆，达到 30 行则压缩进核心记忆
    mgr = get_manager()
    mgr.start()
    yield
    mgr.stop()
    logger.info("3B AI System 关闭")


def create_app() -> FastAPI:
    load_config()
    app = FastAPI(title="3B AI System", lifespan=lifespan)
    app.include_router(console_router)

    # 事件订阅：所有对话事件记录日志（可扩展为入库/推送）
    bus.subscribe("message", lambda **kw: logger.info(
        f"[event] session={kw.get('session_id')} user={kw.get('message')}"))

    @app.get("/health")
    async def health():
        v = version_info()
        return {"status": "ok", "version": v["version"], "build": v["build"],
                "channel": v["channel"]}

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    # 3B_HOST / 3B_PORT 覆盖：离线包做并行验证、或换端口部署时不必改 yaml
    host = paths.overlay("3B_HOST", cfg["app"]["host"])
    port = int(paths.overlay("3B_PORT", str(cfg["app"]["port"])))
    uvicorn.run(app, host=host, port=port)
