"""FastAPI 应用工厂 + CORS + 路由挂载。

对齐旧后端的挂载方式：rest_router 与 sse_router 同时挂无前缀和 /v1 前缀。
CORS allow_origins=["*"]，前端 Vite 5173 可直接跨域调用。
"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import LEGACY_REPORT_PATHS, REPORT_STORE_PATH
from .store.runs import init_store
from .api.routes import router as rest_router
from .api.sse import router as sse_router


def create_app() -> FastAPI:
    # 初始化 run 存储（SQLite；首次启动会自动导入旧版 JSON 记录）
    init_store(REPORT_STORE_PATH, legacy_paths=LEGACY_REPORT_PATHS)

    app = FastAPI(title="research-agent adapter", version="0.1.0")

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
