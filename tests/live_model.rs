//! Explicit opt-in. This is a real external inference server, never a fallback fixture.
use jig::firewall::Guard;
use serde_json::Value;
use std::{env, process::Command};

#[test]
#[ignore = "requires JIG_TEST_MODEL_URL and JIG_TEST_MODEL on loopback"]
fn real_local_model_survives_operator_restart_and_recalls_history() {
    let root = env::var("JIG_TEST_MODEL_URL").expect("set JIG_TEST_MODEL_URL to a local API root");
    let url = url::Url::parse(&root).unwrap();
    assert!(matches!(url.host_str(), Some("127.0.0.1" | "[::1]")));
    assert!(url.scheme() == "http" || url.scheme() == "https");
    let model = env::var("JIG_TEST_MODEL").expect("set JIG_TEST_MODEL to the loaded model");
    let dir = tempfile::tempdir().unwrap();
    let cli = |args: &[&str], expected: i32| {
        let result = Command::new(env!("CARGO_BIN_EXE_jig"))
            .current_dir(dir.path())
            .env("JIG_MODEL_URL", &root)
            .env("JIG_MODEL", &model)
            .env("JIG_TIMEOUT", "300")
            .env_remove("JIG_MODEL_KEY")
            .env_remove("DEEPSEEK_API_KEY")
            .env_remove("JIG_SUMMARY_MODEL")
            .env_remove("JIG_EMBEDDING_MODEL")
            .args([
                "--live",
                "--scope",
                "local:rust",
                "--recall",
                "--summarize",
                "--pause",
                "coding",
            ])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(
            result.status.code(),
            Some(expected),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        serde_json::from_slice::<Value>(&result.stdout).unwrap()
    };
    let prompt = "Reply with one short English sentence about a blue bicycle parked by a lake. No other text.";
    for _ in 0..2 {
        let paused = cli(&["run", prompt], 2);
        assert_eq!(paused["status"], "pending");
        assert_eq!(paused["completed_steps"].as_array().unwrap().len(), 2);
        assert_eq!(paused["pending_step"], "coding");
        let done = cli(
            &[
                "resume",
                paused["session_id"].as_str().unwrap(),
                paused["review_id"].as_str().unwrap(),
                "approve",
            ],
            0,
        );
        assert_eq!(done["status"], "completed");
        assert_eq!(done["completed_steps"].as_array().unwrap().len(), 4);
        let text = done["output"].as_str().unwrap();
        assert!(!text.trim().is_empty() && !text.contains("[Mock]"));
    }
    let guard = Guard::open(dir.path()).unwrap();
    let audit = guard.audit(100).unwrap();
    let replies: Vec<_> = audit
        .iter()
        .filter(|e| e["tool"] == "Model" && e["status"] == "executed")
        .collect();
    assert_eq!(replies.len(), 16);
    assert_eq!(
        replies
            .iter()
            .filter(|e| e["role"] == "jig-memory-summary")
            .count(),
        8
    );
    assert!(guard.pending().unwrap().is_empty());
    assert!(
        guard
            .state_dir()
            .join("engine/history")
            .read_dir()
            .unwrap()
            .next()
            .is_some()
    );
}
