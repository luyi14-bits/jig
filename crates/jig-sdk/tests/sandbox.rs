//! Black-box tests for the opt-in process bridge, independent of Jig's built-in roles.
#![cfg(feature = "sandbox")]
#![forbid(unsafe_code)]

use jig_sdk::{Access, Action, Error, Firewall, Policy, Value, sandbox};
use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering::SeqCst},
};

fn host() -> (Firewall, Arc<AtomicUsize>) {
    host_with_delay(std::time::Duration::ZERO)
}

fn host_with_delay(delay: std::time::Duration) -> (Firewall, Arc<AtomicUsize>) {
    let calls = Arc::new(AtomicUsize::new(0));
    let effects = calls.clone();
    let mut builder = Firewall::builder();
    builder.register_role("editor").unwrap();
    builder
        .register_tool(
            "draft",
            move |action: &Action| {
                if !delay.is_zero() {
                    std::thread::sleep(delay);
                }
                if action.args == "hello" {
                    Ok(())
                } else {
                    Err("sensitive validator information".into())
                }
            },
            move |action: &Action| {
                effects.fetch_add(1, SeqCst);
                Ok(Value::String(format!("accepted {}", action.resource)))
            },
        )
        .unwrap();
    let mut policy = Policy::new();
    policy
        .grant("editor", "draft", "posts/one", Access::Allow)
        .unwrap();
    (builder.build(policy).unwrap(), calls)
}

#[cfg(windows)]
mod windows {
    use super::*;
    use jig_sdk::Outcome;
    use std::env;
    use std::fs;
    use std::os::windows::process::CommandExt;
    use std::path::{Path, PathBuf};
    use std::process::Command;
    use std::sync::OnceLock;
    use tempfile::{TempDir, tempdir};

    fn worker() -> (TempDir, PathBuf) {
        static IMAGE: OnceLock<Vec<u8>> = OnceLock::new();
        let dir = tempdir().unwrap();
        let path = dir.path().join("isolated agent.exe");
        let bytes = IMAGE.get_or_init(|| {
            let mut compiler = Command::new(env::var_os("RUSTC").unwrap_or_else(|| "rustc".into()));
            compiler.creation_flags(0x0800_0000).arg("--edition=2024");
            #[cfg(target_env = "gnu")]
            compiler.args(["-C", "link-self-contained=yes"]);
            let build = compiler
                .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/sdk_agent.rs"))
                .arg("-o")
                .arg(&path)
                .output()
                .unwrap();
            assert!(
                build.status.success(),
                "{}",
                String::from_utf8_lossy(&build.stderr)
            );
            fs::read(&path).unwrap()
        });
        if !path.exists() {
            fs::write(&path, bytes).unwrap();
        }
        (dir, path)
    }

    #[test]
    fn the_isolated_agent_gets_no_ticket_and_only_the_host_can_dispatch() {
        let (host, calls) = host();
        let agent = host.bind("editor").unwrap();
        let (_dir, program) = worker();
        let result = sandbox::run(&agent, &program, &["review"], 10).unwrap();
        assert_eq!(result.exit_code, 0);
        assert_eq!(result.isolation, "windows-lpac");
        assert_eq!(result.requests, 8);
        assert_eq!(calls.load(SeqCst), 0);
        let queue = host.pending().unwrap();
        assert_eq!(queue.len(), 1);
        let entry = &queue[0];
        assert_eq!(entry.role, "editor");
        assert_eq!(entry.request_id, "only");
        assert_eq!(entry.action.tool, "draft");
        assert_eq!(entry.action.resource, "posts/one");
        assert_eq!(entry.action.args, "hello");
        let Outcome::Executed(value) = host.approve(&entry.ticket).unwrap() else {
            panic!("expected the host's effect");
        };
        assert_eq!(value, "accepted posts/one");
        assert!(host.approve(&entry.ticket).is_err());
        assert_eq!(calls.load(SeqCst), 1);
    }

    #[test]
    fn process_timeout_during_validation_cannot_queue_an_action_later() {
        let (host, calls) = host_with_delay(std::time::Duration::from_millis(1600));
        let agent = host.bind("editor").unwrap();
        let (_dir, program) = worker();
        let error = sandbox::run(&agent, &program, &["wait_for_review"], 1).unwrap_err();
        assert_eq!(error, Error::IsolationFailed);
        assert_eq!(
            host.status("editor", "only").unwrap(),
            jig_sdk::Status::Cancelled
        );
        assert!(host.pending().unwrap().is_empty());
        assert_eq!(calls.load(SeqCst), 0);
    }

    #[test]
    fn a_truncated_guest_request_is_not_queued_after_eof() {
        let (host, calls) = host();
        let agent = host.bind("editor").unwrap();
        let (_dir, program) = worker();
        let error = sandbox::run(&agent, &program, &["truncated"], 10).unwrap_err();
        assert_eq!(error, Error::IsolationFailed);
        assert!(host.pending().unwrap().is_empty());
        assert_eq!(calls.load(SeqCst), 0);
    }
}

#[cfg(not(windows))]
#[test]
fn unsupported_platforms_fail_closed() {
    let (host, calls) = host();
    let agent = host.bind("editor").unwrap();
    let error =
        sandbox::run(&agent, &std::env::current_exe().unwrap(), &["--help"], 5).unwrap_err();
    assert_eq!(error, Error::IsolationFailed);
    assert!(host.pending().unwrap().is_empty());
    assert_eq!(calls.load(SeqCst), 0);
}
