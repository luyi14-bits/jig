# Jig · Agent 执行前防火墙

**The first pre-execution Agent Firewall. Intercept before they act.**

在已有的 Agent 应用中嵌入 Jig，保留自己的模型、任务编排和界面。宿主控制身份、工作区和服务凭据。Jig 在工具执行前校验请求，敏感操作等待独立审批。

**0.12.0 支持隔离运行 Python 和 Node.js Agent。** 在 Windows 上用 `host.run_isolated(...)` 或 `host.runIsolated(...)` 启动独立脚本。Jig 在脚本开始前限制文件访问、联网和子进程。脚本只能提交待审请求，宿主批准后才能调用工具。[隔离接入和实测范围](docs/sandbox.md#python-和-nodejs-脚本)

**三种语言共享授权逻辑。** [Python](https://github.com/luyi14-bits/jig/tree/sdk/python/sdk) 和 [TypeScript](https://github.com/luyi14-bits/jig/tree/sdk/typescript) 通过私有子进程复用同一套 Rust 决策和审批逻辑。先构建 `cargo build --release --locked -p jig-sdk-host`，再按[接入和实测指南](docs/sdk-protocol.md)配置宿主路径。两套 SDK 都提供工具分发和 MCP `tools/call` 适配器。

**[Rust SDK](crates/jig-sdk/README.md)** 可以直接嵌入已有应用。默认构建无需内置工作流、角色库、模型客户端、Web 服务或桌面程序。用 `cargo run --locked --example custom_sdk` 即可在内存中体验一次审批和拒绝。加上 `-- --approve-demo` 可验证仅批准一次的执行路径。

**Windows 进程隔离。** 对能直接调用系统的本地 Agent，使用 `Sandbox::run` 创建低权限进程。Agent 直接访问工作区或派生进程时由 Windows 限制。需要读取文件、请求写入或委派远端时，Agent 通过专用管道与宿主通信。

[受限进程与 SDK 示例](docs/sandbox.md) · [产品方向与版本规划](docs/roadmap.md) · [执行策略](docs/firewall.md) · [工作流与恢复](docs/engine.md) · [MCP 和 A2A](docs/protocols.md) · [并发图](docs/graph.md) · [Windows 桌面](desktop/README.md) · [0.12 跨语言验收](docs/sdk-protocol.md#验收与复现)

默认分支 `main` 维护 Rust 核心和 `jig-sdk-host`。[`sdk/python`](https://github.com/luyi14-bits/jig/tree/sdk/python) 中的 `sdk/` 目录是 Python SDK，根目录保留 0.7 工作流项目。[`sdk/typescript`](https://github.com/luyi14-bits/jig/tree/sdk/typescript) 维护 Node.js SDK。

## 先选接入方式

| 要保护的对象 | 接入方式 | 能验证的边界 |
| --- | --- | --- |
| 应用自己的角色、资源和工具 | [`jig_sdk::Firewall`](crates/jig-sdk/README.md) | 宿主绑定角色并注册执行函数。每次提交检查工具和具体资源，自定义工具可额外启用隔离进程通道 |
| Python 或 Node.js 的工具回调和 MCP 调用 | [0.12 语言 SDK](docs/sdk-protocol.md) | 在工具回调前检查并等待审批。宿主必须保管原始客户端，不向 Agent 暴露其他执行入口 |
| 独立 Python 或 Node.js 脚本 | [隔离启动](docs/sandbox.md#python-和-nodejs-脚本) | 在 Windows 受限进程中加载脚本和指定文件副本。可信宿主掌管账号和审批权限 |
| 模型生成的工具调用 | `Guard::execute` | 检查传入的具体请求，由 Jig 负责执行 |
| 已由宿主隔离的 Agent | `jig intercept ROLE` | 固定角色和工具参数，逐行返回决策与结果 |
| 可能直接调用 Windows API 的独立程序 | `Sandbox::run` 或 `jig sandbox ROLE -- EXE` | 从进程创建时设置系统权限，启动失败时停止 |

Windows 开发者可在源码目录运行 `cargo run --release --locked --example sandbox`。示例会启动一个受限程序，完成授权读取，拒绝一次写入并核实文件没有创建。详见[隔离示例](examples/sandbox.rs)。

## 先看一次工具拦截

在安装了 Rust 的机器上使用 PowerShell。Windows 便携包用户可直接将 `$jig` 指向解压后的 `jig.exe`，从创建临时目录开始。

```powershell
git clone --branch main https://github.com/luyi14-bits/jig.git
Set-Location jig
cargo build --release --locked
$jig = (Resolve-Path .\target\release\jig.exe).Path

$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([Guid]::NewGuid().ToString("N")))
$request = '{"tool":"Write","args":{"path":"note.txt","content":"approved text"}}'
$request | & $jig --root $work.FullName intercept Luyi14-pm-mentor
$ticket = $request | & $jig --root $work.FullName intercept Luyi14-coding-ethics | ConvertFrom-Json
$ticket
Test-Path (Join-Path $work.FullName note.txt)
```

同一段输入，产品角色得到 `denied`，编码角色得到 `pending`。此时文件尚未创建，`Test-Path` 返回 `False`。只有宿主可以启动下面的操作员命令。先在 `pending` 里核对路径和完整内容。

```powershell
& $jig --root $work.FullName pending
& $jig --root $work.FullName approve $ticket.id
Get-Content (Join-Path $work.FullName note.txt)
& $jig --root $work.FullName audit 10
```

批准后文件内容为 `approved text`。如要阻止写入，把 `approve` 改成 `reject`。审批只使用一次。已有文件不会被覆盖。

## 接入已有 Agent

| 入口 | 适用场景 | 宿主的责任 |
| --- | --- | --- |
| `jig intercept ROLE` | 从任意语言的子进程管道接入 | 宿主固定角色和选项，只开放标准输入与输出。每行一个 `{"tool":"List","args":{"path":"."}}` 请求 |
| [Rust SDK](examples/embedded.rs) | 在应用进程里接入 | 使用 `Guard::execute` 取得结果，交给 Jig 执行工具。`preview` 只供界面预览 |
| [HTTP、MCP、A2A](docs/protocols.md) | 在本机服务前接入 | 配置服务令牌及可信对端。远端没有审批接口 |
| [桌面控制台](desktop/README.md) | 人工检查、审批与审计 | 复核角色、目标与参数。桌面有独立的应用工作区 |

管道只接受 `tool` 和 `args`。调用方传入 `role`、`approved` 或审批命令会被拒绝。读取每条响应的 `status`，只有 `executed` 表示工具已经成功返回。禁止在应用里收到拒绝、超时或不确定结果后绕过 Jig 自行执行。需要写文件、调用 MCP 或委派 A2A 时，先配置操作员复核流程。

**防护范围**取决于接入入口。单独使用 `intercept` 或 `Guard` 时，开发者仍需隔离原始系统权限。`sandbox` 在 Windows 上为新启动的独立程序增加系统级限制。它不会接管已有进程、其他应用或远端服务。请把操作员权限、状态目录以及模型与对端凭据留在可信宿主中。

## 运行带审批的工作流

Jig 内置 11 个角色。下面演示四步流程在编码前暂停，显示审批内容后再用原会话与当次审批编号恢复。省略 `--live` 时输出标为 `mock`，不会请求模型。

```powershell
$job = & $jig --root $work.FullName --pause coding run "Plan a small release" | ConvertFrom-Json
& $jig --root $work.FullName pending
& $jig --root $work.FullName resume $job.session_id $job.review_id approve
```

要使用本地真实模型，请将 `JIG_MODEL_URL` 设为可信的 OpenAI 兼容 API 根地址，例如 `http://127.0.0.1:8080/v1`，将 `JIG_MODEL` 设为已加载的模型名，并在命令前加 `--live`。模型工具需要另加 `--tools`。远程推理和历史摘要可能产生费用并发送提示、历史或工具结果。参阅[配置与数据流](docs/engine.md)。

## 源码和验证

本分支的 Rust SDK、语言宿主和 CLI 为 0.12.0。桌面控制台仍为 0.8.0，进程隔离目前通过 SDK 和 CLI 接入。CLI、策略、工作流、模型传输、协议服务与桌面后端共享同一个 Rust 库。桌面前端使用 React 和 TypeScript。构建 CLI 无需安装 Python 或 Node。旧版 Python 工作流使用独立的 API 和存储格式，请单独建工作区。

```powershell
cargo fmt --all -- --check
cargo clippy --workspace --locked --all-targets -- -D warnings
cargo test --workspace --locked
cargo test --locked -p jig-sdk --no-default-features
cargo run --locked --example embedded
```

默认测试使用临时目录和回环服务，Windows 上还会实际启动受限测试程序。[0.9.0 验收](docs/sandbox.md#验收与复现)覆盖普通和隔离启动对照。另有两项显式启用的[真实模型与官方 SDK 测试](docs/verification.md)。本分支采用 [MITNC-1.0](LICENSE)。
