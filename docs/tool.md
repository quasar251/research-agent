# Tool 设计

> Tool / MCP 是 Agent 的**原子能力**；本模块只承担注册表职责，披露策略是**项目级最小权限**。

---

## 1. 职责

Tool / MCP 是 Agent 的**原子能力**（网页抓取、搜索引擎、PDF 解析、数据库查询、图表生成）。Tool 模块只承担**注册表（Registry）**职责——登记"有哪些能力可用"，**不做权限判定**；权限判定归 Security 的 PermissionGate（见 `security.md`）。

---

## 2. Tool 定义与 Tool Registry

- **Tool 定义**：唯一 id、名称、描述、权限要求。
- **Tool Registry**：注册表，只登记能力清单，不含"能否调用"的判定逻辑。

---

## 3. 披露策略：项目级最小权限

Tool 与 Skill 的披露粒度不同，**不做细粒度渐进式披露**：

- **项目级控制靠最小权限**：某调研项目不需要的 Tool，不进入该项目的 Tool Registry。
- **调用级不裁剪 schema**：Tool 暴露的是参数 schema，供模型自由选择工具。本产品 Tool 数量少（约 5 个），全集暴露 schema 的 token 成本可忽略，且模型必须看到完整工具集才能正确选工具。
- 只有当 Tool 数量膨胀到几十个时，才考虑"按阶段 / 按任务筛选注入 Tool"，当前无需。

---

## 4. 与其他模块的耦合

- **被 Skill 引用**：Skill 组合已有 Tool，通过「引用的 Tool 列表」间接约束某个阶段实际用到哪些 Tool（见 `skill-design.md`）。
- **受安全约束**：权限判定（PermissionGate）横切所有 Tool 调用，归属 Security（见 `security.md`）。

---

## 5. 关键设计点

- **Registry 与权限分离**：Registry 管"有什么"，PermissionGate 管"能不能用"。
- **最小权限**：某调研项目不需要的 Tool，不进入该项目的 Tool Registry。

---

## 6. 生产级关注点

### 6.1 MCP 连接管理

- MCP 连接池化，复用连接；连接失效自动重建。
- 连接异常计入审计，触发熔断时走降级（见 `reliability.md` §3）。

### 6.2 超时与错误码

- 单次工具调用默认超时 30s（见 `reliability.md` §3）。
- 工具返回结构化错误码（超时 / 限流 / 鉴权 / 参数 / 网络），调用方据此分类重试。

---

## 7. 实现落点（当前代码）

概念层的统一「Tool Registry + PermissionGate」未实现为独立注册/鉴权框架；能力以「检索器工厂 + 抓取器工厂 + provider 工厂」三套分散装配，各自按需启用。

### 7.1 检索器（`backend/retrievers/` + `actions/retriever.py`）

- `get_retrievers` 工厂按 `RETRIEVER` 配置装配，注册 21 个后端（tavily / duckduckgo / google / bing / brave / bocha / exa / searx / serpapi / serper / searchapi / openalex / pubmed_central / semantic_scholar / arxiv / groundroute / xquik / crw / getxapi / custom / mcp）+ entry-point 插件；**运行时默认 `tavily`**（`.env` 有 `TAVILY_API_KEY`）。
- 名字无效自动回落默认 `TavilySearch`；多检索器可并列（逗号分隔），但非"主失败切备"的运行时降级（见 `fallback.md` §3.2）。

### 7.2 抓取器（`backend/scraper/`）

- `get_scraper` 按 URL 与 `SCRAPER` 选择：`.pdf` → PyMuPDF、`arxiv.org` → Arxiv，否则按配置（bs / web_base_loader / browser / nodriver / firecrawl / tavily_extract）。**运行时默认 `bs`（BeautifulSoup）**；browser/nodriver 依赖 selenium/nodriver 未安装，实际只走 bs + pymupdf。
- 反爬识别 `_looks_like_block_page`（`scraper.py:74`）命中则拒收，不做换后台重试（`fallback.md` §3.2 列为待补）。

### 7.3 MCP（`backend/mcp/`）

- `client.py` / `research.py` / `streaming.py` / `tool_selector.py` 完整存在，但整链依赖 `langchain_mcp_adapters` 且需 `RETRIEVER` 含 `mcp`——**当前环境未装该适配器、`RETRIEVER=tavily`，运行时不生效**；`agent.py::_process_mcp_configs` 仅在调用方显式传 `mcp_configs` 时激活（stages 不传）。MCP 策略 `MCP_STRATEGY` 默认 `fast`。连接池化 / 失效重建 / 熔断联动是目标项，未实现。

### 7.4 错误码与超时（现状）

- 工具无统一结构化错误码；检索/抓取异常以 Python 异常抛出，上层按 `utils/resilience.py::classify` 归类为 瞬时 / 可恢复 / 致命（见 `fallback.md` §3）。
- 无独立"30s 工具超时"配置项；LLM 调用重试经 `with_retry`（`max_retries` 默认，退避封顶 8s），单次超时依赖 langchain provider 默认。
- 无 PermissionGate 类：安全边界以 `utils/url_security.py::validate_url`（SSRF / 本地文件读防护，默认只放行 http/https 公网 IP）落在抓取与文档加载入口，而非中央权限门。
