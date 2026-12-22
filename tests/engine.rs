//! Actual loopback HTTP and filesystem effects. No external services or user credentials.
use jig::engine::{Engine, RunOptions};
use jig::firewall::{Guard, Policy};
use jig::skills;
use serde_json::{Value, json};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::thread;
use std::time::Duration;
use tempfile::TempDir;

const PM: &str = "Luyi14-pm-mentor";
const CODE: &str = "Luyi14-coding-ethics";

#[test]
fn mixed_scopes_and_modes_list_only_their_bound_sessions() {
    let tmp = TempDir::new().unwrap();
    let backend = Backend::new(vec![]);
    let build = |scope: &str, live: bool| {
        engine(
            &tmp,
            RunOptions {
                scope: scope.into(),
                live,
                approval_steps: vec!["pm-analysis".into()],
                ..backend.options()
            },
        )
    };
    let first = build("one", false);
    let second = build("two", false);
    let live = build("one", true);
    let a = first.run("first identity").unwrap();
    let b = second.run("second identity").unwrap();
    let c = live.run("live connection").unwrap();
    for (app, expected) in [(&first, &a), (&second, &b), (&live, &c)] {
        let list = app.pending().unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0].session_id, expected.session_id);
        assert_eq!(list[0].review_id, expected.review_id);
        assert_eq!(list[0].review_role.as_deref(), Some(PM));
        let wire = serde_json::to_value(&list[0]).unwrap();
        assert_eq!(wire["review_id"], expected.review_id.as_deref().unwrap());
        assert!(wire.get("review_role").is_none() && wire.get("review_prompt").is_none());
    }
    for app in [&second, &live] {
        assert!(
            app.resume_reviewed(&a.session_id, a.review_id.as_deref().unwrap(), true, None)
                .is_err()
        );
    }
    assert!(backend.sent().is_empty());
    let root = tmp.path().join(".jig/engine/checkpoints");
    let find = |id: &str| {
        std::fs::read_dir(&root)
            .unwrap()
            .flatten()
            .map(|entry| entry.path().join(format!("{id}.json")))
            .find(|p| p.is_file())
            .unwrap()
    };
    let original = find(&a.session_id);
    let foreign = find(&b.session_id);
    assert_ne!(original.parent(), foreign.parent());
    std::fs::copy(
        &foreign,
        original
            .parent()
            .unwrap()
            .join(foreign.file_name().unwrap()),
    )
    .unwrap();
    assert!(first.pending().is_err());
    assert_eq!(second.pending().unwrap().len(), 1);
    std::fs::write(find(&c.session_id), b"invalid checkpoint").unwrap();
    assert!(live.pending().is_err());
}

#[test]
fn stale_review_cannot_approve_a_second_tool_in_the_same_session() {
    let tmp = TempDir::new().unwrap();
    let initial = tool("Write", json!({"path":"first.txt","content":"first"}));
    let mut next = tool("Write", json!({"path":"second.txt","content":"second"}));
    next["choices"][0]["message"]["tool_calls"][0]["id"] = json!("call2");
    let backend = Backend::new(vec![initial, next]);
    let app = engine(
        &tmp,
        RunOptions {
            tools: true,
            ..backend.options()
        },
    );
    let first = app.run_skill(CODE, "prepare files").unwrap();
    assert_eq!(first.review_role.as_deref(), Some(CODE));
    let sid = &first.session_id;
    let old = first.review_id.as_deref().unwrap();
    let second = app.resume_reviewed(sid, old, true, None).unwrap();
    assert_eq!(second.status, "pending");
    assert_eq!(second.pending_step, first.pending_step);
    assert_ne!(second.review_id, first.review_id);
    assert!(app.resume_reviewed(sid, old, true, None).is_err());
    assert!(tmp.path().join("first.txt").exists());
    assert!(!tmp.path().join("second.txt").exists());
    let current = app.pending().unwrap().pop().unwrap();
    assert_eq!(current.review_id, second.review_id);
    assert_eq!(
        app.resume_reviewed(sid, current.review_id.as_deref().unwrap(), false, None)
            .unwrap()
            .status,
        "rejected"
    );
    assert_eq!(backend.sent().len(), 2);
}

