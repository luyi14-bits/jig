//! Run with `cargo run --locked --example embedded` from a trusted workspace.
use jig::firewall::{Action, Guard, Policy};
use serde_json::json;

fn main() -> Result<(), String> {
    let policy = Policy::from_file("examples/restricted.json")?;
    let guard = Guard::with_policy(".", policy)?;
    let request = Action {
        // The trusted host assigns the role. Only tool and args come from the agent.
        role: "Luyi14-pm-mentor".into(),
        tool: "List".into(),
        args: json!({"path":"."}),
    };
    // Guard dispatches the tool itself. Do not run it again outside Jig.
    let outcome = guard.execute(&request, None)?;
    match outcome.status.as_str() {
        "executed" => println!("{}", outcome.output),
        "pending" => println!("Awaiting local approval {}", outcome.id),
        _ => return Err(outcome.reason),
    }
    Ok(())
}
