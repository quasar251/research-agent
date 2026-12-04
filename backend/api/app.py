"""FastAPI 应用工厂 + CORS + 路由挂载。

HTTP 层只做三件事：接请求、转发给阶段编排层、把结果按前端契约吐出去。
真正的研究能力与阶段编排在 researcher 包内：
  backend/stages/    四级流水线 + HITL + SSE 事件
  backend/storage/   会话状态（SQLite）

CORS allow_origins=["*"]，前端 Vite 5173 可直接跨域调用。
"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..config.settings import LEGACY_REPORT_PATHS, REPORT_STORE_PATH
from ..storage.runs import init_store
from .routes import router as rest_router
from .sse import router as sse_router


def create_app() -> FastAPI:
    # 初始化 run 存储（SQLite；首次启动会自动导入旧版 JSON 记录）
    init_store(REPORT_STORE_PATH, legacy_paths=LEGACY_REPORT_PATHS)

    app = FastAPI(title="research-agent", version="0.1.0")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 挂载路由（同时挂无前缀和 /v1 前缀，兼容前端）
    app.include_router(rest_router)
    app.include_router(sse_router)
    app.include_router(rest_router, prefix="/v1")
    app.include_router(sse_router, prefix="/v1")

    return app