#[test]
fn disabled_and_unadvertised_calls_are_audited_without_dispatch() {
    let tmp = TempDir::new().unwrap();
    let call = tool(
        "Write",
        json!({"path":"note.txt","content":"sensitive tool content"}),
    );
    let backend = Backend::new(vec![call.clone(), call]);
    let guard = Guard::open(tmp.path()).unwrap();
    for (role, enabled) in [(CODE, false), (PM, true)] {
        let app = Engine::new(
            guard.clone(),
            RunOptions {
                tools: enabled,
                ..backend.options()
            },
        )
        .unwrap();
        assert_eq!(app.run_skill(role, "make a note").unwrap().status, "failed");
    }
    let audit = guard.audit(20).unwrap();
    let tool_events: Vec<_> = audit
        .iter()
        .filter(|entry| entry["tool"] == "Write")
        .collect();
    assert_eq!(tool_events.len(), 2);
    assert!(tool_events.iter().all(|entry| entry["status"] == "denied"));
    assert!(
        !serde_json::to_string(&audit)
            .unwrap()
            .contains("sensitive tool content")
    );
    assert!(guard.pending().unwrap().is_empty());
    assert!(!tmp.path().join("note.txt").exists());
}

#[test]
fn paused_workflows_retain_later_gates_and_keep_review_text_out_of_json() {
    let tmp = TempDir::new().unwrap();
    let app = engine(
        &tmp,
        RunOptions {
            five_stage: true,
            approval_steps: vec!["plan".into(), "review".into()],
            ..RunOptions::default()
        },
    );
    let first = app.run("review release\npassword=demo-private").unwrap();
    assert_eq!(first.pending_step.as_deref(), Some("plan"));
    let restarted = engine(&tmp, RunOptions::default());
    let list = restarted.pending().unwrap();
    assert_eq!(list.len(), 1);
    let preview = list[0].review_prompt.as_ref().unwrap();
    assert!(preview.contains("review release") && !preview.contains("demo-private"));
    assert!(
        !serde_json::to_string(&list)
            .unwrap()
            .contains("review release")
    );
    let second = restarted
        .resume_reviewed(
            &first.session_id,
            first.review_id.as_deref().unwrap(),
            true,
            None,
        )
        .unwrap();
    assert_eq!(second.pending_step.as_deref(), Some("review"));
    assert_eq!(
        second.completed_steps,
        ["brainstorm", "plan", "code", "test"]
    );
    assert!(
        restarted
            .resume_reviewed(
                &first.session_id,
                first.review_id.as_deref().unwrap(),
                true,
                None
            )
            .is_err()
    );
    let result = restarted
        .resume_reviewed(
            &second.session_id,
            second.review_id.as_deref().unwrap(),
            true,
            None,
        )
        .unwrap();
    assert_eq!(result.completed_steps.len(), 5);
    assert!(result.review_prompt.is_none());
}

#[test]
fn concurrent_approvals_consume_only_the_original_ticket() {
    let tmp = TempDir::new().unwrap();
    let backend = Backend::new(vec![
        tool("Write", json!({"path":"once.txt","content":"exactly once"})),
        text("done"),
    ]);
    let app = engine(
        &tmp,
        RunOptions {
            tools: true,
            ..backend.options()
        },
    );
    let pending = app.run_skill(CODE, "write a note").unwrap();
    let barrier = Arc::new(std::sync::Barrier::new(4));
    let workers: Vec<_> = (0..4)
        .map(|_| {
            let app = app.clone();
            let (id, review) = (
                pending.session_id.clone(),
                pending.review_id.clone().unwrap(),
            );
            let barrier = barrier.clone();
            thread::spawn(move || {
                barrier.wait();
                app.resume_reviewed(&id, &review, true, None)
            })
        })
        .collect();
    let results: Vec<_> = workers
        .into_iter()
        .map(|join| join.join().unwrap())
        .collect();
    assert_eq!(
        results
            .iter()
            .filter(|item| matches!(item,Ok(result) if result.status=="completed"))
            .count(),
        1
    );
    assert_eq!(results.iter().filter(|item| item.is_err()).count(), 3);
    assert_eq!(backend.sent().len(), 2);
    assert_eq!(
        std::fs::read_to_string(tmp.path().join("once.txt")).unwrap(),
        "exactly once"
    );
}

