# Jig desktop

The Tauri app requires a local Python environment with the matching Jig package installed. The native bundle currently ships the web UI and Rust shell. Python and the model runtime are separate.

## Run from a Windows checkout

Install Python 3.10 or newer, Node.js with npm, a Rust toolchain with Cargo, the Microsoft C++ build tools and WebView2. From the repository root, use PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
$env:JIG_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
Set-Location desktop
npm ci
npm run tauri dev
```

Set `JIG_PYTHON` to an absolute executable path. Otherwise the shell checks the active virtual environment, the source checkout's `.venv` in debug builds, and then the system path. Set `JIG_SKILLS_DIR` to an absolute directory for custom skills. Requests run in the app's local data directory, with repository scanning disabled.

## Check each layer

| Check | Command | What it verifies |
| --- | --- | --- |
| Python bridge | `.\.venv\Scripts\python.exe -m pytest tests/test_desktop_bridge.py` from the root after installing test dependencies | JSON input and output, offline execution, command registration and configuration isolation |
| Frontend | `npm run build` from `desktop` | TypeScript checking and production assets |
| Native build | `npm run tauri build` from `desktop` | Rust compilation and native packaging |

To check the packaged app, launch it with the intended Python interpreter, refresh skills and submit a short offline request. The default bundle lists 11 skills. A successful offline demonstration shows the mock status and the four finished steps. A missing Python package should produce a visible error and no fabricated skill list.

## Execution and credentials

Each request is independent. The app starts offline, even if the environment or the legacy configuration contains a key. The key entered in Settings stays in the desktop process for the current session. Switching to offline mode or exiting drops it. Enabling a key allows subsequent requests to use the official DeepSeek endpoint and may incur charges.

The old `~/.tree-sop/config.json` file may contain a plaintext credential. The interface shows whether a stored key exists and lets you explicitly use it for this session or permanently clear it. Existing keys are never returned to the WebView.

The MCP address book stores entries locally. Adding an address does not contact a server or execute a command. The status area shows the final SDK result, completed steps and execution ID. The current client has no interactive shell, live event stream or built-in approval controls.
