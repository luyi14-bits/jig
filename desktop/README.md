<!-- SPDX-License-Identifier: LicenseRef-MITNC-1.0 -->
# Jig Firewall 桌面版 0.8.0

**The first pre-execution Agent Firewall. Intercept before they act.**

Windows x64 便携版使用 Tauri 2 和 WebView2，原生程序直接链接 Jig Rust 引擎。无需安装 Python、Node 或 Rust 运行环境。请在已安装 Microsoft Edge WebView2 Runtime 的系统上，将 `Jig-Firewall.exe` 与 `WebView2Loader.dll` 保持在同一目录。便携版没有代码签名，也不包含安装器。

## 第一次使用

1. 在「执行前检查」选择编码工程师，保留「列目录」和路径 `.`。检查只返回判定。点击「确认执行」后，防火墙会重新核验，再读取工作区。
2. 选择「写入」，输入尚不存在的文件名和内容，检查后点击「提交审批」。在「待审批」核对角色、路径与全文。批准才会创建文件，拒绝会终止该请求。已有文件不会被覆盖。审批有效期为一小时。
3. 切换「命令」可验证拒绝策略。该入口不会启动终端。「角色权限」列出当前引擎允许的工具。桌面默认未注册 MCP 或 A2A 对端。
4. 在「工作流」勾选需要暂停的步骤。离线演示使用真实编排和审批，不调用模型或执行模型工具。任务暂停后，可在「待审批」核对任务摘要、阶段和工具参数，按原计划继续、拒绝或在故障时提交人工替代结果。
5. 在「审计记录」查看最近 100 条防火墙事件。预览不会提交执行请求，也不会生成审计事件。

## 数据与模型

- 工作区位于 `%LOCALAPPDATA%\com.jig.firewall\workspace`。所有动作使用相对路径，子目录层级用 `/` 分隔。工作区不是操作系统沙箱，不能拦截其他程序发起的动作。
- 工作区下的 `.jig` 保存审计记录、待批准动作及恢复检查点。待审批参数和任务内容可能包含本地明文，请保护该目录，避免在任务或文件内容里填写密钥。
- 默认离线，不读取环境变量中的模型密钥。「模型连接」使用界面显示的 DeepSeek 地址，模型 ID 可编辑。密钥仅在本次运行中使用，退出或切回离线后清除。启用在线模式不会主动测试服务。运行或恢复在线工作流会把任务及相关工具结果发往模型服务，可能产生费用。
- 重启后先恢复原模式和模型 ID，才会列出相应的任务。单独提交的本地动作使用独立审批。工作流中的工具请求只能由原工作流恢复。

## 源码构建与测试

从仓库的 `desktop` 目录运行以下命令。开发机需具备 Node.js、Rust 和 Tauri 2 的 Windows 构建工具。

```powershell
npm ci
npm test
npm run build
cargo test --manifest-path src-tauri/Cargo.toml --release --locked --lib
npm run tauri -- build --no-bundle --ci
```

`npm test` 使用 JSDOM 和模拟 IPC 检查 React 控件。Rust 测试在独立的临时目录运行真实引擎与文件操作。两组测试均不打开桌面窗口，也不调用付费模型。

如使用 x86_64-pc-windows-gnu 构建便携版，请提供与生成的 DLL 匹配的 Microsoft.Web.WebView2 NuGet 包。打包脚本会比较 DLL 哈希并提取原厂许可，输出至仓库的 `dist/desktop`。

```powershell
./scripts/package-windows.ps1 -WebView2Sdk "C:\packages\Microsoft.Web.WebView2.1.0.3650.58.nupkg"
```

Jig 自有代码使用 MIT + NO CLAUDE (MITNC-1.0)，详见 `LICENSE`。第三方依赖保留原许可，见 `THIRD-PARTY-NOTICES.txt` 及 WebView2 随附文件。