#[cfg(windows)]
fn link_dir(target: &std::path::Path, path: &std::path::Path) -> std::io::Result<()> {
    use std::os::windows::process::CommandExt;
    // Directory junctions also exercise reparse-point detection on Windows
    // machines without the privilege required for symbolic links.
    let result = std::process::Command::new("powershell.exe")
        .creation_flags(0x08000000)
        .args(["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command",
            "New-Item -ItemType Junction -Path $env:JIG_LINK -Target $env:JIG_TARGET -ErrorAction Stop | Out-Null"])
        .env("JIG_LINK",path)
        .env("JIG_TARGET",target)
        .output()?;
    if !result.status.success() {
        return Err(std::io::Error::other("Unable to create test junction"));
    }
    Ok(())
}

#[test]
fn linked_engine_directory_and_checkpoint_are_refused() {
    #[cfg(unix)]
    use std::os::unix::fs::symlink as link_dir;
    let tmp = TempDir::new().unwrap();
    let outside = TempDir::new().unwrap();
    let guard = Guard::open(tmp.path()).unwrap();
    let directory = guard.state_dir().join("engine");
    link_dir(outside.path(), &directory).unwrap();
    assert!(Engine::new(guard.clone(), RunOptions::default()).is_err());
    assert_eq!(std::fs::read_dir(outside.path()).unwrap().count(), 0);
    #[cfg(unix)]
    std::fs::remove_file(&directory).unwrap();
    #[cfg(windows)]
    std::fs::remove_dir(&directory).unwrap();
    let app = Engine::new(
        guard,
        RunOptions {
            approval_steps: vec!["coding".into()],
            ..RunOptions::default()
        },
    )
    .unwrap();
    let result = app.run("work").unwrap();
    let partition = std::fs::read_dir(directory.join("checkpoints"))
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    let saved = outside.path().join("original");
    std::fs::rename(&partition, &saved).unwrap();
    link_dir(&saved, &partition).unwrap();
    assert!(app.pending().is_err());
    assert!(
        app.resume_reviewed(
            &result.session_id,
            result.review_id.as_deref().unwrap(),
            true,
            None
        )
        .is_err()
    );
    assert!(saved.join(format!("{}.json", result.session_id)).is_file());
}

struct Backend {
    address: String,
    calls: Arc<Mutex<Vec<(String, Value)>>>,
    stop: Arc<AtomicBool>,
    worker: Option<thread::JoinHandle<()>>,
}

