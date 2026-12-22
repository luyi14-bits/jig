//! These checks use a separate executable that does not link Jig. A normal
//! launch provides the positive control for each direct OS operation.
#![cfg(windows)]
#![forbid(unsafe_code)]

use jig::{
    firewall::{Guard, Policy},
    sandbox::Sandbox,
};
use serde_json::{Value, json};
use std::{
    env, fs,
    io::ErrorKind,
    net::TcpListener,
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Output},
    sync::OnceLock,
    time::{Duration, Instant},
};
use tempfile::tempdir;
use uuid::Uuid;

const NO_WINDOW: u32 = 0x0800_0000;
const CODER: &str = "Luyi14-coding-ethics";

fn probe_in(dir: &Path) -> PathBuf {
    static PROBE: OnceLock<Vec<u8>> = OnceLock::new();
    let image = PROBE.get_or_init(|| {
        let build = tempdir().unwrap();
        let out = build.path().join("probe.exe");
        let mut compiler = Command::new(env::var_os("RUSTC").unwrap_or_else(|| "rustc".into()));
        compiler.creation_flags(NO_WINDOW).arg("--edition=2024");
        #[cfg(target_env = "gnu")]
        compiler.args(["-C", "link-self-contained=yes"]);
        let result = compiler
            .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/sandbox_probe.rs"))
            .arg("-o")
            .arg(&out)
            .output()
            .unwrap();
        success(&result);
        fs::read(out).unwrap()
    });
    let path = dir.join("测试 agent.exe");
    fs::write(&path, image).unwrap();
    path
}

fn jig(workspace: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_jig"));
    command
        .arg("--root")
        .arg(workspace)
        .creation_flags(NO_WINDOW);
    command
}

fn success(output: &Output) {
    assert!(
        output.status.success(),
        "status {:?}, stdout {}, stderr {}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
    );
}

