# InsightAgent 工程规范

项目名称：InsightAgent（多源混合决策分析 Agent：ChatBI + 复杂文档深度研报）

本文件是整个仓库不可违背的工程规范。任何代码、配置、测试、脚本与文档均须遵守以下约束；如其他说明与本规范冲突，以本规范为准。

## 核心架构铁律

1. 语言与包管理：Python 3.12 + `uv`，全链路使用 Pydantic v2 与异步编程（asyncio / psycopg3）。
2. 仓库目录结构：
   - `docker/`：docker-compose.yml、数据库初始化 SQL、沙箱 Dockerfile
   - `ingest/`：离线批处理模块（Docling PDF 解析、语义目录构建），严禁被在线 API 服务 import
   - `packages/common/`：全局配置、Pydantic 数据契约、LLM/Embedding/Rerank 统一客户端（OpenAI 兼容接口）
   - `packages/mcp_servers/`：3 个独立 MCP Server（doc_knowledge / data_warehouse / sandbox_analytics）
   - `packages/verifier/`：纯 Python 三层确定性数值核验器（严禁调用任何 LLM）
   - `packages/agent_core/`：LangGraph 状态机、DAG Dispatcher、HITL、Checkpointer 与 Langfuse 接入
   - `apps/api/`：FastAPI + SSE 流式服务、HITL 幂等锁、工作区 TTL 清理
   - `apps/web/`：Vite + React + Tailwind 前端（SSE 进度流、HITL 审批弹窗、图表与点击溯源）
   - `eval/`：100 题 Golden Set 构建脚本、异步断点续跑评测框架与 4 组消融实验报告生成器
   - `tests/`：按模块划分的 pytest 单元测试与集成测试
3. 工程红线（严禁违反）：
   - 严禁在宿主机用 `exec()` / `eval()` 运行大模型生成的 Python 代码，必须走硬化 Docker 沙箱。
   - 严禁把超过 20 行的 SQL 查询结果直接拼进 LLM 上下文，必须落盘 Parquet 采用引用传递（Pass-by-Reference）。
   - 严禁依赖 Prompt 保证 SQL 只读或数值准确，必须分别用 `sqlglot` AST 校验和确定性 Python 核验器硬拦截。
   - 严禁写死无上限的 Agent 重试循环：CRAG 最多 2 次，SQL/沙箱自愈最多 3 次且必须做同错指纹熔断，核验局部修订最多 2 次。
   - 所有模型接入全部通过 `.env` 配置（`MODEL_LARGE`、`MODEL_SMALL`、`EMBEDDING_MODEL`、`RERANK_MODEL` 及对应 `BASE_URL` / `API_KEY`），严禁硬编码密钥。
4. 交付纪律：每个阶段完成后，必须自己运行该阶段的验收测试命令并贴出真实终端输出，不得跳过失败用例。