impl Backend {
    fn new(responses: Vec<Value>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = format!("http://{}/v1", listener.local_addr().unwrap());
        listener.set_nonblocking(true).unwrap();
        let calls = Arc::new(Mutex::new(vec![]));
        let observed = calls.clone();
        let stop = Arc::new(AtomicBool::new(false));
        let quit = stop.clone();
        let worker = thread::spawn(move || {
            let mut replies = responses.into_iter();
            while !quit.load(Ordering::Acquire) {
                let Ok((mut stream, _)) = listener.accept() else {
                    thread::sleep(Duration::from_millis(2));
                    continue;
                };
                // Windows inherits the listener's nonblocking mode on accepted sockets.
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(3)))
                    .unwrap();
                let mut lines = BufReader::new(&stream);
                let mut request = String::new();
                lines.read_line(&mut request).unwrap();
                let mut count = 0;
                loop {
                    let mut header = String::new();
                    if lines.read_line(&mut header).unwrap() == 0 || header == "\r\n" {
                        break;
                    }
                    if let Some(length) =
                        header.to_ascii_lowercase().strip_prefix("content-length:")
                    {
                        count = length.trim().parse().unwrap();
                    }
                }
                let mut data = vec![0; count];
                lines.read_exact(&mut data).unwrap();
                observed
                    .lock()
                    .unwrap()
                    .push((request, serde_json::from_slice(&data).unwrap()));
                let reply = replies.next().unwrap_or_else(|| json!(400));
                let status = reply.as_u64().unwrap_or(200);
                let body = reply.to_string();
                write!(stream,"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len()).unwrap();
            }
        });
        Self {
            address,
            calls,
            stop,
            worker: Some(worker),
        }
    }

    fn options(&self) -> RunOptions {
        RunOptions {
            live: true,
            model: "local".into(),
            base_url: self.address.clone(),
            timeout_secs: 5,
            ..RunOptions::default()
        }
    }
    fn sent(&self) -> Vec<(String, Value)> {
        self.calls.lock().unwrap().clone()
    }
}

impl Drop for Backend {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        let result = self.worker.take().unwrap().join();
        if !thread::panicking() {
            result.unwrap();
        }
    }
}

fn engine(dir: &TempDir, config: RunOptions) -> Engine {
    Engine::new(Guard::open(dir.path()).unwrap(), config).unwrap()
}

fn text(output: &str) -> Value {
    json!({"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":output}}]})
}

fn tool(name: &str, args: Value) -> Value {
    json!({"choices":[{"finish_reason":"tool_calls","message":{"role":"assistant","content":null,
        "tool_calls":[{"type":"function","id":"call1","function":{"name":name,"arguments":args.to_string()}}]}}]})
}

fn task(body: &Value) -> Value {
    serde_json::from_str(body["messages"][1]["content"].as_str().unwrap()).unwrap()
}

#[test]
fn bundled_roles_and_offline_steps_are_explicit() {
    fn assert_sync<T: Clone + Send + Sync>() {}
    assert_sync::<Engine>();
    let tmp = TempDir::new().unwrap();
    assert_eq!(skills::all().len(), 11);
    for skill in skills::all() {
        assert!(skill.body.contains(skill.name) && !skill.description.is_empty());
        assert!(serde_json::to_value(skill).unwrap().get("body").is_none());
    }
    let backend = Backend::new(vec![]);
    let app = engine(
        &tmp,
        RunOptions {
            tools: true,
            live: false,
            ..backend.options()
        },
    );
    let mut progress = vec![];
    let result = app
        .run_with_progress("plan", |step| progress.push(step.to_owned()))
        .unwrap();
    assert_eq!(
        progress,
        ["pm-analysis", "spec-breakdown", "coding", "acceptance"]
    );
    assert_eq!(result.status, "mock");
    assert!(result.output.contains("[Mock]"));
    let full = engine(
        &tmp,
        RunOptions {
            five_stage: true,
            ..RunOptions::default()
        },
    );
    assert_eq!(
        full.run("plan").unwrap().completed_steps,
        ["brainstorm", "plan", "code", "test", "review"]
    );
    assert!(app.run("  ").is_err() && app.run_skill("missing", "plan").is_err());
    assert!(backend.sent().is_empty());
}

#[test]
fn real_http_stages_transfer_the_last_completed_handover() {
    let tmp = TempDir::new().unwrap();
    let backend = Backend::new(vec![
        text("requirements"),
        text("spec"),
        text("code"),
        text("accepted"),
    ]);
    let result = engine(&tmp, backend.options()).run("implement").unwrap();
    assert_eq!(result.status, "completed");
    assert_eq!(result.output, "accepted");
    let sent = backend.sent();
    assert_eq!(sent.len(), 4);
    for ((path, body), previous) in sent.iter().zip(["", "requirements", "spec", "code"]) {
        assert!(path.starts_with("POST /v1/chat/completions "));
        assert_eq!(task(body)["request"], "implement");
        assert_eq!(task(body)["previous_handover"], previous);
        assert!(body.get("tools").is_none());
    }
}

