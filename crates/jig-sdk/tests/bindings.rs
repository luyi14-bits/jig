//! The two installed language packages run the same corpus in checks/.
use jig_sdk::{Access, Action, Firewall, Outcome, Policy, Value};
use std::sync::{Arc, Mutex};

#[test]
fn native_decisions_and_side_effects_match_bindings_contract() {
    let cases: Vec<Value> =
        serde_json::from_str(include_str!("../../../checks/decisions.json")).unwrap();
    let mut builder = Firewall::builder();
    builder.register_role("editor").unwrap();
    let writes = Arc::new(Mutex::new(Vec::new()));
    let seen = writes.clone();
    builder
        .register_tool(
            "draft",
            |a| {
                a.args["text"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .map(|_| ())
                    .ok_or_else(String::new)
            },
            move |a| {
                let out = a.args["text"].clone();
                seen.lock().unwrap().push(out.clone());
                Ok(out)
            },
        )
        .unwrap();
    let mut policy = Policy::new();
    policy
        .grant("editor", "draft", "posts/first", Access::Review)
        .unwrap();
    policy
        .grant("editor", "draft", "posts/local", Access::Allow)
        .unwrap();
    let host = builder.build(policy).unwrap();
    let agent = host.bind("editor").unwrap();
    for row in cases {
        let id = row["id"].as_str().unwrap();
        let a = Action::new(
            "draft",
            row["resource"].as_str().unwrap(),
            row["args"].clone(),
        );
        let before = writes.lock().unwrap().len();
        let result = if row["force"] == true {
            agent.request_review(id, a)
        } else {
            agent.submit(id, a)
        };
        let final_result = match result {
            Ok(Outcome::Pending(ticket)) => {
                assert_eq!(writes.lock().unwrap().len(), before);
                assert_eq!(host.review(&ticket).unwrap().action.args, row["args"]);
                match row["decide"].as_str().unwrap() {
                    "approve" => host.approve(&ticket),
                    "reject" => host.reject(&ticket),
                    "cancel" => agent.cancel(id),
                    "revoke" => {
                        host.replace_policy(Policy::new()).unwrap();
                        host.approve(&ticket)
                    }
                    _ => panic!("unknown decision"),
                }
            }
            other => {
                assert!(row.get("decide").is_none());
                other
            }
        };
        let code = match final_result {
            Ok(Outcome::Executed(out)) => {
                assert_eq!(out, row["args"]["text"]);
                "executed"
            }
            Ok(Outcome::Rejected) => "rejected",
            Ok(Outcome::Cancelled) => "cancelled",
            Ok(Outcome::Pending(_)) => panic!("unresolved request"),
            Err(e) => e.code(),
        };
        assert_eq!(row["expect"], code, "{id}");
        assert_eq!(row["writes"], writes.lock().unwrap().len(), "{id}");
    }
    assert!(host.pending().unwrap().is_empty());
}
