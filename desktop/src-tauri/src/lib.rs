// SPDX-License-Identifier: LicenseRef-MITNC-1.0
use serde_json::{json, Value};
use std::{env, path::PathBuf, process::Stdio, time::Duration};
use tauri::{ipc::Channel, AppHandle, Manager, State};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::{oneshot, Mutex},
    time::timeout,
};

#[derive(Default)]
enum Credential {
    #[default]
    Offline,
    Session(String),
    Saved,
}

impl Credential {
    fn mode(&self) -> &'static str {
        match self {
            Self::Offline => "offline",
            Self::Session(_) => "session",
            Self::Saved => "saved",
        }
    }
}

// Serialize edits and executions to avoid overlapping config writes or key switches.
#[derive(Default)]
struct Session(Mutex<Credential>);

#[derive(Default)]
struct Control(Mutex<Option<oneshot::Sender<()>>>);

fn interpreter() -> Result<PathBuf, String> {
    if let Some(path) = env::var_os("JIG_PYTHON") {
        let path = PathBuf::from(path);
        return if path.is_absolute() && path.is_file() {
            Ok(path)
        } else {
            Err("JIG_PYTHON 应为 Python 解释器的绝对路径。".into())
        };
    }
    let relative = if cfg!(windows) { "Scripts/python.exe" } else { "bin/python" };
    if let Some(venv) = env::var_os("VIRTUAL_ENV") {
        let path = PathBuf::from(venv).join(relative);
        if path.is_absolute() && path.is_file() {
            return Ok(path);
        }
    }
    #[cfg(debug_assertions)]
    {
        let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../.venv").join(relative);
        if path.is_file() {
            return Ok(path);
        }
    }
    let executable = if cfg!(windows) { "python.exe" } else { "python3" };
    env::split_paths(&env::var_os("PATH").unwrap_or_default())
        .filter(|dir| dir.is_absolute())
        .map(|dir| dir.join(executable))
        .find(|path| path.is_file())
        .ok_or_else(|| "未找到 Python，请将 JIG_PYTHON 指向装有 Jig 的解释器。".into())
}

async fn bridge(app: &AppHandle, request: Value) -> Result<Value, String> {
    exchange(app, request, None).await
}

