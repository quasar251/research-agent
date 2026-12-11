# tests/ — 后端测试套件

`pyproject.toml` 中 `testpaths = ["tests"]`、`python_files = "test_*.py"`、`asyncio_mode = "auto"`，
全量离线可跑，**不需要真实 API Key**。

---

## 目录约定：按被测子系统归档

子目录名与 `backend/` 下的子包一一对应，找测试时先想“这个模块在 `backend/` 哪里”，再进同名目录。

| 目录 | 覆盖的源码 | 说明 |
| --- | --- | --- |
| `core/` | `backend/agent.py`、`backend/report_spec.py`、包级导入 | Researcher 主体；包导入完整性 |
| `stages/` | `backend/stages/` | 四级流水线、HITL 审批门控、报告审查、来源分级与引用校验 |
| `api/` | `backend/api/` | REST/SSE 协议层；断点续跑与批量删除 |
| `actions/` | `backend/actions/` | 查询拆解、抓取、报告生成、Agent 选择 |
| `skills/` | `backend/skills/` | 检索编排（`ResearchConductor`）、写作、策展、深研、上下文 |
| `retrievers/` | `backend/retrievers/` | 各检索器后端的解析与容错；一个后端一个文件 |
| `scraper/` | `backend/scraper/` | 抓取后端、PDF 处理、抓取工具函数 |
| `context/` | `backend/context/` | 上下文压缩与过滤 |
| `document/` | `backend/document/` | 文档加载器（含 Azure Blob） |
| `storage/` | `backend/storage/` | 会话状态持久化 |
| `config/` | `backend/config/` | 环境变量强制转换、限流器配置 |
| `llm/` | `backend/utils/llm.py`、`backend/llm_provider/` | 调用参数构造、成本估算、用量统计、各家 provider |
| `mcp/` | `backend/mcp/` | MCP 客户端与工具选择 |
| `vector_store/` | `backend/vector_store/` | 向量库写入护栏 |
| `utils/` | `backend/utils/` | URL 安全校验等通用工具 |
| `evals/` | `evals/` | 评估指标与套件 |
| `manual/` | — | 手动冒烟脚本，**不被 pytest 收集**，见下文 |

每个子目录都有空的 `__init__.py`。测试通过 `Path(__file__).resolve().parents[2]` 定位仓库根，
因此新增测试放在二级子目录里即可，不要改成 `parents[1]`。

### 命名

- `test_<被测模块>.py`：一个源文件一个测试文件，例如 `test_quick_search.py` 对应
  `backend/agent.py` 的 quick search 路径。
- 一个文件内按入口方法或行为分段，用注释分隔；同一被测对象的多个行为**不要**再拆成
  `test_xxx_none.py` / `test_xxx_malformed.py` —— 历史上有 20 多个这样碎片化的文件，
  已合并回各自的源文件测试。
- 用例名描述**行为**而非函数名：优先 `test_planning_url_survives_empty_followup_searches`，
  而不是 `test_get_context_2`。
- 能参数化的用 `@pytest.mark.parametrize`（配 `ids=`）压缩同构用例。

---

## 运行

```bash
# 全量（离线；推荐带上网络熔断开关）
GPTR_BLOCK_NETWORK=1 .venv/Scripts/python.exe -m pytest -q

# 单个目录 / 单个文件 / 单个用例
.venv/Scripts/python.exe -m pytest tests/retrievers -q
.venv/Scripts/python.exe -m pytest tests/skills/test_research_conductor.py -q

# 只列出将被收集的用例
.venv/Scripts/python.exe -m pytest --collect-only -q
```

Windows PowerShell 里设置环境变量用 `$env:GPTR_BLOCK_NETWORK = "1"`（仅当前会话生效）。

---

## `conftest.py` 的两张安全网

两个机制都可以用环境变量关掉，但默认应当保留。

### 1. 网络熔断（`GPTR_BLOCK_NETWORK=1`）

除 `127.0.0.1` / `::1` / `localhost` 外的任何 socket 连接都会抛 `NetworkBlocked`。
目的是让“离线”是被证明的、而不是被假设的：悄悄访问真实搜索或 LLM 端点的测试既不稳定又会真扣费，
宁可在 PR 上直接失败。确实需要联网的验证放进 `manual/`。

### 2. 桩隔离（`sys.modules`）

很多测试为了隔离单个源文件，会在导入期往 `sys.modules` 里塞 `bs4`、`requests`、`backend.*` 的
替身模块。这些桩曾经泄漏给同进程后续所有测试，导致“单独跑过、全量跑挂”（或反之），并且和收集顺序有关。

`conftest.py` 在每个测试模块导入前后、每个用例前后快照受控根
（`backend`、`evals`、`requests`、`bs4`、`arxiv`、`fastapi`），随后：
- **只回滚替身**：手搓的 `types.ModuleType` 没有 `__file__`，据此识别假模块并连同其子模块一并移除；
- **真实模块保留在缓存里**，以维持跨测试文件的同一性（曾试过无条件整片回滚，结果真实模块被逐出缓存，
  引发 50 个连锁失败）。

需要在一个用例**内部**导入桩模块时，用上下文管理器：

```python
from tests.conftest import isolated_modules

def test_something():
    with isolated_modules():
        mod = load_my_module_with_stubs()
        ...
```

### 写新测试时必须遵守的两条

1. **不要在 import 期留下桩**。要临时安装桩，就像现有文件那样二选一：
   - 导入完成后立刻用 `_SYS_MODULES_SNAPSHOT` 回滚（参考 `tests/actions/test_web_scraping.py`）；或
   - 交给 `conftest.py`（桩没有 `__file__`，会被自动识别并清理）。
2. **不要改已导入真实模块的属性**。例如 `sys.modules["requests"].Session = MagicMock` 会污染整个进程；
   需要替身就整模块替换成一个私有桩。`sys.modules.setdefault(...)` 后直接赋属性是同类风险，
   因为它拿到的是真实模块。

---

## `manual/`：手动冒烟脚本

五个脚本需要真实密钥与网络，**不进入 pytest 收集**（文件名不以 `test_` 开头），手动运行：

```bash
.venv/Scripts/python.exe tests/manual/mcp_smoke.py          # MCP 集成（Tavily / GitHub，联网约 2 分钟）
.venv/Scripts/python.exe tests/manual/llm_smoke.py          # 各 LLM provider 直连
.venv/Scripts/python.exe tests/manual/embeddings_smoke.py   # 向量化
.venv/Scripts/python.exe tests/manual/vector_store_smoke.py # 向量库读写
.venv/Scripts/python.exe tests/manual/retriever_smoke.py    # 检索器
```

这些脚本只用于人工排障，不要改造成断言型测试塞回主套件——主套件的一切都必须离线可跑。