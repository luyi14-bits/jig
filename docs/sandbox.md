# 让 Windows 在 Agent 执行前限制系统权限

Jig 0.9.0 · 开发者接入指南

## 适用对象

当 Agent 是一个独立的本地程序时，宿主可以通过 Rust SDK 或 CLI **创建受限进程**。Agent 无须主动调用 Jig，系统仍会限制其直接文件访问、启动子进程和网络能力。要使用宿主授权的工具，程序需要实现下方的逐行协议。

当前验证环境为 Windows 11 x64，系统内部版本 22631。适合只依赖系统 DLL 的独立控制台 EXE。仅复制指定程序的文件内容，不复制邻近 DLL、配置、解释器环境和项目目录。依赖浏览器、图形界面、Python、Node 或自行联网的完整代理工具尚未验证。其他平台调用本入口直接返回错误。

## Rust 宿主

项目根目录包含 `jig` 与内部平台模块 `crates/jig-isolation`。使用本地依赖时，两者都要保留。下面假设应用与 Jig 源码目录相邻。

```toml
[dependencies]
jig = { path = "../jig" }
```

```rust
use jig::{firewall::Guard, sandbox::Sandbox};
use std::path::Path;

fn run_agent(workspace: &Path, agent: &Path) -> Result<(), String> {
    let guard = Guard::open(workspace)?;
    let report = Sandbox::new(guard.clone(), "Luyi14-coding-ethics")?
        .timeout_secs(30)?
        .run(agent, &[])?;
    if report.exit_code != 0 {
        return Err(format!("Agent exited with {}", report.exit_code));
    }
    // Pass exact queued actions to a trusted local reviewer.
    let pending = guard.pending()?;
    println!("{} requests, {} pending in this workspace", report.requests, pending.len());
    Ok(())
}
```

使用已有的专用工作区，并将绝对 EXE 路径、角色和参数保存在可信宿主中。不要让模型控制程序路径或启动参数。进程参数和待审内容中均不得放置密钥。调用会阻塞，若宿主有事件循环，请移至工作线程。程序退出码为 0 仅表示进程正常结束。每个工具有独立的状态和审批编号。

完整可运行示例见 [examples/sandbox.rs](../examples/sandbox.rs)。示例的两个入口分别扮演宿主和 Agent。所有状态保存在临时目录中。

## 命令行

```powershell
$agent = (Resolve-Path .\your-agent.exe).Path
$root = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([Guid]::NewGuid().ToString("N")))
.\jig.exe --root $root.FullName --sandbox-timeout 30 sandbox Luyi14-coding-ethics -- $agent
.\jig.exe --root $root.FullName pending
```

`your-agent.exe` 代表宿主选择的独立程序。指定 `--policy` 或 `--peer` 时，审批也要使用原工作区和对应受信配置。单次动作通过 `approve ID` 或 `reject ID` 决定。`{"deny":["Sandbox"]}` 可在宿主策略中彻底禁用启动。普通 Agent 请求里不提供 `Sandbox` 工具，HTTP 服务也没有启动程序的入口。

## Agent 侧协议

1. 向标准输出写一行 UTF-8 JSON，并刷新缓冲区。标准输出仅用于请求。
2. 从标准输入读一行 JSON 回复。每发一条就读一次，避免堵塞管道。
3. `executed` 表示实际返回了结果。`pending` 表示已排队，操作员可在进程结束后处理。`denied` 或 `failed` 必须停止该动作。当前协议没有主动推送审批结果的通道。

```json
{"tool":"Read","args":{"path":"brief.txt"}}
```

标准错误输出被丢弃，子进程不能直接向宿主终端打印内容。请求必须以换行结束，每行最多 512 KiB，单次最多 128 帧，畸形和被拒请求也计数。模型不能在帧内更换角色、递交审批命令或注册远端。见[具体工具策略](firewall.md)。

## 哪些限制在进程创建时生效

