//! Run `cargo run --locked --example custom_sdk` to reject the sample.
//! Add `-- --approve-demo` to approve only the fixed in-memory draft.
use jig_sdk::{Access, Action, Firewall, Outcome, Policy, Value};
use std::sync::{Arc, Mutex};

const ROLE: &str = "editor";
const TOOL: &str = "publish";
const POST: &str = "posts/first";
const TITLE: &str = "An introduction to Jig";

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let approve_demo = std::env::args().skip(1).eq(["--approve-demo"]);

    // The host owns the destination. The agent supplies a title, never a URL.
    let published = Arc::new(Mutex::new(None));
    let destination = Arc::clone(&published);
    let mut builder = Firewall::builder();
    builder.register_role(ROLE)?;
    builder.register_tool(
        TOOL,
        |action: &Action| {
            if action.resource == POST
                && action
                    .args
                    .as_str()
                    .is_some_and(|s| !s.trim().is_empty() && s.len() <= 120)
            {
                Ok(())
            } else {
                Err("expected a short title for the configured post".into())
            }
        },
        move |action: &Action| {
            let mut slot = destination.lock().map_err(|_| "storage unavailable")?;
            *slot = Some(action.args.clone());
            Ok(Value::String("published".into()))
        },
    )?;
    let mut policy = Policy::new();
    policy.grant(ROLE, TOOL, POST, Access::Review)?;
    let host = builder.build(policy)?;

    // Only this role-bound handle belongs in the agent-facing integration.
    let agent = host.bind(ROLE)?;
    let draft = Action::new(TOOL, POST, Value::String(TITLE.into()));
    let Outcome::Pending(ticket) = agent.submit("draft-1", draft)? else {
        return Err("expected the request to wait for review".into());
    };
    assert!(published.lock().unwrap().is_none());

    // The trusted application checks the exact request before making a decision.
    let review = host.review(&ticket)?;
    println!(
        "Pending: {} → {} {} ({})",
        review.role, review.action.tool, review.action.resource, review.action.args
    );
    if approve_demo
        && review.role == ROLE
        && review.request_id == "draft-1"
        && review.action.tool == TOOL
        && review.action.resource == POST
        && review.action.args == TITLE
    {
        let Outcome::Executed(result) = host.approve(&ticket)? else {
            return Err("execution did not complete".into());
        };
        assert_eq!(result, "published");
        assert_eq!(
            *published.lock().unwrap(),
            Some(Value::String(TITLE.into()))
        );
        println!("Approved. The in-memory post now contains the reviewed title.");
    } else {
        assert!(matches!(host.reject(&ticket)?, Outcome::Rejected));
        assert!(published.lock().unwrap().is_none());
        println!("Rejected. The in-memory post remains empty.");
    }
    Ok(())
}
