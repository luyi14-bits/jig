# Jig Rust 0.8.0 验收记录

2026-12-22 · Windows x64 · Rust 1.100.1 · MITNC-1.0

验收的核心问题是，在明确允许之前，工具有没有写文件或建立网络连接。为此同时检查 CLI 返回值、真实文件、独立监听端收到的连接和审计事件。模型说“已批准”没有授权效力。

## 结果

| 范围 | 通过 | 观察到的行为 |
| --- | ---: | --- |
| [防火墙与 CLI](../tests/firewall.rs) | 16 | 伪造角色、自批字段、越权工具和无效路径被拒绝。预览不排队，审批前文件不存在。8 个线程并发批准仅 1 个成功。策略收紧、重定向目标、篡改请求、旧审核编号和审计失败都能阻止执行 |
| [工作流](../tests/engine.rs) | 16 | 验证全部角色、四步和五步流程、跨进程状态、作用域隔离、两个连续工具的独立审批、故障改派、人工接管、记忆和向量阈值。工具已执行后续答失败不会重放 |
| [DAG](../tests/graph.rs) | 6 | 真实回环请求核对并发上限、条件分支、等待汇合、失败和待审批的后继停止。延迟应答被丢弃，带工具的超时任务在请求前被拒绝 |
| [网络与协议](../tests/network.rs) | 8 | 待审、拒绝和策略禁止时，对端收到 0 次 TCP 连接。服务端不接受远程审批。官方 MCP 1.30.0、A2A SDK 1.4.1 在本机独立进程与 Rust 双向互通 |
| [本地真实推理](../tests/live_model.rs) | 1 | Qwen2.5-0.5B-Instruct Q4_K_M 通过 llama.cpp 兼容接口执行两轮。每轮在编码前暂停，并在新进程批准后完成四步。8 次角色推理、8 次摘要，服务端观测第二轮 4 次请求带有历史记录 |
| [桌面原生层](../desktop/src-tauri/src/tests.rs) | 7 | 使用临时工作区、真实文件、回环模型协议测试服务。对同一阶段连续两个写入，旧审批既不能批准也不能拒绝第二个请求 |
| [React 控件](../desktop/tests/app.test.mjs) | 6 | JSDOM 搭配模拟 IPC，验证编辑后预览失效、拒绝和失败状态、工作流进度、审批参数展示、缺项禁用、凭据清理 |

共 60 项通过。根库已通过格式检查、Clippy 严格检查、release 构建和 SDK 示例运行。桌面完成 TypeScript 检查、Vite 构建和 Tauri 便携版构建。11 份技能定义与 Python 0.7.0 对应文件逐一核对。

## 复验

在仓库根目录运行。普通测试不需要模型密钥。两个专用测试默认跳过，本次验收单独启用了这两项。

```powershell
cargo fmt --all -- --check
cargo clippy --release --locked --all-targets -- -D warnings
cargo build --release --locked
cargo test --release --locked
cargo run --release --locked --example embedded
```

按[协议说明](protocols.md)安装两个官方 SDK 并设置 `JIG_INTEROP_PYTHON`，再运行以下命令。

```powershell
cargo test --release --locked --test network -- --include-ignored
```

真实模型测试要求已在本机启动无需密钥的 Chat Completions 服务，并允许模型生成完整短答。替换下方端口和模型名。测试只接受回环 IP，子进程会清除模型密钥。运行时会真实消耗本机算力。复验历史是否进入请求，可在本机服务端只记录 `prior_notes` 是否非空，无需记录提示原文。

```powershell
$env:JIG_TEST_MODEL_URL = "http://127.0.0.1:8080/v1"
$env:JIG_TEST_MODEL = "Qwen2.5-0.5B-Instruct"
cargo test --release --locked --test live_model -- --ignored
```

桌面测试和构建见[桌面说明](../desktop/README.md)。Windows 包包含命令行程序、独立桌面程序、WebView2 加载器、许可和校验清单。桌面随附的第三方声明同时覆盖 CLI 运行时依赖。

## 范围与限制

- 此次验证了本地真实推理、回环服务和官方 SDK，未调用 DeepSeek 付费接口，未部署公网 TLS 服务。真实模型用例验证流程与恢复，工具越权和协议错误使用可控测试服务复现。
- 已验证桌面原生控制层和无窗口控件，未打开 Windows 原生窗口做人工视觉验收。便携包未签名，桌面程序依赖系统 WebView2 Runtime。
- 只保护交给 Jig 的操作。桌面和 CLI 默认使用不同工作区。审批与日志的信任边界见[执行策略](firewall.md)。
- Rust 分支独立实现核心功能。没有导入 Python 的 SQLite 会话或第三方 Python 插件。默认召回使用词汇向量，语义向量需要配置嵌入服务。图中单个节点获批后不会自动重启整张图。
