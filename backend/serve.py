"""启动入口：uvicorn 启动 FastAPI 应用，端口 8000。

启动命令：
  python backend/serve.py
  uv run python -m backend.serve

无 API key 时 Researcher 会报错；阶段 1（大纲）不消耗 API 可正常运行，
阶段 2（完整研究）需要 OPENAI_API_KEY / TAVILY_API_KEY。
"""
import os
import sys

# 让 `backend.*` 可导入（支持 `python backend/serve.py` 直接运行）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uvicorn  # noqa: E402

from backend.api.app import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
