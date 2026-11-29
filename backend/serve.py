"""启动入口：uvicorn 启动适配层，端口 8000。

启动命令：
  python backend/serve.py

无 API key 时 Researcher 会报错；阶段 1（大纲）不消耗 API 可正常运行，
阶段 2（完整研究）需要 OPENAI_API_KEY / TAVILY_API_KEY。
"""
import os
import sys

# 把 backend/ 加入 sys.path，使 app.* 可导入
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import uvicorn  # noqa: E402

from app.main import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