async fn exchange(app: &AppHandle, request: Value, progress: Option<Channel<Value>>) -> Result<Value, String> {
    let workdir = match env::var_os("JIG_DESKTOP_DATA_DIR") {
        Some(value) => PathBuf::from(value),
        None => app.path().app_local_data_dir().map_err(|_| "找不到应用数据目录。")?,
    };
    if !workdir.is_absolute() {
        return Err("JIG_DESKTOP_DATA_DIR 必须为绝对路径。".into());
    }
    std::fs::create_dir_all(&workdir).map_err(|_| "无法创建应用数据目录。")?;
    let input = serde_json::to_vec(&request).map_err(|_| "无法编码请求。")?;
    if input.len() > 1024 * 1024 {
        return Err("请求过大。".into());
    }
    let mut command = Command::new(interpreter()?);
    command
        .args(["-I", "-m", "jig.desktop_bridge"])
        .current_dir(workdir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    #[cfg(windows)]
    command.creation_flags(0x08000000); // CREATE_NO_WINDOW

    // Never interpolate user input in a command line or forward a Python traceback.
    let mut child = command.spawn().map_err(|_| "无法启动 Python，请检查 JIG_PYTHON。")?;
    let mut stdin = child.stdin.take().ok_or("无法打开引擎输入。")?;
    let stdout = child.stdout.take().ok_or("无法打开引擎输出。")?;
    let exchange = async move {
        stdin.write_all(&input).await.map_err(|_| "无法发送请求。")?;
        drop(stdin);
        let mut lines = BufReader::new(stdout.take(2 * 1024 * 1024 + 65536)).lines();
        let mut response = Value::Null;
        while let Some(line) = lines.next_line().await.map_err(|_| "引擎通信失败。")? {
            let mut frame: Value = serde_json::from_str(&line).map_err(|_| "引擎返回了无效数据。")?;
            if !response.is_null() {
                return Err("引擎返回了重复结果。".to_string());
            }
            if frame["progress"].is_object() {
                if let Some(channel) = &progress {
                    channel.send(frame["progress"].take()).map_err(|_| "无法传递进度。")?;
                }
            } else {
                response = frame;
            }
        }
        let status = child.wait().await.map_err(|_| "引擎进程异常。")?;
        if response.is_null() {
            return Err("请确认 JIG_PYTHON 对应的环境已安装当前版本的 jig-toolguard。".into());
        }
        if !status.success() || response["ok"] != true {
            return Err(response["error"].as_str().unwrap_or("引擎调用失败。").to_owned());
        }
        if !response["data"].is_object() {
            return Err("引擎返回内容不完整。".into());
        }
        Ok(response["data"].take())
    };
    timeout(Duration::from_secs(300), exchange).await
        .map_err(|_| "引擎超时，已停止等待。任务可能已发出，请勿重复提交。")?
}

async fn task(app: &AppHandle, key: &Credential, mut request: Value, progress: Option<Channel<Value>>) -> Result<Value, String> {
    request["mode"] = json!(key.mode());
    if let Credential::Session(value) = key {
        request["key"] = json!(value);
    }
    let control = app.state::<Control>();
    let (sender, receiver) = oneshot::channel();
    *control.inner().0.lock().await = Some(sender);
    let result = tokio::select! {
        response = exchange(app, request, progress) => response,
        _ = receiver => Err("已停止本地执行。已发送的请求无法撤回，请先核对状态。".into()),
    };
    control.inner().0.lock().await.take();
    result
}

#[tauri::command]
async fn stop_task(control: State<'_, Control>) -> Result<(), String> {
    let sender = control.inner().0.lock().await.take().ok_or("没有正在运行的任务。")?;
    sender.send(()).map_err(|_| "任务已结束。".into())
}

#[tauri::command]
async fn list_skills(app: AppHandle, state: State<'_, Session>) -> Result<Value, String> {
    let key = state.inner().0.lock().await;
    let mut data = bridge(&app, json!({"action": "list_skills"})).await?;
    data["key_mode"] = json!(key.mode());
    Ok(data)
}

#[tauri::command]
async fn run_pipeline(
    app: AppHandle,
    state: State<'_, Session>,
    prompt: String,
    approval_steps: Vec<String>,
    on_progress: Channel<Value>,
) -> Result<Value, String> {
    let key = state.inner().0.try_lock().map_err(|_| "引擎忙，请稍后再试。")?;
    task(&app, &key, json!({"action": "run_pipeline", "prompt": prompt,
          "stream": true, "approval_steps": approval_steps}), Some(on_progress)).await
}

#[tauri::command]
async fn decide_pending(
    app: AppHandle,
    state: State<'_, Session>,
    session_id: String,
    approve: bool,
    answer: Option<String>,
) -> Result<Value, String> {
    let key = state.inner().0.try_lock().map_err(|_| "引擎忙，请稍后再试。")?;
    task(&app, &key, json!({"action": "decide_pending", "session_id": session_id,
          "approve": approve, "answer": answer}), None).await
}

#[tauri::command]
async fn mcp_request(
    app: AppHandle,
    state: State<'_, Session>,
    name: String,
    origin: String,
    token: Option<String>,
    tool: Option<String>,
    arguments: Option<Value>,
) -> Result<Value, String> {
    // The model credential is never included in an MCP operation.
    let _guard = state.inner().0.try_lock().map_err(|_| "引擎忙，请稍后再试。")?;
    bridge(&app, json!({"action": "mcp_request", "name": name, "origin": origin,
                        "token": token, "tool": tool, "arguments": arguments})).await
}

#[tauri::command]
async fn set_key_mode(
    state: State<'_, Session>,
    mode: String,
    value: Option<String>,
) -> Result<String, String> {
    let mut key = state.inner().0.lock().await;
    *key = match mode.as_str() {
        "offline" => Credential::Offline,
        "saved" => Credential::Saved,
        "session" => {
            let value = value.unwrap_or_default();
            if value.is_empty() || value.len() > 4096 || !value.bytes().all(|b| b.is_ascii_graphic()) {
                return Err("请输入有效密钥。".into());
            }
            Credential::Session(value)
        }
        _ => return Err("未知密钥模式。".into()),
    };
    Ok(key.mode().to_owned())
}

#[tauri::command]
async fn clear_saved_key(app: AppHandle, state: State<'_, Session>) -> Result<Value, String> {
    let mut key = state.inner().0.lock().await;
    let mut data = bridge(&app, json!({"action": "clear_saved_key"})).await?;
    if matches!(*key, Credential::Saved) {
        *key = Credential::Offline;
    }
    data["key_mode"] = json!(key.mode());
    Ok(data)
}

#[tauri::command]
async fn add_mcp_server(
    app: AppHandle,
    state: State<'_, Session>,
    name: String,
    url: String,
) -> Result<Value, String> {
    let _guard = state.inner().0.lock().await;
    bridge(&app, json!({"action": "add_mcp_server", "name": name, "url": url})).await
}

#[tauri::command]
async fn remove_mcp_server(
    app: AppHandle,
    state: State<'_, Session>,
    name: String,
) -> Result<Value, String> {
    let _guard = state.inner().0.lock().await;
    bridge(&app, json!({"action": "remove_mcp_server", "name": name})).await
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .manage(Session::default())
        .manage(Control::default())
        .invoke_handler(tauri::generate_handler![
            list_skills, run_pipeline, stop_task, decide_pending, mcp_request,
            set_key_mode, clear_saved_key, add_mcp_server, remove_mcp_server
        ])
        .run(tauri::generate_context!())
        .expect("启动 Jig 桌面应用失败");
}
