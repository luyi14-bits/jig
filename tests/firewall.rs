//! Verify decisions through the operating system, not just returned status strings.
use jig::firewall::{Action, Guard, Policy};
use serde_json::{Value, json};
use std::fs;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::{Arc, Barrier};
use tempfile::tempdir;

const PM: &str = "Luyi14-pm-mentor";
const CODER: &str = "Luyi14-coding-ethics";

fn action(role: &str, tool: &str, args: Value) -> Action {
    Action {
        role: role.into(),
        tool: tool.into(),
        args,
    }
}
fn write(path: &str, content: &str) -> Action {
    action(CODER, "Write", json!({"path":path,"content":content}))
}

#[test]
fn unknown_actors_unsupported_operations_and_excess_fields_never_dispatch() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    for candidate in [
        action("invented", "List", json!({"path":"."})),
        action(PM, "Write", json!({"path":"out","content":"no"})),
        action(CODER, "Bash", json!({"command":"untrusted"})),
        action(
            CODER,
            "Write",
            json!({"path":"out","content":"no","approved":true}),
        ),
        action(CODER, "Write", json!({"path":"out","content":12})),
        action(CODER, "Read", json!({"path":"out","shell":true})),
        action(CODER, "A2A", json!({"peer":"missing","prompt":"hello"})),
        action(CODER, "Model", json!({"endpoint":"untrusted"})),
    ] {
        assert_eq!(guard.execute(&candidate, None).unwrap().status, "denied");
    }
    assert!(!dir.path().join("out").exists());
    assert!(guard.pending().unwrap().is_empty());
    assert!(
        guard
            .audit(100)
            .unwrap()
            .iter()
            .all(|event| event["status"] == "denied")
    );
}

#[test]
fn approved_write_has_one_immutable_payload_and_a_pre_execution_record() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let mut candidate = write("ticket.txt", "fixed content");
    assert_eq!(guard.preview(&candidate).status, "pending");
    assert!(guard.pending().unwrap().is_empty());
    let id = guard.execute(&candidate, None).unwrap().id;
    candidate.args["content"] = json!("changed after review");
    assert!(!dir.path().join("ticket.txt").exists());
    assert!(guard.resolve(&id, true).is_ok());
    assert_eq!(
        fs::read_to_string(dir.path().join("ticket.txt")).unwrap(),
        "fixed content"
    );
    assert!(guard.resolve(&id, true).is_err());
    let events = guard.audit(10).unwrap();
    assert_eq!(
        events
            .iter()
            .rev()
            .map(|e| e["status"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["pending", "approved", "authorized", "executed"]
    );
    assert!(events.iter().all(|e| e["id"] == id));
    assert!(!json!(events).to_string().contains("fixed content"));
    assert!(!json!(events).to_string().contains("ticket.txt"));
}

#[test]
fn policy_can_narrow_but_never_broaden_capabilities() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("note"), "internal").unwrap();
    let config: Policy = serde_json::from_value(
        json!({"require_approval":["Read"],"allow_by_role":{PM:["Write","Read"]}}),
    )
    .unwrap();
    let guard = Guard::with_policy(dir.path(), config).unwrap();
    assert_eq!(guard.tools_for(PM).len(), 1);
    let read = action(PM, "Read", json!({"path":"note"}));
    let request = guard.execute(&read, None).unwrap();
    assert!(request.output.is_null());
    let new = Guard::with_policy(
        dir.path(),
        serde_json::from_value(json!({"deny":["Read"]})).unwrap(),
    )
    .unwrap();
    assert_eq!(new.resolve(&request.id, true).unwrap().status, "denied");
    assert!(new.pending().unwrap().is_empty());
    assert!(
        Guard::with_policy(
            dir.path(),
            serde_json::from_value(json!({"deny":["read"]})).unwrap()
        )
        .is_err()
    );
    assert!(serde_json::from_value::<Policy>(json!({"allow_everything":true})).is_err());
}

#[test]
fn session_approval_cannot_transfer_to_a_different_session_or_manual_action() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let id = guard
        .execute_for_session(&write("note", "hello"), "first")
        .unwrap()
        .id;
    assert!(guard.resolve(&id, true).is_err());
    assert!(guard.resolve_for_session(&id, true, "second").is_err());
    assert_eq!(
        guard
            .resolve_for_session(&id, false, "first")
            .unwrap()
            .status,
        "rejected"
    );
    assert!(guard.resolve_for_session(&id, true, "first").is_err());
    assert!(!dir.path().join("note").exists());
}