#[test]
fn human_approval_survives_restart_and_is_scope_bound() {
    let tmp = TempDir::new().unwrap();
    let config = RunOptions {
        scope: "tenant:user".into(),
        approval_steps: vec!["coding".into()],
        ..RunOptions::default()
    };
    let run = engine(&tmp, config.clone()).run("plan").unwrap();
    assert_eq!(run.status, "pending");
    assert_eq!(run.completed_steps, ["pm-analysis", "spec-breakdown"]);
    let sid = &run.session_id;
    let wrong = engine(
        &tmp,
        RunOptions {
            scope: "other".into(),
            ..config.clone()
        },
    );
    assert!(
        wrong
            .resume_reviewed(sid, run.review_id.as_deref().unwrap(), true, None)
            .is_err()
    );
    assert!(wrong.pending().unwrap().is_empty());
    let restarted = engine(&tmp, config);
    assert_eq!(
        restarted.pending().unwrap()[0].pending_step.as_deref(),
        Some("coding")
    );
    assert!(
        restarted
            .resume_reviewed(
                sid,
                run.review_id.as_deref().unwrap(),
                true,
                Some("not a normal approval")
            )
            .is_err()
    );
    let done = restarted
        .resume_reviewed(sid, run.review_id.as_deref().unwrap(), true, None)
        .unwrap();
    assert_eq!(done.status, "mock");
    assert_eq!(done.completed_steps.len(), 4);
    assert!(
        restarted
            .resume_reviewed(sid, run.review_id.as_deref().unwrap(), true, None)
            .is_err()
    );
    let no = restarted.run_skill(CODE, "named skill").unwrap();
    assert_eq!(
        restarted
            .resume_reviewed(
                &no.session_id,
                no.review_id.as_deref().unwrap(),
                false,
                None
            )
            .unwrap()
            .status,
        "rejected"
    );
}

#[test]
fn one_reassignment_then_explicit_takeover_when_backends_fail() {
    let tmp = TempDir::new().unwrap();
    let backend = Backend::new(vec![
        json!(503),
        json!(503),
        text("replacement"),
        json!(503),
        json!(503),
        json!(503),
    ]);
    let options = RunOptions {
        recovery: true,
        tools: true,
        ..backend.options()
    };
    let app = engine(&tmp, options.clone());
    let replacement = app.run_skill(PM, "work").unwrap();
    assert_eq!(replacement.status, "completed");
    assert_eq!(replacement.reassignments[PM], "Luyi14-trinity-mentors");
    assert!(backend.sent()[2].1.get("tools").is_none());
    let pending = app.run_skill(PM, "more work").unwrap();
    assert!(pending.takeover);
    let restarted = engine(&tmp, options);
    assert!(
        restarted
            .resume_reviewed(
                &pending.session_id,
                pending.review_id.as_deref().unwrap(),
                true,
                None
            )
            .is_err()
    );
    let result = restarted
        .resume_reviewed(
            &pending.session_id,
            pending.review_id.as_deref().unwrap(),
            true,
            Some("human handover"),
        )
        .unwrap();
    assert_eq!(result.output, "human handover");
    assert_eq!(result.reassignments[PM], "human");
    assert_eq!(backend.sent().len(), 6);
}

