//! A trusted SDK host plus a tiny untrusted worker, in one binary for convenience.
//! Run with `cargo run --release --locked --example sandbox` on Windows.
use jig::{firewall::Guard, sandbox::Sandbox};
use serde_json::{Value, json};
use std::{
    env,
    io::{self, Write},
};

fn request(frame: Value) -> Result<Value, Box<dyn std::error::Error>> {
    println!("{frame}");
    io::stdout().flush()?;
    let mut line = String::new();
    io::stdin().read_line(&mut line)?;
    Ok(serde_json::from_str(&line)?)
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    if env::args().nth(1).as_deref() == Some("--worker") {
        // Only this branch runs under LPAC. The worker has no operator handle.
        let read = request(json!({"tool":"Read","args":{"path":"brief.txt"}}))?;
        assert_eq!(read["status"], "executed");
        assert_eq!(read["output"], "Draft a note");
        let write =
            request(json!({"tool":"Write","args":{"path":"note.txt","content":"Draft ready"}}))?;
        assert_eq!(write["status"], "pending");
        return Ok(());
    }
    let root = tempfile::tempdir()?;
    std::fs::write(root.path().join("brief.txt"), "Draft a note")?;
    let guard = Guard::open(root.path())?;
    let receipt = Sandbox::new(guard.clone(), "Luyi14-coding-ethics")?
        .timeout_secs(10)?
        .run(&env::current_exe()?, &["--worker"])?;
    assert_eq!(receipt.exit_code, 0);
    assert_eq!(receipt.requests, 2);
    let pending = guard.pending()?;
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0]["tool"], "Write");
    assert!(!root.path().join("note.txt").exists());
    // Demonstrate rejection by the trusted host. Never auto-approve a worker request.
    let decision = guard.resolve(pending[0]["id"].as_str().unwrap(), false)?;
    assert_eq!(decision.status, "rejected");
    assert!(!root.path().join("note.txt").exists());
    println!(
        "{} verified. Read returned the brief, Write waited for review, and rejection left no file.",
        receipt.isolation
    );
    Ok(())
}
