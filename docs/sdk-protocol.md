# Jig 0.12.0 跨语言工具接入

让应用保管真正能写文件、调服务或调用 MCP 的函数。给模型的工具分发器只持有绑定身份的 `Agent`。需要审批时，可信操作员读取保存的请求，在应用自己的管理界面批准或驳回。模型输出不能选择身份、变更策略或批准自己。

| 使用方式 | 安装与示例 | 执行位置 |
| --- | --- | --- |
| Rust | [本地路径依赖](../crates/jig-sdk/README.md) 和 [示例](../examples/custom_sdk.rs) | 在本进程调用 `jig_sdk::Firewall` |
| Python 3.10+ | [安装 `sdk/`](https://github.com/luyi14-bits/jig/tree/sdk/python/sdk) · [工具和 MCP 示例](https://github.com/luyi14-bits/jig/tree/sdk/python/sdk/examples) | 同步应用回调，Rust 子进程管理策略和审批 |
| Node.js 20+ | [安装与 TypeScript 声明](https://github.com/luyi14-bits/jig/tree/sdk/typescript) · [示例](https://github.com/luyi14-bits/jig/tree/sdk/typescript/examples) | 支持异步应用回调，Rust 子进程管理策略和审批 |

## 何时需要隔离

若 Agent 脚本能调用操作系统，请在可信宿主中调用 [`run_isolated` 或 `runIsolated`](sandbox.md#python-和-nodejs-脚本)，把脚本作为独立进程启动。普通 `bind` 适用于可信程序中的工具分发器。切勿先把不受信任的代码加载进宿主进程。0.12 的宿主和双方语言包应一起升级。

## 准备私有宿主

在 `main` 检出目录执行以下 PowerShell 命令。使用 Rust 1.89 或更新版本。若指定过 `CARGO_TARGET_DIR`，请按实际产物调整路径。

```powershell
cargo build --release --locked -p jig-sdk-host
$env:JIG_SDK_HOST = (Resolve-Path ./target/release/jig-sdk-host.exe).Path
& $env:JIG_SDK_HOST --version
```

两套绑定要求 `jig-sdk-host 0.12.0`，也可通过 Python 的 `host_path` 或 TypeScript 的 `hostPath` 提供可信绝对路径。在其他系统上自行构建本机程序，去掉 `.exe`。本版实际验收平台为 Windows x64。没有自动下载，也无需开放网络端口。

- **先固定资源。** 对每个允许的角色、工具、资源三元组授予 `allow` 或 `review`。缺少授予时拒绝。将 `posts/first` 这样的逻辑名映射到宿主选定的具体目标。校验回调必须无副作用，并检查参数不能更换目标。
- **只在执行回调里发起调用。** MCP 适配器接收已解析的 `tools/call`，把登记的工具名映射到固定动作。连接、认证及服务端仍由原有 MCP 客户端负责。请求 ID 由可信宿主分配。未命中映射、进程异常或审批失败时禁止再走直连路径。
- **核对后审批。** `review` 和 `pending` 返回快照。批准会重新校验原动作，消费一次性票据。替换策略会撤销旧票据。票据在一小时后过期。每个子进程串行处理请求，取消只对到达时仍未执行的待审批请求有效。长时间运行的回调应自行设置超时。不要在回调中等待同一宿主处理另一个请求。
- **区分失败与未执行。** 在收到 `execute` 前断线不会派发。执行开始后断线、回调失败或返回值无法序列化，都可能已产生外部效果。先核实目标状态，再决定如何恢复。SDK 不自动重试或重启。可配置专用的现有私有绝对目录 `receipt_dir` 或 `receiptDir`，让不同进程共享角色和请求 ID 的占用记录。记录在校验前创建，即使失败也保留。它不保存待审批动作或返回结果。默认仅在单次会话内去重。
- **系统权限另行控制。** 同一 Python 或 Node 进程中的任意代码仍可能直接操作系统。不要将私有管道、管理对象、原始工具或凭据交给不受信任的代码。对可直接访问系统的独立 Windows 程序，另见[受限进程入口与覆盖范围](sandbox.md)。

## 私有协议 v1

此接口供可信 SDK 和它独占的子进程使用，拥有管道即拥有管理权限。每行是一个 UTF-8 JSON 对象，以换行符结束。请求包含 `v: 1`、从 1 连续递增的整数 `seq` 和 `op`。回复包含相同的 `v`、`seq` 以及 `event`。在当前请求结束前不允许发送下一条请求。未知字段、重复键、错序、截断、超限或阶段错误会终止会话。

```json
{"v":1,"seq":1,"op":"init","roles":["editor"],"tools":["draft"],"grants":[{"role":"editor","tool":"draft","resource":"posts/first","access":"review"}]}
{"v":1,"seq":1,"event":"result","status":"ready","version":"0.12.0"}
```

| 操作 | 请求字段 | 成功结果 |
| --- | --- | --- |
| `init` | `roles`、`tools`、`grants`，可省略 `receipt_dir` 和正整数 `capacity` | `ready` 与 `version`，只允许一次 |
| `capabilities` | 无 | `capabilities` 与 `backend`、`runtimes`。只表明已编译的后端，启动时仍须验证 |
| `isolate` | `role`、`runtime`、`executable`、`script`、`args`、`files`、`timeout_secs` | `isolated` 与 `isolation`、`exit_code`、`requests`、本轮 `reviews` |
| `submit` | `role`、`request_id`、`action`，可选 `force_review` | `pending` 与 `ticket` 或 `executed` 与 `output` |
| `review`、`pending` | 前者带 `ticket`，后者不带参数 | `review` 与 `review`，或 `pending_list` 与 `reviews` 数组 |
| `approve`、`reject` | `ticket` | `executed` 与 `output`，或 `rejected` |
| `cancel`、`status` | `role`、`request_id` | `cancelled`，或 `state` 与小写状态名 |
| `replace_policy` | `grants` | `updated`，整批成功后生效 |
| `close` | 无 | `closed` 并退出。关闭输入流也可结束会话 |

`isolate` 使用宿主指定的身份和文件清单。每个文件含 `source` 和 `target`。可能发生多次 `validate`，从不发出 `execute`。语言 SDK 按角色、授权、已校验的动作副本、票据和版本核对本轮返回的审批记录。宿主随后单独调用 `approve`。脚本通过另一对管道通信，只能收到 `pending` 或 `denied`。失败时不得将原脚本交给常规解释器重试。

动作包含 `tool`、`resource`、`args`。审批快照包含动作、角色、请求 ID、票据和策略版本 `revision`。`submit` 和 `approve` 可能在最终回复前按顺序发出以下回调，SDK 以本次请求的同一个序号答复。

1. `event=validate` 携带原动作。应用以 `op=validated` 和布尔值 `ok` 作答。
2. 只有通过校验并授权后才会发出 `event=execute`。SDK 检查动作和已校验的快照一致，再派发一次。回复 `op=completed`、`ok` 和 JSON `output`。回调失败用 `false` 和 `null`，不发送异常文本。
3. 最后一帧为 `event=result` 或 `event=error`。错误只返回稳定的 [`code`](../crates/jig-sdk/src/error.rs)。两端还会在本地报告传输错误，如 `unavailable` 或 `protocol_error`。

输入帧含换行上限 1 MiB，输出帧含换行上限 16 MiB。单项参数序列化上限 256 KiB，待审批参数共计上限 8 MiB。容量默认 4096 个请求 ID，满后拒绝新请求。跨语言数据使用普通 JSON、有限数和 JavaScript 安全范围内的整数。大整数标识请用字符串。

## 验收与复现

[共享用例](../checks/decisions.json)逐项检查越权、非法参数、取消、驳回、审批、重复提交、直接授权、强制审批、策略撤销和撤销后的拒绝。Rust 直接嵌入测试检查回调次数，Python 和 Node 检查真实临时文件内容。随后 Python 批准一个 MCP 请求，Node 用同一回执目录重复该请求，必须得到 `duplicate_request`。新请求经过审批仍可执行。

0.11 基线于 2026-12-22 在 Windows x64 使用 Rust 1.100.1、Python 3.12.16、Node.js 24.24.0 和 TypeScript 5.9.3 验收。三种语言在相同的 10 组输入上均只放行两次写入，重放没有增加写入。独立 MCP 1.30.0 服务和本机 HTTP 工具分别由 Python 和 TypeScript 接入。两端在待审和驳回时都没有收到调用，批准后都只收到一次。Rust 工作区 105 项测试和桌面原生层 7 项测试通过，工作区测试含本地 Qwen 模型与 MCP、A2A 互操作。

0.12 另在同一 Windows 环境验证了 Python 和 Node.js 的原生系统访问限制、两个宿主交叉启动解释器、受限进程超时和协议断线，详见[测试矩阵](sandbox.md#隔离验收)。

从 `main` 根目录运行。示例假设已按上文设置 `JIG_SDK_HOST`，两个 SDK 分支分别检出在同级目录 `jig-python` 和 `jig-typescript`，本机装有 Python、Node 和 npm。

```powershell
cargo test --release --locked -p jig-sdk --test bindings
cargo test --release --locked -p jig-sdk-host --test wire
$check = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $check | Out-Null
Copy-Item ./checks $check -Recurse
python -m venv "$check/venv"
& "$check/venv/Scripts/python.exe" -m pip install ../jig-python/sdk
Push-Location ../jig-typescript
npm ci
npm pack --pack-destination $check
Pop-Location
npm install --prefix $check --ignore-scripts --no-audit --no-fund "$check/jig-firewall-sdk-0.12.0.tgz"
& "$check/venv/Scripts/python.exe" "$check/checks/verify.py"
& "$check/venv/Scripts/python.exe" "$check/checks/verify_isolation.py"
```

[协议测试](../crates/jig-sdk-host/tests/wire.rs)还直接启动编译产物，检查畸形帧、审批重验、拒绝和断线时的执行次数、正常与异常重启去重，以及超出 1 MiB 的待审批列表。完整工作区的模型和协议联调参见[验证说明](verification.md)。