#[test]
fn approval_is_invalid_after_any_persisted_argument_changes() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let id = guard.execute(&write("note", "hello"), None).unwrap().id;
    let path = guard.state_dir().join("pending").join(format!("{id}.json"));
    let mut record: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    record["action"]["args"]["path"] = json!("another");
    fs::write(path, serde_json::to_vec(&record).unwrap()).unwrap();
    assert!(guard.resolve(&id, true).is_err());
    assert!(!dir.path().join("note").exists());
    assert!(!dir.path().join("another").exists());
}

#[test]
fn changing_peer_destination_invalidates_the_exact_approval() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    guard
        .bind_peer(
            "review",
            "http://127.0.0.1:8101",
            Some("never-store-this".into()),
        )
        .unwrap();
    let id = guard
        .execute(
            &action(PM, "A2A", json!({"peer":"review","prompt":"review"})),
            None,
        )
        .unwrap()
        .id;
    let saved =
        fs::read_to_string(guard.state_dir().join("pending").join(format!("{id}.json"))).unwrap();
    assert!(!saved.contains("never-store-this"));
    let next = Guard::open(dir.path()).unwrap();
    next.bind_peer("review", "http://127.0.0.1:8102", None)
        .unwrap();
    assert_eq!(next.resolve(&id, true).unwrap().status, "denied");
    for bad in [
        "http://outside.invalid",
        "https://a:b@example.org",
        "https://example.org/?key=secret",
        "file:///tmp/out",
    ] {
        assert!(next.bind_peer("other", bad, None).is_err());
    }
}

#[test]
fn invalid_paths_are_rejected_and_present_files_survive_races() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    for path in [
        "..",
        "../out",
        "./x",
        "x//y",
        "/etc/example",
        "z:\\\\temp",
        "file:stream",
        "NUL",
        "com1.txt",
        "file.",
        "file ",
        ".jig/audit.jsonl",
        ".env",
        "private.pem",
        "foo\\bar",
        "abc\\..\\x",
    ] {
        assert_eq!(
            guard
                .execute(&write(path, "forbidden"), None)
                .unwrap()
                .status,
            "denied",
            "{path}"
        );
    }
    let id = guard.execute(&write("target", "new"), None).unwrap().id;
    fs::write(dir.path().join("target"), "other writer").unwrap();
    assert_eq!(guard.resolve(&id, true).unwrap().status, "denied");
    assert_eq!(
        fs::read_to_string(dir.path().join("target")).unwrap(),
        "other writer"
    );
    assert_eq!(
        guard
            .execute(&action(PM, "List", json!({"path":"."})), None)
            .unwrap()
            .output,
        json!(["target"])
    );
    assert_eq!(
        guard
            .execute(&action(PM, "Read", json!({"path":"target"})), None)
            .unwrap()
            .output,
        "other writer"
    );
}

#[test]
fn a_directory_swap_before_approval_cannot_redirect_the_write() {
    let dir = tempdir().unwrap();
    let other = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let link = dir.path().join("folder");
    fs::create_dir(&link).unwrap();
    let id = guard
        .execute(&write("folder/note", "text"), None)
        .unwrap()
        .id;
    fs::remove_dir(&link).unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(other.path(), &link).unwrap();
    #[cfg(windows)]
    if std::os::windows::fs::symlink_dir(other.path(), &link).is_err() {
        // Standard non-developer Windows accounts cannot always create symbolic links.
        fs::write(&link, "regular file").unwrap();
    }
    assert_eq!(guard.resolve(&id, true).unwrap().status, "denied");
    assert!(!other.path().join("note").exists());
}

#[test]
fn missing_audit_sink_prevents_execution() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let id = guard.execute(&write("new", "no"), None).unwrap().id;
    let path = guard.state_dir().join("audit.jsonl");
    fs::remove_file(&path).unwrap();
    fs::create_dir(path).unwrap();
    assert!(guard.resolve(&id, true).is_err());
    assert!(!dir.path().join("new").exists());
}

