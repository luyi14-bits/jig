// SPDX-License-Identifier: LicenseRef-MITNC-1.0
use super::*;
use std::sync::{Arc, Mutex};
use tauri::{Manager, State, ipc::Channel};
#[derive(Clone)]
struct Shell(Arc<Mutex<Core>>);

async fn dispatch(
    state: State<'_, Shell>,
    action: impl FnOnce(&mut Core) -> Reply + Send + 'static,
) -> Reply {
    let core = state.inner().0.clone();
    // Blocking filesystem and model work must never run on the window event loop.
    tauri::async_runtime::spawn_blocking(move || {
        let mut core = core.try_lock().map_err(|_| "另一项请求仍在执行。")?;
        let mut result = action(&mut core);
        if !core.key.is_empty() {
            match &mut result {
                Ok(data) => redact(data, &core.key),
                Err(message) => *message = message.replace(&core.key, "[已隐藏]"),
            }
        }
        result
    })
    .await
    .map_err(|_| "原生任务异常结束，请查看审计记录。")?
}

#[tauri::command]
async fn snapshot(state: State<'_, Shell>) -> Reply {
    dispatch(state, |core| core.snapshot()).await
}

#[tauri::command]
async fn inspect_action(state: State<'_, Shell>, action: Action) -> Reply {
    dispatch(state, move |core| core.inspect(action)).await
}

#[tauri::command]
async fn execute_preview(state: State<'_, Shell>, ticket: u64) -> Reply {
    dispatch(state, move |core| core.execute(ticket)).await
}

#[tauri::command]
async fn decide_tool(state: State<'_, Shell>, id: String, approve: bool) -> Reply {
    dispatch(state, move |core| core.decide_tool(&id, approve)).await
}

#[tauri::command]
async fn decide_flow(
    state: State<'_, Shell>,
    session: String,
    review_id: String,
    approve: bool,
    answer: Option<String>,
) -> Reply {
    dispatch(state, move |core| {
        core.decide_flow(&session, &review_id, approve, answer.as_deref())
    })
    .await
}

#[tauri::command]
async fn run_workflow(
    state: State<'_, Shell>,
    prompt: String,
    steps: Vec<String>,
    on_step: Channel<String>,
) -> Reply {
    dispatch(state, move |core| {
        let engine = core.engine(steps)?;
        let result = engine.run_with_progress(&prompt, |name| {
            let _ = on_step.send(name.to_owned());
        })?;
        Ok(json!(result))
    })
    .await
}

#[tauri::command]
async fn configure_model(state: State<'_, Shell>, key: Option<String>, model: String) -> Reply {
    dispatch(state, move |core| core.configure(key, model)).await
}

pub fn run() {
    tauri::Builder::default()
        .setup(|app| {
            let path = app.path().app_local_data_dir()?.join("workspace");
            let core = Core::open(path).map_err(std::io::Error::other)?;
            app.manage(Shell(Arc::new(Mutex::new(core))));
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            snapshot,
            inspect_action,
            execute_preview,
            decide_tool,
            decide_flow,
            run_workflow,
            configure_model
        ])
        .run(tauri::generate_context!())
        .expect("无法启动 Jig Firewall");
}
