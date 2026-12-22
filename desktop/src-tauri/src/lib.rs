// SPDX-License-Identifier: LicenseRef-MITNC-1.0
//! Native IPC keeps policy, executable actions and session-only credentials out of the browser.
#![forbid(unsafe_code)]

use jig::{
    engine::{Engine, RunOptions},
    firewall::{Action, Guard},
    skills,
};
use serde_json::{Value, json};
use std::path::PathBuf;

type Reply = Result<Value, String>;

#[cfg(test)]
mod tests;

struct Core {
    root: PathBuf,
    guard: Guard,
    preview: Option<(u64, Action)>,
    sequence: u64,
    key: String,
    model: String,
    endpoint: String,
}

impl Core {
    fn open(root: PathBuf) -> Result<Self, String> {
        std::fs::create_dir_all(&root).map_err(|_| "无法创建应用工作区。")?;
        let guard = Guard::open(&root)?;
        Ok(Self {
            root,
            guard,
            preview: None,
            sequence: 0,
            key: String::new(),
            model: RunOptions::default().model,
            endpoint: RunOptions::default().base_url,
        })
    }

    fn engine(&self, steps: Vec<String>) -> Result<Engine, String> {
        let options = RunOptions {
            live: !self.key.is_empty(),
            api_key: self.key.clone(),
            model: self.model.clone(),
            base_url: self.endpoint.clone(),
            tools: true,
            recovery: true,
            approval_steps: steps,
            ..RunOptions::default()
        };
        Engine::new(self.guard.clone(), options)
    }

    fn snapshot(&self) -> Reply {
        let roles: Vec<_> = skills::all()
            .iter()
            .map(|skill| {
                let tools = self.guard.tools_for(skill.name);
                let names: Vec<_> = tools
                    .iter()
                    .filter_map(|definition| {
                        definition.pointer("/function/name").and_then(Value::as_str)
                    })
                    .collect();
                json!({"name":skill.name,"description":skill.description,"tools":names})
            })
            .collect();
        let workflows = self.engine(vec![])?.pending()?;
        let actions = self.guard.pending()?;
        let standalone: Vec<_> = actions
            .iter()
            .filter(|item| item["session_id"].as_str().unwrap_or_default().is_empty())
            .collect();
        let pending: Vec<_> = workflows
            .iter()
            .map(|run| {
                // Give the reviewer the actual guarded arguments, never a hidden tool request.
                let operation = actions.iter().find(|a| {
                    a["session_id"].as_str() == Some(&run.session_id)
                        && run.pending_id.as_deref().is_some_and(|id| a["id"] == id)
                });
                json!({"run":run, "action":operation, "review_prompt":run.review_prompt,
                    "review_role":run.review_role})
            })
            .collect();
        Ok(json!({
            "version":env!("CARGO_PKG_VERSION"), "workspace":self.root,
            "roles":roles, "pending":standalone, "workflows":pending,
            "audit":self.guard.audit(100)?, "live":!self.key.is_empty(),
            "model":self.model,"endpoint":self.endpoint
        }))
    }

    fn inspect(&mut self, action: Action) -> Reply {
        self.preview = None;
        let result = self.guard.preview(&action);
        let ticket = if matches!(result.status.as_str(), "allowed" | "pending") {
            self.sequence = self
                .sequence
                .checked_add(1)
                .ok_or("请重启应用后重新检查。")?;
            self.preview = Some((self.sequence, action));
            Some(self.sequence)
        } else {
            None
        };
        Ok(json!({"ticket":ticket,"outcome":result}))
    }

    fn execute(&mut self, ticket: u64) -> Reply {
        if self.preview.as_ref().map(|p| p.0) != Some(ticket) {
            return Err("本次检查已过期或已经使用，请重新检查。".into());
        }
        let (_, action) = self.preview.take().ok_or("请先检查请求。")?;
        // execute re-evaluates the very same immutable action immediately before touching disk.
        let result = self.guard.execute(&action, None)?;
        Ok(json!(result))
    }

    fn decide_tool(&self, id: &str, approve: bool) -> Reply {
        let standalone = self.guard.pending()?.iter().any(|item| {
            item["id"] == id && item["session_id"].as_str().unwrap_or_default().is_empty()
        });
        if !standalone {
            return Err("该动作已处理或属于工作流，请刷新审批列表。".into());
        }
        Ok(json!(self.guard.resolve(id, approve)?))
    }

    fn decide_flow(
        &self,
        session: &str,
        review_id: &str,
        approve: bool,
        answer: Option<&str>,
    ) -> Reply {
        let engine = self.engine(vec![])?;
        let current = engine
            .pending()?
            .into_iter()
            .find(|run| run.session_id == session && run.review_id.as_deref() == Some(review_id))
            .ok_or("审批节点已更改，请刷新后再操作。")?;
        if answer.is_some() && (!current.takeover || !approve) {
            return Err("只有人工接管允许提交替代结果。".into());
        }
        if approve
            && let Some(id) = current.pending_id.as_deref()
            && !self
                .guard
                .pending()?
                .iter()
                .any(|a| a["id"] == id && a["session_id"] == session)
        {
            return Err("无法核对原始工具参数，请刷新审批列表。".into());
        }
        // The engine re-checks this exact reviewed checkpoint under its session lock.
        Ok(json!(
            engine.resume_reviewed(session, review_id, approve, answer)?
        ))
    }

    fn configure(&mut self, key: Option<String>, model: String) -> Reply {
        let key = key.unwrap_or_default();
        if key.len() > 4096 || !key.bytes().all(|b| b.is_ascii_graphic()) {
            return Err("密钥格式不正确。".into());
        }
        let model = model.trim();
        if model.is_empty() || model.len() > 128 || !model.bytes().all(|b| b.is_ascii_graphic()) {
            return Err("请输入有效的模型 ID。".into());
        }
        self.key = key;
        self.model = if self.key.is_empty() {
            // Offline checkpoints always use the same binding, even after an online session.
            RunOptions::default().model
        } else {
            model.to_owned()
        };
        Ok(json!({"live":!self.key.is_empty(),"model":self.model}))
    }
}

fn redact(value: &mut Value, key: &str) {
    match value {
        Value::String(s) => *s = s.replace(key, "[已隐藏]"),
        Value::Array(items) => items.iter_mut().for_each(|item| redact(item, key)),
        Value::Object(map) => map.values_mut().for_each(|item| redact(item, key)),
        _ => (),
    }
}

// The no-window test harness needs only the native controller. Do not link
// Tauri's GUI imports into its Windows console test executable.
#[cfg(not(test))]
mod shell;
#[cfg(not(test))]
pub use shell::run;
