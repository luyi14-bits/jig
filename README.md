# Jig · Rust

**The first pre-execution Agent Firewall. Intercept before they act.**

让 Agent 把工具请求交给 Jig。宿主指定身份、工作区和可访问的服务，Jig 在打开文件、发起模型请求或连接远程工具之前检查权限。遇到敏感动作，操作员能看清将要发生什么，并在执行前叫停。

[执行策略](docs/firewall.md) · [工作流与恢复](docs/engine.md) · [MCP 和 A2A](docs/protocols.md) · [并发图](docs/graph.md) · [Windows 桌面](desktop/README.md) · [验收记录](docs/verification.md)

## 先看一次拦截

在安装了 Rust 的机器上使用 PowerShell。Windows 便携包用户可直接将 `$jig` 指向解压后的 `jig.exe`，从创建临时目录开始。

```powershell
git clone -b rust https://github.com/luyi14-bits/jig.git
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

**防护范围**仅涵盖交给 Jig 的操作。请从 Agent 手中移除原始文件、网络和命令执行能力。将操作员权限、状态目录以及模型与对端凭据保留在可信宿主中。Jig 无法拦截其他进程直接发起的系统调用。

## 运行带审批的工作流

Jig 内置 11 个角色。下面演示四步流程在编码前暂停，显示审批内容后再用原会话与当次审批编号恢复。省略 `--live` 时输出标为 `mock`，不会请求模型。

```powershell
$job = & $jig --root $work.FullName --pause coding run "Plan a small release" | ConvertFrom-Json
& $jig --root $work.FullName pending
& $jig --root $work.FullName resume $job.session_id $job.review_id approve
```

要使用本地真实模型，请将 `JIG_MODEL_URL` 设为可信的 OpenAI 兼容 API 根地址，例如 `http://127.0.0.1:8080/v1`，将 `JIG_MODEL` 设为已加载的模型名，并在命令前加 `--live`。模型工具需要另加 `--tools`。远程推理和历史摘要可能产生费用并发送提示、历史或工具结果。参阅[配置与数据流](docs/engine.md)。

## 源码和验证

本分支为 0.8.0 的原生 Rust 实现。CLI、策略、工作流、模型传输、协议服务与桌面后端共享同一个 Rust 库。桌面前端使用 React 和 TypeScript。构建 CLI 无需安装 Python 或 Node。现有 [Python 版本](https://github.com/luyi14-bits/jig/tree/python) 保持独立，两个版本的 API 和存储格式不同。请使用独立的工作区。

```powershell
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo run --locked --example embedded
```

默认测试使用临时目录和回环服务。另有两项显式启用的[真实模型与官方 SDK 测试](docs/verification.md)。本分支采用 [MITNC-1.0](LICENSE)。