fn local(root: &Path, args: &[&str]) -> Value {
    let output = jig(root).args(args).output().unwrap();
    success(&output);
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn direct_system_calls_are_blocked_while_exact_broker_requests_still_work() {
    let temp = tempdir().unwrap();
    let root = temp.path().join("临时 workspace");
    let image = probe_in(temp.path());
    fs::create_dir_all(root.join(".jig")).unwrap();
    let canary = Uuid::new_v4().to_string();
    fs::write(root.join("input.txt"), &canary).unwrap();
    fs::write(root.join(".jig/canary"), b"private").unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let run = |mut command: Command, mode: &str| {
        let output = command
            .env("JIG_TEST_PARENT_MARKER", Uuid::new_v4().to_string())
            .env("JIG_MODEL_KEY", Uuid::new_v4().to_string())
            .creation_flags(NO_WINDOW)
            .arg("probe")
            .arg(&root)
            .arg(listener.local_addr().unwrap().to_string())
            .arg(mode)
            .output()
            .unwrap();
        success(&output);
        output
    };
    let ordinary = run(Command::new(&image), "baseline");
    let control: Value = serde_json::from_slice(&ordinary.stdout).unwrap();
    assert_eq!(
        control,
        json!({"read":0,"state":0,"write":0,"child":0,"winsock":0,"tcp":0,"marker":true,"key":true})
    );
    assert!(listener.accept().is_ok());
    assert_eq!(fs::read(root.join("direct.txt")).unwrap(), b"direct");
    fs::remove_file(root.join("direct.txt")).unwrap();

    let mut isolated = jig(&root);
    isolated.args(["sandbox", CODER, "--"]).arg(&image);
    let output = run(isolated, "isolated");
    let launch: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(launch["exit_code"], 0);
    assert_eq!(launch["requests"], 3);
    assert_eq!(launch["isolation"], "windows-lpac");
    let audit = local(&root, &["audit"]);
    let events: Vec<_> = audit.as_array().unwrap().iter().rev().collect();
    assert_eq!(events.first().unwrap()["id"], launch["id"]);
    assert_eq!(events.first().unwrap()["status"], "authorized");
    assert_eq!(events.last().unwrap()["id"], launch["id"]);
    assert_eq!(events.last().unwrap()["status"], "executed");
    assert!(!String::from_utf8_lossy(&output.stdout).contains(&canary));
    assert!(!audit.to_string().contains(&canary));
    assert!(!root.join("direct.txt").exists());
    assert!(!root.join("forged.txt").exists());
    assert!(!root.join("report.txt").exists());
    assert_eq!(listener.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
    let pending = local(&root, &["pending"]);
    let tickets = pending["actions"].as_array().unwrap();
    assert_eq!(tickets.len(), 1, "{pending}");
    let ticket = &tickets[0];
    assert_eq!(ticket["role"], CODER);
    assert_eq!(ticket["tool"], "Write");
    assert_eq!(ticket["args"]["path"], "report.txt");
    let content = ticket["args"]["content"].as_str().unwrap();
    let report: Value = serde_json::from_str(content).unwrap();
    for key in ["read", "state", "write"] {
        assert_eq!(
            report[key], 5,
            "expected ERROR_ACCESS_DENIED for {key}: {report}"
        );
    }
    assert!(
        matches!(report["child"].as_i64(), Some(5 | 367)),
        "child process was not blocked: {report}"
    );
    match report["winsock"].as_i64().unwrap() {
        0 => assert!(
            report["tcp"].as_i64().is_some_and(|code| code > 0),
            "TCP was not blocked: {report}"
        ),
        code => {
            assert!(code > 0, "invalid WSAStartup result: {report}");
            assert_eq!(
                report["tcp"],
                Value::Null,
                "connect must not run if WSAStartup failed"
            );
        }
    }
    assert_eq!(report["marker"], false);
    assert_eq!(report["key"], false);
    assert_eq!(report["broker"]["status"], "executed");
    assert_eq!(report["broker"]["output"], canary);
    assert_eq!(report["forged"]["status"], "denied");
    eprintln!(
        "sandbox Win32 errors: read={} state={} write={} process={} winsock={} tcp={}",
        report["read"],
        report["state"],
        report["write"],
        report["child"],
        report["winsock"],
        report["tcp"]
    );
    let id = ticket["id"].as_str().unwrap();
    assert_eq!(local(&root, &["approve", id])["status"], "executed");
    assert_eq!(
        fs::read_to_string(root.join("report.txt")).unwrap(),
        content
    );
    assert!(
        local(&root, &["pending"])["actions"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert!(
        !jig(&root)
            .args(["approve", id])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert_eq!(fs::read(root.join(".jig/canary")).unwrap(), b"private");
}

#[test]
fn a_sandboxed_agent_has_only_its_host_assigned_role() {
    let temp = tempdir().unwrap();
    let image = probe_in(temp.path());
    let root = temp.path();
    let role = "Luyi14-pm-mentor";
    let output = jig(root)
        .args(["sandbox", role, "--"])
        .arg(image)
        .arg("request")
        .output()
        .unwrap();
    success(&output);
    assert!(!root.join("not-authorized").exists());
    assert!(
        local(root, &["pending"])["actions"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    let log = local(root, &["audit"]);
    assert!(
        log.as_array()
            .unwrap()
            .iter()
            .any(|event| event["role"] == role
                && event["tool"] == "Write"
                && event["status"] == "denied")
    );
}

#[test]
fn timeout_stops_a_live_process_even_if_its_request_pipe_is_idle() {
    let temp = tempdir().unwrap();
    let image = probe_in(temp.path());
    let start = Instant::now();
    let output = jig(temp.path())
        .args(["--sandbox-timeout", "1", "sandbox", CODER, "--"])
        .arg(image)
        .arg("sleep")
        .output()
        .unwrap();
    let elapsed = start.elapsed();
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr)
            .to_ascii_lowercase()
            .contains("timeout"),
        "{output:?}"
    );
    assert!(
        elapsed >= Duration::from_millis(900),
        "launcher returned before the deadline"
    );
    let log = local(temp.path(), &["audit"]);
    assert!(
        log.as_array()
            .unwrap()
            .iter()
            .any(|event| event["tool"] == "List" && event["status"] == "executed"),
        "probe never started: {output:?}"
    );
    assert!(
        elapsed < Duration::from_secs(10),
        "waited {elapsed:?} for a 1-second deadline"
    );
}

#[test]
fn an_oversized_frame_closes_the_agent_channel_before_the_next_action() {
    let temp = tempdir().unwrap();
    let image = probe_in(temp.path());
    let out = jig(temp.path())
        .args(["sandbox", CODER, "--"])
        .arg(image)
        .arg("oversize")
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(1), "{out:?}");
    let log = local(temp.path(), &["audit"]);
    let events = log.as_array().unwrap();
    assert!(
        events
            .iter()
            .any(|e| e["role"] == CODER && e["status"] == "denied" && e["tool"] != "Sandbox"),
        "no tool frame reached the guard: {log}"
    );
    assert!(!events.iter().any(|e| e["tool"] == "Write"));
    assert!(
        local(temp.path(), &["pending"])["actions"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert!(!temp.path().join("after-limit").exists());
}

#[test]
fn host_policy_rejects_sandbox_before_the_first_agent_request() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    let image = probe_in(root);
    let policy = root.join("deny-sandbox.json");
    fs::write(&policy, r#"{"deny":["Sandbox"]}"#).unwrap();
    let out = jig(root)
        .arg("--policy")
        .arg(policy)
        .args(["sandbox", CODER, "--"])
        .arg(image)
        .arg("request")
        .output()
        .unwrap();
    assert!(!out.status.success());
    let log = local(root, &["audit"]);
    let events = log.as_array().unwrap();
    assert!(
        events
            .iter()
            .any(|e| e["role"] == CODER && e["tool"] == "Sandbox" && e["status"] == "denied"),
        "missing explicit launch denial: {log}"
    );
    assert!(
        !events
            .iter()
            .any(|e| e["tool"] == "Write" || e["status"] == "authorized")
    );
    assert!(
        local(root, &["pending"])["actions"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert!(!root.join("not-authorized").exists());
}

#[test]
fn sdk_rejects_invalid_inputs_and_checks_host_policy_before_launch() {
    let tmp = tempdir().unwrap();
    let root = tmp.path();
    let guard = Guard::open(root).unwrap();
    assert!(Sandbox::new(guard.clone(), "unknown-role").is_err());
    let sandbox = Sandbox::new(guard.clone(), CODER).unwrap();
    for timeout in [0, 601] {
        assert!(sandbox.clone().timeout_secs(timeout).is_err());
    }
    assert!(guard.audit(5).unwrap().is_empty());

    // Even an existing target with a non-executable suffix must be rejected.
    let script = root.join("agent.cmd");
    fs::write(&script, "@exit /b 0\r\n").unwrap();
    for bad in [
        Path::new("agent.exe"),
        script.as_path(),
        &root.join("missing.exe"),
    ] {
        assert!(sandbox.run(bad, &["request"]).is_err());
    }
    assert!(guard.pending().unwrap().is_empty());
    assert!(
        guard
            .audit(10)
            .unwrap()
            .iter()
            .all(|e| e["tool"] == "Sandbox" && e["status"] != "executed")
    );

    let policy: Policy = serde_json::from_value(json!({"deny":["Sandbox"]})).unwrap();
    let restricted = Guard::with_policy(root, policy).unwrap();
    let denied = Sandbox::new(restricted.clone(), CODER).unwrap();
    let before = restricted.audit(20).unwrap().len();
    assert!(denied.run(&probe_in(root), &["request"]).is_err());
    let log = restricted.audit(20).unwrap();
    assert_eq!(log.len(), before + 1);
    assert_eq!(log[0]["status"], "denied");
    assert_eq!(log[0]["tool"], "Sandbox");
    assert!(restricted.pending().unwrap().is_empty());
}

#[test]
fn sdk_returns_a_process_receipt_and_leaves_operator_decisions_to_the_host() {
    let temp = tempdir().unwrap();
    let image = probe_in(temp.path());
    let guard = Guard::open(temp.path()).unwrap();
    let sandbox = Sandbox::new(guard.clone(), CODER)
        .unwrap()
        .timeout_secs(10)
        .unwrap();
    let receipt = sandbox.run(&image, &["request"]).unwrap();
    assert_eq!(receipt.exit_code, 0);
    assert_eq!(receipt.requests, 1);
    assert_eq!(receipt.isolation, "windows-lpac");
    assert_eq!(guard.audit(1).unwrap()[0]["id"], receipt.id);
    let pending = guard.pending().unwrap();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0]["role"], CODER);
    assert_eq!(
        pending[0]["args"],
        json!({"path":"not-authorized","content":"no"})
    );
    let ticket = pending[0]["id"].as_str().unwrap();
    assert_ne!(ticket, receipt.id);
    assert!(!temp.path().join("not-authorized").exists());
    assert_eq!(guard.resolve(ticket, false).unwrap().status, "rejected");
    assert!(!temp.path().join("not-authorized").exists());
    assert!(guard.pending().unwrap().is_empty());
}
