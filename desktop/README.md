# Jig desktop 0.7.0

## Run the Windows release

Use 64-bit Windows with the WebView2 Runtime and Python 3.10 or newer. Keep `Jig.exe` and `WebView2Loader.dll` in the same directory. The executable contains the native shell and frontend. Install the matching `jig-toolguard` Python package separately.

For a release directory with the Python wheel beside the desktop folder, open PowerShell in the desktop folder and run the following commands once.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install ..\jig_toolguard-0.7.0-py3-none-any.whl
```

Start Jig in the same PowerShell session as the interpreter setting.

```powershell
$env:JIG_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
.\Jig.exe
```

You can use another environment with the matching package installed. Set `JIG_PYTHON` to its absolute executable path. Otherwise the shell checks the active virtual environment, the source checkout's `.venv` in debug builds, and the system path. The bridge runs in Python isolated mode. Set `JIG_SKILLS_DIR` to an absolute path to select custom skills.

## Tasks and approvals

Each send starts a separate task. By default the app runs offline, including when the environment or legacy settings contain a key. With the bundled skills, a normal offline demonstration loads 11 roles and completes four steps with a visible `[Mock]` result.

- Check a step before sending to pause for approval immediately before that step. Several steps can require review.
- The progress area receives completed nodes as the SDK produces them. It does not expose a system shell.
- Approve to continue the saved plan, or reject to stop subsequent steps. When recovery requests human input, enter a replacement answer before approving.
- Pending decisions survive restarts. Use the same data directory and the same offline or connected mode when resuming. After a restart, explicitly re-enable a key for connected runs.
- Stop terminates the local worker. A provider request that has already left the machine cannot be recalled. Check the outcome before resubmitting.

The default task directory is the platform's local app-data directory for `com.tree-sop.desktop`. Set `JIG_DESKTOP_DATA_DIR` to an absolute path to use a different workspace. Repository scanning is disabled for desktop tasks.

## Credentials and MCP

A new DeepSeek key stays in the current desktop process and is sent to the Python worker only for an explicit task. Switching to offline mode or exiting drops it. Connected requests use the official DeepSeek endpoint and may incur charges. A legacy plaintext key in `~/.tree-sop/config.json` must be explicitly selected. The interface supports deleting it and never returns its value to the WebView.

Save the full MCP Streamable HTTP URL, usually ending in `/mcp`. Saving writes the local address book only. Choose the connection check to initialize the server and list its tools. Select a tool, review its input schema, supply a JSON object and explicitly invoke it. Remote servers require HTTPS and a separate bearer token. The desktop does not forward the model key to MCP. Tool calls can have external effects and may incur charges.

## Build and verify from a source checkout

Install Node.js with npm, a Rust toolchain with Cargo and the corresponding Windows build tools. MSVC builds need Microsoft C++ tooling. GNU builds need MinGW with a resource compiler and require the WebView2 loader beside the resulting executable.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
$env:JIG_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $env:JIG_PYTHON -m pytest tests/test_desktop_bridge.py
Set-Location desktop
npm ci
npm run build
npm run tauri -- build --no-bundle --ci
npm run test:native -- .\src-tauri\target\release\tree-sop-desktop.exe
```

Use the path printed by Tauri if Cargo places the binary elsewhere. The native test requires PowerShell 7 and an interactive Windows desktop. It uses Windows UI Automation on the spawned process, a disposable user profile and a loopback MCP fixture. It checks loading, progress, cross-process approval, rejection, cancellation and one explicit tool invocation without calling a model. Set `JIG_SMOKE_OUTPUT` to an absolute directory to capture window-only screenshots.