#[test]
fn model_tool_waits_for_bound_approval_and_continues_once() {
    let tmp = TempDir::new().unwrap();
    let backend = Backend::new(vec![
        tool("Write", json!({"path":"answer.txt","content":"verified"})),
        text("done"),
    ]);
    let options = RunOptions {
        tools: true,
        ..backend.options()
    };
    let waiting = engine(&tmp, options.clone())
        .run_skill(CODE, "write a report")
        .unwrap();
    let path = tmp.path().join("answer.txt");
    assert_eq!(waiting.status, "pending");
    assert!(!path.exists());
    let guard = Guard::open(tmp.path()).unwrap();
    assert!(
        guard
            .resolve(waiting.pending_id.as_ref().unwrap(), true)
            .is_err()
    );
    let resumed = engine(&tmp, options);
    let result = resumed
        .resume_reviewed(
            &waiting.session_id,
            waiting.review_id.as_deref().unwrap(),
            true,
            None,
        )
        .unwrap();
    assert_eq!(result.status, "completed");
    assert_eq!(std::fs::read_to_string(path).unwrap(), "verified");
    assert!(
        resumed
            .resume_reviewed(
                &waiting.session_id,
                waiting.review_id.as_deref().unwrap(),
                true,
                None
            )
            .is_err()
    );
    let sent = backend.sent();
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[1].1["messages"][3]["tool_call_id"], "call1");
    assert_eq!(sent[1].1["messages"][3]["role"], "tool");
}

#[test]
fn refusal_and_interrupted_continuation_never_trigger_replay() {
    let tmp = TempDir::new().unwrap();
    let call = tool("Write", json!({"path":"answer.txt","content":"effect"}));
    let backend = Backend::new(vec![call.clone(), call.clone(), call, json!(503)]);
    let app = engine(
        &tmp,
        RunOptions {
            tools: true,
            recovery: true,
            ..backend.options()
        },
    );
    assert_eq!(app.run_skill(PM, "work").unwrap().status, "failed");
    let pending = app.run_skill(CODE, "work").unwrap();
    assert_eq!(
        app.resume_reviewed(
            &pending.session_id,
            pending.review_id.as_deref().unwrap(),
            false,
            None
        )
        .unwrap()
        .status,
        "rejected"
    );
    assert!(!tmp.path().join("answer.txt").exists());
    let pending = app.run_skill(CODE, "work").unwrap();
    let failed = app
        .resume_reviewed(
            &pending.session_id,
            pending.review_id.as_deref().unwrap(),
            true,
            None,
        )
        .unwrap();
    assert_eq!(failed.status, "failed");
    assert!(tmp.path().join("answer.txt").is_file());
    assert!(app.pending().unwrap().is_empty());
    assert_eq!(backend.sent().len(), 4);
}

#[test]
fn model_policy_and_no_partial_success() {
    let tmp = TempDir::new().unwrap();
    let mut truncated = text("partial");
    truncated["choices"][0]["finish_reason"] = json!("length");
    let mut missing = text("bad");
    missing["choices"][0]["finish_reason"] = Value::Null;
    let backend = Backend::new(vec![truncated, missing, text("  "), json!(401)]);
    let mut policy = Policy::default();
    policy.deny.insert("Model".into());
    let app = Engine::new(
        Guard::with_policy(tmp.path(), policy).unwrap(),
        backend.options(),
    )
    .unwrap();
    assert_eq!(app.run("blocked").unwrap().status, "failed");
    assert!(backend.sent().is_empty());
    let app = engine(
        &tmp,
        RunOptions {
            recovery: true,
            ..backend.options()
        },
    );
    for _ in 0..4 {
        assert_eq!(app.run_skill(PM, "test").unwrap().status, "failed");
    }
    assert_eq!(backend.sent().len(), 4);
}

