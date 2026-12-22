# CHANGELOG

All notable changes to this project will be documented in this file.

## [v0.7.0] - 2026-12-22

- 增加角色改派、人工接管、保存的工作流审批恢复和外部操作中断保护。为 SDK、CLI 和服务增加显式配置入口。
- 增加分区记忆、自动模型摘要、ONNX 向量召回和交接相似度检查。修复并行任务首次创建 SQLite 数据库的失败。
- 接入 MCP Streamable HTTP 工具与 A2A 1.0 同步文本消息。工具参数和权限在调用前检查。DAG 支持可选并发与超时分支。
- Windows 桌面可显示执行进度、停止请求、处理审批和操作已配置的 MCP 工具。详见[联调记录](docs/reports/integration-0.7.0.md)。

## [v0.6.6] - 2026-12-22

- 统一 SDK、CLI、HTTP 与桌面桥接使用的四阶段计划。修复五阶段技能名，增加结构化返回、指定技能、条件图和本地缓存诊断接口。
- 用共享模型网关和角色运行时管理调用与重试。缺失执行器、错误配置或验证失败会中止后续阶段。未提供工具处理函数时不再生成模拟搜索结果。
- 接入角色配置、权限限制、会话记忆和显式外部适配器，桌面端通过 JSON 与已安装的 Jig 通信。原生打包未验证。
- 新增模块可达性扫描与[历史完成度复核](docs/reports/architecture-audit-2026-12-22.md)。图执行拒绝循环和超时边，串行 SOP 拒绝并行模式。

## [v0.6.5] - 2026-12-22

- 发行包内置 11 个技能与 jig 命令行，支持在仓库外运行。显式技能目录独立加载。
- 同步、异步和流式执行共用同一套检查点、审批和恢复逻辑。失败、截断和模型返回工具请求时停止后续步骤。无密钥演示标明 [Mock]。
- 修复模型请求缓存串用、流式重复结束、配置参数丢失和图流程吞错。调用方能直接取得末节点答案。
- HTTP 接口区分完成、模拟和失败。MCP 按名称执行单个技能。服务端限制本地目录和审批权限。
- 当前版本的项目许可切换为 MITNC-1.0（MIT + NO CLAUDE），历史版本和第三方许可不变。

## [v0.6.4] - 2026-09-17

> 闭环修复 + 孤儿串起 + 鲁棒性优化

### Fixed
- DeepSeek 模型名更新：`deepseek-v4-flash` → `deepseek-flash`（官方已退役旧名）
- 核心闭环断点修复：SOPRunner HITL `cp` NameError、arun 变量冲突、ToolGuard 角色名失配、CostAwareRouter model 丢弃、CacheDiagnostic NameError、GraphNode TypeError、图引擎空壳
- 断点恢复链路失效（每次生成新 session_id 导致 checkpoint 永不命中）
- ToolGuard 黑名单子串误伤（`"Bash" in "Bash(rm -rf /)"`）改为精确匹配
- `datetime.utcnow()` 弃用全部迁移 timezone-aware

### Added
- 孤儿模块串起：EmbeddingIndex 语义检索接入、图节点 `_prev_summary` 串联
- `ModelRouter.all_session_ids()` 补回
- 新增 9 个闭环修复测试（206/206 全绿）

### Removed
- `adapters/model_router.py` 死代码（功能已并入 `model_provider.ModelRouter`）

## [v0.6.0] - 2026-07-23

> 结构修复 — 模块导出规范化 + 测试补齐

### Fixed
- `adapters/__init__.py` 导出补齐：新增 `model_provider` / `streaming` / `cost_aware_router` / `external_agent` / `mcp_client` / `a2a_protocol`
- `orchestrator/__init__.py` 导出补齐：新增 `SOPRunner` / `GraphOrchestrator` / `LoopEngine` / `Memory` / `IntentRouter` / `CircuitBreaker`
- 空目录 `src/jig/tools/` 移除

### Added
- `tests/test_sop_runner.py` — SOPRunner 基础管道 + 多节点测试
- `tests/test_dispatcher.py` — Dispatcher 路由测试

### 验收
- 127/127 测试全绿
- `compileall` 零错误
- `af7f195` 已推送