- 为本次运行创建不同的 AppContainer 配置与包 SID，使用 [Windows LPAC](https://learn.microsoft.com/windows/win32/secauthz/implementing-an-appcontainer)，不授予网络或其他能力。程序镜像放入新建目录，容器仅有读取与执行权限。原项目目录和全局防火墙配置保持不变。
- 使用[进程创建属性](https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute)原子加入单进程 Job，并限制子进程、桌面交互、句柄继承和内存。只传入两端专用管道及空错误设备。环境只包含系统目录和容器自己的配置、临时路径。
- 首线程以暂停状态创建。宿主验证 Job、AppContainer 身份、包 SID、零能力，并以实际访问判定确认专属授权有效、普通应用包组授权无效。验证失败时终止，禁止自动改用普通进程。
- 每个进程内存上限为 512 MiB。运行超时默认 60 秒，可设置 1 至 600 秒。超时后终止 Job，停止处理尚未派发的缓存请求。启动准备和清理耗时另计，已开始的操作不能被超时撤销。正常退出或失败后清理本次镜像和配置。宿主崩溃时 Job 随句柄关闭而终止，临时文件可能残留。

## 部署边界

独立程序依然能访问 Windows 为受限应用开放的资源和自身容器存储。请使用专用工作区并核对其 ACL，避免通过其他路径共享同一文件。使用 `Guard` 时还需遵守工作区路径、可读内容和外部对端的授权规则。宿主自身、管理员、驱动程序、已独立运行的进程和远程对端不在这个进程的隔离范围。

审批记录与工具日志只反映经过 Jig 的请求。直接被 Windows 拦截的系统调用不会逐条出现在 Jig 审计中。隔离进程的授权和退出事件有共同的 ID。进程内的工具返回各自的请求 ID。Jig 无法把这个机制追溯应用到一个已有的普通权限进程。

## 验收与复现

```powershell
cargo test --release --locked --test sandbox -- --nocapture
cargo test --release --locked --lib channel
cargo run --release --locked --example sandbox
```

本次 Rust 工作区执行 61 项测试，其中 7 项覆盖独立进程和 SDK，7 项覆盖受控通道，47 项覆盖原有防火墙、引擎、图、协议和本地真实模型。另有 7 项桌面原生层回归通过。进程测试连续复跑三轮，结束后未发现本次创建的临时镜像目录或容器配置。另建仅依赖 Jig 的 Rust 工程，受限进程直接读取临时文件失败，通过同一宿主的 Guard 读取该文件成功。真实推理运行两轮，累计 16 次本地 Qwen 请求。这里的模型与 SDK 互通用例复用[原有回归方法](verification.md)，模型服务运行在可信宿主一侧。

2026-12-22 在同一台机器上运行同一份[独立测试程序](../tests/fixtures/sandbox_probe.rs)。该程序独立编译，不链接 Jig。测试端准备临时文件和回环监听器，分别以普通方式和 Jig 受限方式启动，并检查实际文件与连接。

| 操作 | 普通启动 | 受限启动 |
| --- | --- | --- |
| 读取工作区文件、读取 `.jig` 标记和直接写入 | 全部成功 | 三项均返回 Windows 错误 5，未出现直接写入文件 |
| 派生同一程序的空子进程 | 成功 | Windows 返回 367，未创建子进程 |
| 访问本机 TCP 监听端 | 初始化成功，监听端收到连接 | Winsock 初始化返回 10107，未进入连接步骤，监听端收到 0 次连接 |
| 读取宿主环境中的随机标记与测试密钥 | 均可见 | 均不可见 |
| 通过宿主请求读取、写入 | 此组仅测受限通道 | 读取返回原始标记，写入审批前无文件，人工批准后精确写入一次。自批字段被拒绝 |

[进程测试](../tests/sandbox.rs)还覆盖超时、超限输入、角色限制、SDK 参数和策略拒绝。[通道测试](../src/channel.rs)覆盖截断请求、取消、锁竞争、角色伪造和请求上限。网络对照只使用本机回环，未探测公网。历史记录见 [0.8.0 验收](verification.md)，下一步见[产品规划](roadmap.md)。