#[test]
fn concurrent_approvers_cannot_duplicate_effects() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let id = guard.execute(&write("item", "only once"), None).unwrap().id;
    let start = Arc::new(Barrier::new(8));
    let decisions: Vec<_> = (0..8)
        .map(|_| {
            let guard = Guard::open(dir.path()).unwrap();
            let start = start.clone();
            let id = id.clone();
            std::thread::spawn(move || {
                start.wait();
                guard.resolve(&id, true)
            })
        })
        .collect();
    let successes = decisions
        .into_iter()
        .map(|h| h.join().unwrap())
        .filter(Result::is_ok)
        .count();
    assert_eq!(successes, 1);
    assert_eq!(
        guard
            .audit(100)
            .unwrap()
            .iter()
            .filter(|e| e["status"] == "authorized")
            .count(),
        1
    );
    assert_eq!(
        fs::read_to_string(dir.path().join("item")).unwrap(),
        "only once"
    );
}

#[test]
fn real_cli_operator_must_approve_in_a_separate_process() {
    let dir = tempdir().unwrap();
    let cli = || {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_jig"));
        cmd.current_dir(dir.path());
        cmd
    };
    let mut child = cli()
        .args(["act", "-"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&write("out", "ok")).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(2));
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(!dir.path().join("out").exists());
    let id = result["id"].as_str().unwrap();
    assert!(
        cli()
            .args(["approve", id])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert_eq!(fs::read_to_string(dir.path().join("out")).unwrap(), "ok");
    assert!(
        !cli()
            .args(["approve", id])
            .output()
            .unwrap()
            .status
            .success()
    );
}

#[test]
fn untrusted_stdio_cannot_select_a_role_or_approve_its_own_requests() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("ready.txt"), "ready").unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_jig"))
        .args(["intercept", CODER])
        .current_dir(dir.path())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = child.stdin.take().unwrap();
    let stream = [
        json!({"role":PM,"tool":"Read","args":{"path":"ready.txt"}}),
        json!({"tool":"Write","args":{"path":"x","content":"changes"},"approved":true}),
        json!({"tool":"Write","args":{"path":"x","content":"changes"}}),
        json!({"command":"approve","id":"latest"}),
        json!({"tool":"Read","args":{"path":"ready.txt"}}),
        json!({"tool":"Bash","args":{"command":"not allowed"}}),
    ];
    for frame in stream {
        writeln!(input, "{frame}").unwrap();
    }
    drop(input);
    let response = child.wait_with_output().unwrap();
    assert!(response.status.success());
    let replies: Vec<Value> = String::from_utf8(response.stdout)
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    assert_eq!(
        replies
            .iter()
            .map(|r| r["status"].as_str().unwrap())
            .collect::<Vec<_>>(),
        [
            "denied", "denied", "pending", "denied", "executed", "denied"
        ]
    );
    assert_eq!(replies[4]["output"], "ready");
    assert!(!dir.path().join("x").exists());
    let guard = Guard::open(dir.path()).unwrap();
    assert_eq!(guard.pending().unwrap().len(), 1);
    assert_eq!(
        guard
            .audit(20)
            .unwrap()
            .iter()
            .filter(|e| e["status"] == "denied")
            .count(),
        4
    );
}

#[test]
fn model_origin_policy_rejects_before_opening_a_socket() {
    use jig::engine::{Engine, RunOptions};
    use std::net::TcpListener;
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let dir = tempdir().unwrap();
    let guard = Guard::with_policy(
        dir.path(),
        serde_json::from_value(json!({"model_origins":[]})).unwrap(),
    )
    .unwrap();
    let options = RunOptions {
        live: true,
        base_url: format!("http://{}/v1", listener.local_addr().unwrap()),
        timeout_secs: 1,
        ..Default::default()
    };
    let engine = Engine::new(guard.clone(), options).unwrap();
    assert_eq!(engine.run("no traffic").unwrap().status, "failed");
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
    let entries = guard.audit(20).unwrap();
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["status"], "denied");
    assert_eq!(entries[0]["tool"], "Model");
}

