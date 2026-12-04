"""进程级配置：加载 .env，桥接旧后端配置到 researcher 核心库期望的环境变量。

旧后端 .env 变量：
  API_KEY（DeepSeek key）+ BASE_URL（deepseek anthropic 端点）
  EMBEDDING_PROVIDER=siliconflow + EMBEDDING_API_KEY + EMBEDDING_BASE_URL + EMBEDDING_MODEL

researcher 核心库期望：
  DEEPSEEK_API_KEY（deepseek LLM，OpenAI 兼容端点）
  FAST_LLM / SMART_LLM / STRATEGIC_LLM（"provider:model" 格式）
  EMBEDDING（"provider:model" 格式，custom 走 OPENAI_API_KEY + OPENAI_BASE_URL）

这里做幂等桥接：仅在 researcher 变量未显式设置时，从旧变量映射。
"""
import os

from dotenv import load_dotenv

load_dotenv()


def _bridge_env() -> None:
    """把旧后端配置映射到 researcher 核心库期望的环境变量（幂等，不覆盖已有值）。"""
    # DeepSeek LLM：API_KEY → DEEPSEEK_API_KEY
    if os.getenv("API_KEY") and not os.getenv("DEEPSEEK_API_KEY"):
        os.environ["DEEPSEEK_API_KEY"] = os.getenv("API_KEY", "")

    # custom embedding（siliconflow，OpenAI 兼容）：EMBEDDING_* → OPENAI_*
    if os.getenv("EMBEDDING_API_KEY") and not os.getenv("OPENAI_API_KEY"):
        os.environ["OPENAI_API_KEY"] = os.getenv("EMBEDDING_API_KEY", "")
    if os.getenv("EMBEDDING_BASE_URL") and not os.getenv("OPENAI_BASE_URL"):
        os.environ["OPENAI_BASE_URL"] = os.getenv("EMBEDDING_BASE_URL", "")

    # LLM 选择：默认 deepseek（旧后端即 DeepSeek）
    os.environ.setdefault("FAST_LLM", "deepseek:deepseek-chat")
    os.environ.setdefault("SMART_LLM", "deepseek:deepseek-chat")
    os.environ.setdefault("STRATEGIC_LLM", "deepseek:deepseek-chat")

    # EMBEDDING：custom provider 指向 siliconflow 的 bge-m3
    if not os.getenv("EMBEDDING"):
        emb_model = os.getenv("EMBEDDING_MODEL", "BAAI/bge-m3")
        os.environ["EMBEDDING"] = f"custom:{emb_model}"

    # 旧 .env 的 EMBEDDING_PROVIDER（siliconflow）是 researcher 的 deprecated 变量，
    # 且 siliconflow 不在其支持列表，会触发 "Embedding provider not found"。
    # 删除它，让 researcher 走 EMBEDDING 路径。
    os.environ.pop("EMBEDDING_PROVIDER", None)

    # 加速配置：gpt-researcher 默认做递归子任务研究 + 逐 URL 全文抓取，比旧后端重。
    # 调低研究深度以提速（可用 .env 显式覆盖）。
    os.environ.setdefault("MAX_SUBTOPICS", "2")       # 子任务数（默认3）
    os.environ.setdefault("MAX_ITERATIONS", "2")      # 搜索查询轮数（默认3）
    os.environ.setdefault("MAX_SEARCH_RESULTS_PER_QUERY", "4")  # 每查询抓取结果数（默认5）
    os.environ.setdefault("LANGUAGE", "chinese")      # 报告语言


_bridge_env()

# 前端 model 参数 → researcher 的 LLM 选择
MODEL_MAP = {
    "flash": os.getenv("FAST_LLM", "deepseek:deepseek-chat"),
    "pro": os.getenv("SMART_LLM", "deepseek:deepseek-chat"),
}

# 会话存储路径（SQLite 单文件）
REPORT_STORE_PATH = os.getenv("REPORT_STORE_PATH", "data/research.db")

# 旧版 JSON 存储：仅作为一次性迁移源（导入后不再使用，文件保留作备份）
LEGACY_REPORT_PATHS = [
    p for p in (os.getenv("LEGACY_REPORT_JSON"), "data/reports.json") if p
]

# 输出目录（researcher 写日志/产物）
OUTPUTS_DIR = os.getenv("OUTPUTS_DIR", "outputs")

# 美元 → 人民币汇率（researcher 内部按 USD 计价，前端按 ¥ 展示）
USD_TO_CNY = float(os.getenv("USD_TO_CNY", "7.2"))