#[test]
fn summary_is_redacted_and_only_recalled_in_the_same_scope_and_role() {
    let tmp = TempDir::new().unwrap();
    let mut partial = text("untrusted unfinished summary");
    partial["choices"][0]["finish_reason"] = json!("length");
    let backend = Backend::new(vec![
        text("Booking ticket is blue.\nAPI_KEY=private-input"),
        text("Booking ticket is blue.\npassword=private-output"),
        text("different customer"),
        text("different role"),
        text("result"),
        partial,
    ]);
    let config = RunOptions {
        scope: "tenant:one".into(),
        recall: true,
        auto_summary: true,
        summary_model: "flash".into(),
        ..backend.options()
    };
    let old = engine(&tmp, config.clone())
        .run_skill(PM, "booking ticket")
        .unwrap();
    assert_eq!(old.status, "completed");
    let reader = RunOptions {
        auto_summary: false,
        ..config.clone()
    };
    let other = engine(
        &tmp,
        RunOptions {
            scope: "tenant:two".into(),
            ..reader.clone()
        },
    );
    other.run_skill(PM, "booking ticket").unwrap();
    engine(&tmp, reader)
        .run_skill(CODE, "booking ticket")
        .unwrap();
    engine(&tmp, config)
        .run_skill(PM, "booking ticket")
        .unwrap();
    let calls = backend.sent();
    assert_eq!(calls.len(), 6);
    assert_eq!(calls[1].1["model"], "flash");
    assert!(!calls[1].1.to_string().contains("private-input"));
    for index in [2, 3] {
        assert_eq!(task(&calls[index].1)["prior_notes"], json!([]));
    }
    let notes = task(&calls[4].1)["prior_notes"].to_string();
    assert!(notes.contains("Booking ticket is blue"));
    assert!(!notes.contains("private-output"));
    let history = tmp.path().join(".jig/engine/history");
    let mut all = String::new();
    for dir in std::fs::read_dir(history).unwrap().flatten() {
        for row in std::fs::read_dir(dir.path()).unwrap().flatten() {
            all.push_str(&std::fs::read_to_string(row.path()).unwrap());
        }
    }
    assert!(!all.contains("private-input") && !all.contains("private-output"));
    assert!(!all.contains("untrusted unfinished summary"));
    assert!(all.contains("result"));
}

#[test]
fn embedding_endpoint_and_gate_reject_off_topic_or_invalid_output() {
    let tmp = TempDir::new().unwrap();
    let x = json!({"data":[{"embedding":[1.,0.]}]});
    let y = json!({"data":[{"embedding":[0.,1.]}]});
    let backend = Backend::new(vec![
        text("off topic"),
        x.clone(),
        y,
        text("equivalent"),
        x.clone(),
        x,
        text("missing"),
        json!({}),
    ]);
    let app = engine(
        &tmp,
        RunOptions {
            embedding_model: "encoder".into(),
            semantic_threshold: Some(0.8),
            ..backend.options()
        },
    );
    assert_eq!(app.run_skill(PM, "request").unwrap().status, "failed");
    assert_eq!(app.run_skill(PM, "request").unwrap().status, "completed");
    assert_eq!(app.run_skill(PM, "request").unwrap().status, "failed");
    let calls = backend.sent();
    assert!(calls[1].0.starts_with("POST /v1/embeddings "));
    assert_eq!(calls[1].1["model"], "encoder");
}

#[test]
fn invalid_configuration_fails_before_any_request() {
    let tmp = TempDir::new().unwrap();
    let guard = Guard::open(tmp.path()).unwrap();
    for options in [
        RunOptions {
            recall: true,
            ..Default::default()
        },
        RunOptions {
            auto_summary: true,
            ..Default::default()
        },
        RunOptions {
            semantic_threshold: Some(f64::NAN),
            ..Default::default()
        },
        RunOptions {
            live: true,
            base_url: "http://example.invalid".into(),
            ..Default::default()
        },
        RunOptions {
            live: true,
            base_url: "https://example.invalid?token=ignored".into(),
            ..Default::default()
        },
        RunOptions {
            live: true,
            ..Default::default()
        },
        RunOptions {
            approval_steps: vec!["missing".into()],
            ..Default::default()
        },
    ] {
        assert!(Engine::new(guard.clone(), options).is_err());
    }
}
