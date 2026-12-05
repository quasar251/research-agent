"""FastAPI 应用工厂 + CORS + 路由挂载。

HTTP 层只做三件事：接请求、转发给阶段编排层、把结果按前端契约吐出去。
真正的研究能力与阶段编排在 backend 包内：
  backend/stages/    四级流水线 + HITL + SSE 事件
  backend/storage/   会话状态（SQLite）

CORS allow_origins=["*"]，前端 Vite 5173 可直接跨域调用。

生产形态：若存在前端构建产物 `dist/`，同一进程顺带托管前端，并为 History
路由（/report/:id 等）提供 SPA fallback；`/api/*` 优先于 fallback，不会被打断。
"""
import os

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..config.settings import LEGACY_REPORT_PATHS, REPORT_STORE_PATH
from ..storage.runs import get_store, init_store
from .routes import router as rest_router
from .sse import kick_background, router as sse_router

# backend/api/app.py → 项目根
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DIST_DIR = os.path.join(_ROOT, "dist")


def _mount_spa(app: FastAPI) -> None:
    """托管前端构建产物 + History 路由 fallback（无 dist 时静默跳过）。"""
    index_html = os.path.join(_DIST_DIR, "index.html")
    if not os.path.isfile(index_html):
        return
    assets_dir = os.path.join(_DIST_DIR, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str):
        # /api/* 与 SSE 已由上方路由处理；走到这里说明该接口不存在，直接 404，避免被 index.html 掩盖
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        # 归一化后再判断，避免 ../ 之类路径穿越读到 dist 之外的文件
        target = os.path.realpath(os.path.join(_DIST_DIR, full_path)) if full_path else ""
        inside_dist = target.startswith(os.path.realpath(_DIST_DIR) + os.sep)
        if full_path and inside_dist and os.path.isfile(target):
            return FileResponse(target)
        # 其余路径一律交给前端路由（/report/:id、/research/:id …）
        return FileResponse(index_html)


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

    # 挂载路由：正式前缀 /api/v1（无前缀旧路径已随阶段 3 移除）
    app.include_router(rest_router, prefix="/api/v1")
    app.include_router(sse_router, prefix="/api/v1")

    @app.on_event("startup")
    async def _resume_interrupted_runs() -> None:
        # 服务重启后把中断的会话接续跑完：状态已持久化，worker 可从中断阶段继续，
        # 避免「重新访问调研页面却永远停在同一阶段」。
        for run in get_store().list(100):
            if run.get("status") in ("running", "pending"):
                kick_background(str(run.get("run_id") or ""))

    # 生产：同进程托管前端（开发期走 Vite 5173，不依赖此处）
    _mount_spa(app)

    return app