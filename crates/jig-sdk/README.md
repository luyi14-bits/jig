# Jig SDK 0.12.0

把工具执行权限保留在宿主应用中。Agent 提交动作，Jig 检查角色、工具、具体资源和参数，决定立即执行、等待审批或拒绝。所有模型与框架都可以由宿主自行选择。

Python 和 TypeScript 用户可使用[语言 SDK 和独立宿主](../../docs/sdk-protocol.md)。原生 Rust 应用可以直接调用此库。`Status::code()` 和 `Error::code()` 分别提供稳定的状态名和错误码。

在 Windows 上用 `sandbox` 特性启用 [`sandbox::run_script`](src/sandbox.rs) 和 [`sandbox::backend`](src/sandbox.rs)。选择 `Runtime::Python` 或 `Runtime::Node`，传入可信解释器、脚本和只读文件清单。执行结果带本次的待审列表。使用方式及权限详见[脚本隔离](../../docs/sandbox.md#python-和-nodejs-脚本)。

## 最小接入

从 `main` 分支取得源代码后，在自己的 Cargo 项目中添加下面的路径依赖。示例假定两个项目在同一父目录。默认运行依赖只有 `serde_json`、`sha2` 和 `uuid` 三项直接依赖，不包含工作流、内置角色、HTTP 客户端或桌面端。

```toml
[dependencies]
jig-sdk = { path = "../jig/crates/jig-sdk" }
```

已依赖完整 `jig` 库的应用也可以使用 `jig::sdk`。以下示例只依赖 `jig-sdk`，展示允许读取一个指定资源的完整过程。

```rust
use jig_sdk::{Access, Action, Error, Firewall, Outcome, Policy, Value};

fn main() -> Result<(), Error> {
    let mut builder = Firewall::builder();
    builder.register_role("reader")?;
    builder.register_tool(
        "read",
        |a| if a.args.is_null() { Ok(()) } else { Err("unexpected input".into()) },
        |a| match a.resource.as_str() {
            "posts/first" => Ok(Value::String("Hello".into())),
            _ => Err("unknown target".into()),
        },
    )?;
    let mut policy = Policy::new();
    policy.grant("reader", "read", "posts/first", Access::Allow)?;
    let host = builder.build(policy)?;
    let agent = host.bind("reader")?;
    let request = Action::new("read", "posts/first", Value::Null);
    assert_eq!(agent.submit("read-1", request)?, Outcome::Executed(Value::from("Hello")));
    Ok(())
}
```

[完整审批示例](../../examples/custom_sdk.rs)使用另一组由宿主定义的角色与工具。以下命令从源码仓库根目录运行。示例只更新内存中的演示文章，退出后不保留内容。

```powershell
cargo run --locked --example custom_sdk
cargo run --locked --example custom_sdk -- --approve-demo
```

## 谁可以做什么

| 接口 | 能力 |
| --- | --- |
| `Builder` | 注册角色和工具，设置去重记录上限和可选的持久化目录。构建后角色与处理函数固定 |
| `Policy::grant` | 对精确的角色、工具、资源组合授予 `Allow` 或 `Review`。未声明的组合拒绝，重复规则报错 |
| `Firewall` | 由可信宿主持有。绑定角色，查看 `pending`、`review` 和 `status`，决定 `approve`、`reject`，或整体替换策略 |
| `Agent` | 只拥有绑定角色的 `submit`、`request_review` 和 `cancel`。无法更换角色或批准自己的请求 |
| `Outcome` | `Executed(value)` 已返回结果。`Pending(ticket)` 等待操作员。`Cancelled` 和 `Rejected` 均未调用执行函数 |
| `Error::code()` | 对外提供固定原因码，如 `denied`、`invalid_arguments`、`duplicate_request`、`tool_failed`。不会把校验器或执行器返回的错误字符串发给调用者 |

身份由宿主根据已经认证的用户或服务分配。建议为不同租户分别建立宿主、角色和私有去重目录。请勿将 `Firewall`、原始执行函数、审批接口或服务密钥交给不可信调用方。

## 资源与审批

- 角色、工具和请求 ID 长度为 1 至 64 个 ASCII 字节，首字符为字母或数字，其余可含 `_`、`-` 和 `.`。逻辑资源由这样的名称用 `/` 分隔，最长 256 字节，区分大小写。`posts/first` 不授权 `posts/second` 或 `posts/first/draft`。
- 资源是逻辑名称。宿主应把它映射到固定的记录、路径或端点。不要让 `args` 中另一个路径、URL 或对象 ID 覆盖已授权目标。校验器检查字段和业务约束，应当快速、无副作用。执行器负责真正的动作和底层资源的一致性。
- 使用 `Access::Review` 或 `agent.request_review` 要求独立审批。操作员先读取 `host.review(&ticket)`，核对角色、请求编号、工具、资源和原始参数，再调用 `host.approve(&ticket)` 或 `host.reject(&ticket)`。审批绑定保存的动作，修改返回的副本没有效果。
- 校验在提交时执行一次，批准时重新执行。`host.replace_policy(new_policy)` 会先检查新配置，成功后撤销旧策略下所有排队和校验中的请求。恢复旧授权也不会复活旧票。配置无效则保留现行策略。
- `agent.cancel(request_id)` 可以取消排队或校验中的请求。进入 `Executing` 后无法撤回实际动作。回调失败可能表示外部操作已发生，必须查清实际状态，不能换一个编号自动重试。

## 去重与生命周期

同一个宿主及其克隆按 `(角色, 请求 ID)` 去重，不按参数内容去重。宿主应为同一业务操作保留原始 ID。每次重试生成新 ID 会被视为新请求。对隔离程序提供的 ID，也要结合业务对象做幂等控制。

默认每个宿主最多保留 4,096 个已占用请求编号。`builder.capacity(n)` 可以调整上限。记录满后拒绝新请求，不会淘汰旧记录后静默重放。单个参数的 JSON 编码上限 256 KiB，待审参数总计 8 MiB。审批一小时过期。校验失败、拒绝、取消和执行失败都会消耗已经占用的编号。使用 `host.status(role, id)` 查看当前宿主记录的状态。

需要跨重启或多进程去重时，在构建前调用 `builder.receipt_dir(private_dir)?`。该目录必须已存在、仅由可信宿主管理，文件系统需要支持原子独占创建。首次通过身份和权限检查后，SDK 在调用业务校验器前用角色与请求 ID 的摘要创建空白占用文件。文件中没有参数、审批正文或执行结果。目录不可用时拒绝请求，已有占用不会自动清理。

待审队列和执行结果不跨重启恢复。若宿主在占用编号后崩溃，原编号仍被保留。宿主需要自行对账并制定留存策略。SDK 不保证跨数据库或外部服务的分布式事务，也不能撤销已经提交到第三方的操作。

## 可选 Windows 隔离

进程内 API 适合可信应用处理不可信输入。如果外部程序本身可以直接调用系统，在依赖中启用 `features = ["sandbox"]`，并由宿主调用 `jig_sdk::sandbox::run(&agent, program, args, timeout_secs)`。仅接受宿主选择的独立 Windows EXE，其他平台返回 `isolation_failed`，不会退回普通启动。程序必须兼容受限环境，只能依赖系统可用的 DLL。

隔离子进程每次向标准输出写一行 UTF-8 请求并刷新，再读标准输入的一行应答。每行最多 512 KiB（含换行），每次启动最多 128 帧。每条请求都需要四个字段。

```json
{"request_id":"edit-7","tool":"publish","resource":"posts/first","args":"A new draft"}
```

自定义工具在此通道**一律等待宿主审批**，包括原本为 `Allow` 的动作。子进程只收到 `{"status":"pending"}` 或带有固定原因码的拒绝结果。审批编号和执行结果仅向宿主提供。宿主使用 `host.pending()` 检查请求。进程失败或超时不会自动撤销此前已进入待审队列的请求。

这个协议与完整 Jig 程序中面向内置工具的两字段协议不同。Windows 进程限制只适用于通过该入口新建的兼容程序。独立 SDK 不能代理其他进程或限制可信宿主回调自行发起的系统操作。

## 验收

```powershell
cargo test --locked -p jig-sdk --no-default-features
cargo test --locked -p jig-sdk --features sandbox
cargo tree --locked -p jig-sdk --no-default-features -e normal --depth 1
```

0.11 的[跨语言验收](../../docs/sdk-protocol.md#验收与复现)增加了三种语言共用的决策用例和子进程协议测试。

0.10 于 2026-12-22 在 Windows 11 x64 验证了独立 SDK 默认配置的 22 项测试。启用沙箱后另有 5 项测试通过，包括 3 项真实进程测试。当时的 Rust 工作区共 88 项测试通过，另有 7 项桌面原生层回归通过。

验收通过宿主计数器、独立进程、临时文件和实际受限子进程检查执行次数。覆盖资源越权、校验失败、审批中取消、策略撤销、并发重试、回调异常、重启去重，以及隔离通道的身份伪造和超时。可查阅[执行契约](tests/contract.rs)、[生命周期](tests/lifecycle.rs)和[隔离进程测试](tests/sandbox.rs)。

Jig 自有代码使用 [MITNC-1.0](../../LICENSE)。