## [Alpha 0.2] - 2026-07-15

> IDEA-028 ~ IDEA-030 批次交付 — 版本对齐 + Skills 补齐 + 端到端测试

### Fixed
- 版本一致性问题 — README / CHANGELOG / server / 白皮书统一为 Alpha 0.2

## [Alpha 0.1] - 2026-07-14

> 首个公开发布版本。预置 11 个 Agent 角色，完整 SOS 管道，Tauri 桌面应用壳。

### Added
- Tauri v2 桌面应用壳（desktop/ 目录）
- React 前端框架（Vite + TypeScript）
- Agent 调度面板（11 个 Agent 状态可视化）
- 群聊输入模式（Dispatcher 路由）
- Rust 后端 `list_skills` + `run_pipeline` 命令对接 Python 引擎
- 5 轮 LOOP 迭代完成，25 个阶段全部 PASS

### Added — 上下文 5 层压缩体系
- RepoMap 代码图谱（`repo_map.py`）：tree-sitter 风格 AST 符号提取 + PageRank 排序
- 对话压缩器（`conversation_compressor.py`）：summarize/truncate/hybrid 三模式
- 向量检索索引（`embedding_index.py`）：语义搜索 skill body，支持离线关键词降级
- 缓存断点标记（`cache_engine.py`）：`mark_cache_breakpoint()` + `keepalive()` + `CacheStats`
- 自动压缩触发（`context.py`）：`compress_if_needed()` + `estimated_tokens()`

## [v0.4.0] - 2026-07-14

### Added
- MCP 客户端（web-search / fetch_page 内置工具）
- ToolGuard 三层硬约束（whitelist/denylist/PreToolUse hook）
- DevOps Agent（skills/Luyi14-devops/SKILL.md）
- 12 个 Skill 总加载（原有10 + Code-Review + DevOps）

## [v0.3.0] - 2026-07-14

### Added
- SkillParser 保留 SKILL.md body 全文 → Agent system prompt 使用 body（PM Agent: 60字→4692字）
- AgentFactory 双层 prompt 组装：全局约束（共享）+ 角色 body（专属）+ N×skill 挂载
- `global_constraints.py` — 所有 Agent 共享的不可变约束层（越权禁止/交接协议/留痕/安全）
- `--attach skill1,skill2` 参数 — 用户可动态挂载多 Skill，无需改代码
- `--chat` 群聊模式 — Dispatcher 入口，接收自然语言路由 PM Agent
- Code-Review Agent（`skills/Luyi14-code-review/SKILL.md`）
- Agent 自动 `write_log()` — 完成后自动写 LOG.md 留痕
- `agent_name` 字段 — frontmatter 自定义显示名

## [v0.2.0] - 2026-07-13

### Added
- ParallelOrchestrator：并行子 Agent 执行 + max_concurrency 控制
- CheckpointManager：JSON 检查点保存/恢复/resume
- 预定义开发工作流模板（brainstorm → plan → code → test → review）
- FastAPI 独立部署服务（POST /execute + GET /status）
- cache-guard CI 测试（TestReleaseCacheHitGuard）

### Testing
- 全量测试：36/36（+14 迭代 2 新增）

## [v0.1.0] - 2026-07-13

### Added
- Skill 定义格式解析器（YAML frontmatter → SkillDef）
- Skill → Agent 映射引擎（SkillRegistry + AgentFactory）
- DeepSeek Pro/Flash 双模型策略（独立 session 管理）
- 缓存前缀组装引擎（字节级不变性保障 + 变更检测）
- reasoning_content + Function Calling 适配层
- 三层 Context 分区架构（immutable/append-only/volatile）
- SOP 编排调度器（顺序/层级两种模式）
- CLI 自测脚本 auto_test.py（7/7 通过）
- pytest 单元测试套件（22/22 全绿）
- 验收报告 + 安全审计报告

### Changed
- 项目从 Phase 0 调研进入 Phase 1-4 完整开发迭代
- 管线看板 6 个 P0 想法 → 并入 TASK-001 交付

## [0.0.1] - 2026-07-13

### Added
- 项目创建
- 完成 Phase 0：开源 Agent 框架调研