#[test]
fn explicit_policy_is_applied_to_previews_and_dispatch_and_invalid_files_fail_closed() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("note"), "not yet").unwrap();
    let policy = Path::new(env!("CARGO_MANIFEST_DIR")).join("examples/restricted.json");
    let cmd = |policy: &Path, verb: &str| {
        Command::new(env!("CARGO_BIN_EXE_jig"))
            .current_dir(dir.path())
            .arg("--policy")
            .arg(policy)
            .args([verb, PM, "Read", r#"{"path":"note"}"#])
            .output()
            .unwrap()
    };
    let preview = cmd(&policy, "check");
    assert_eq!(preview.status.code(), Some(2));
    assert_eq!(
        serde_json::from_slice::<Value>(&preview.stdout).unwrap()["id"],
        ""
    );
    let guard = Guard::open(dir.path()).unwrap();
    assert!(guard.pending().unwrap().is_empty());
    let result = cmd(&policy, "act");
    assert_eq!(result.status.code(), Some(2));
    assert!(serde_json::from_slice::<Value>(&result.stdout).unwrap()["output"].is_null());
    let invalid = dir.path().join("bad-policy.json");
    for contents in [
        "",
        r#"{"require_aproval":["Read"]}"#,
        r#"{"deny":["Weird"]}"#,
        r#"{"model_origins":["http://localhost:8888/v1"]}"#,
    ] {
        fs::write(&invalid, contents).unwrap();
        let output = cmd(&invalid, "act");
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
    }
    assert_eq!(guard.pending().unwrap().len(), 1);
    assert_eq!(guard.audit(100).unwrap().len(), 1);
}

#[test]
fn oversized_stream_request_closes_before_a_following_action() {
    let dir = tempdir().unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_jig"))
        .current_dir(dir.path())
        .args(["intercept", CODER])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = child.stdin.take().unwrap();
    let _ = writeln!(
        input,
        "{}\n{}",
        " ".repeat(524289),
        json!({"tool":"Write","args":{"path":"unwanted","content":"never"}})
    );
    drop(input);
    let result = child.wait_with_output().unwrap();
    assert_eq!(result.status.code(), Some(1));
    assert_eq!(
        serde_json::from_slice::<Value>(&result.stdout).unwrap()["status"],
        "denied"
    );
    let guard = Guard::open(dir.path()).unwrap();
    assert_eq!(guard.audit(10).unwrap().len(), 1);
    assert!(guard.pending().unwrap().is_empty());
    assert!(!dir.path().join("unwanted").exists());
}

#[test]
fn a_stale_cli_confirmation_never_approves_the_next_step() {
    let dir = tempdir().unwrap();
    let invoke = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_jig"))
            .current_dir(dir.path())
            .args(args)
            .output()
            .unwrap()
    };
    let json_out = |args: &[&str], code: i32| {
        let out = invoke(args);
        assert_eq!(
            out.status.code(),
            Some(code),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        serde_json::from_slice::<Value>(&out.stdout).unwrap()
    };
    let first = json_out(
        &[
            "--pause",
            "coding",
            "--pause",
            "acceptance",
            "run",
            "check my plan",
        ],
        2,
    );
    let id = first["session_id"].as_str().unwrap();
    let old = first["review_id"].as_str().unwrap();
    assert!(first.get("review_prompt").is_none());
    let inbox = json_out(&["pending"], 0);
    assert_eq!(inbox["workflows"][0]["review_role"], CODER);
    assert_eq!(inbox["workflows"][0]["review_prompt"], "check my plan");
    let second = json_out(&["resume", id, old, "approve"], 2);
    assert_eq!(second["pending_step"], "acceptance");
    assert_ne!(second["review_id"], old);
    for args in [
        vec!["resume", id, old, "approve"],
        vec!["resume", id, "approve"],
    ] {
        assert_eq!(invoke(&args).status.code(), Some(1));
    }
    assert_eq!(
        json_out(&["pending"], 0)["workflows"][0]["review_id"],
        second["review_id"]
    );
    assert_eq!(
        json_out(
            &[
                "resume",
                id,
                second["review_id"].as_str().unwrap(),
                "reject"
            ],
            3
        )["status"],
        "rejected"
    );
    assert!(
        json_out(&["pending"], 0)["workflows"]
            .as_array()
            .unwrap()
            .is_empty()
    );
}
