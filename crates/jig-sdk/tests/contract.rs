//! Public SDK contract. Only the registered executor increments the effect count.
use jig_sdk::{Access, Action, Error, Firewall, Outcome, Policy, Value};
use std::sync::{
    Arc, Barrier, Mutex,
    atomic::{AtomicUsize, Ordering::SeqCst},
    mpsc,
};
use std::thread;
use std::time::Duration;
use std::{env, fs, path::Path, process::Command};

const EDITOR: &str = "editor";
const TOOL: &str = "publish";
const POST: &str = "posts/first";

fn draft(title: &str) -> Action {
    Action::new(TOOL, POST, Value::String(title.into()))
}

fn policy(access: Access) -> Policy {
    let mut policy = Policy::new();
    policy.grant(EDITOR, TOOL, POST, access).unwrap();
    policy
}

fn host(access: Access) -> (Firewall, Arc<AtomicUsize>) {
    let count = Arc::new(AtomicUsize::new(0));
    let calls = Arc::clone(&count);
    let mut builder = Firewall::builder();
    builder.register_role(EDITOR).unwrap();
    builder.register_role("reader").unwrap();
    builder
        .register_tool(
            TOOL,
            |action: &Action| {
                if action
                    .args
                    .as_str()
                    .is_some_and(|title| !title.trim().is_empty())
                {
                    Ok(())
                } else {
                    Err("expected a title".into())
                }
            },
            move |action: &Action| {
                calls.fetch_add(1, SeqCst);
                Ok(action.args.clone())
            },
        )
        .unwrap();
    (builder.build(policy(access)).unwrap(), count)
}

fn ticket(result: Result<Outcome, Error>) -> String {
    let Outcome::Pending(id) = result.unwrap() else {
        panic!("expected a pending review");
    };
    id
}

#[test]
fn only_the_exact_host_bound_role_tool_and_resource_can_execute() {
    let (firewall, count) = host(Access::Allow);
    assert!(matches!(firewall.bind("owner"), Err(Error::UnknownRole)));
    let reader = firewall.bind("reader").unwrap();
    assert!(matches!(
        reader.submit("read-1", draft("Denied")),
        Err(Error::Denied)
    ));
    let agent = firewall.bind(EDITOR).unwrap();
    for (index, (name, resource)) in [
        ("delete", POST),
        (TOOL, "posts/second"),
        (TOOL, "posts/first/extra"),
        (TOOL, "posts/First"),
        (TOOL, "posts/../first"),
    ]
    .into_iter()
    .enumerate()
    {
        let action = Action::new(name, resource, Value::String("Denied".into()));
        assert!(agent.submit(&format!("bad-{index}"), action).is_err());
    }
    assert_eq!(count.load(SeqCst), 0);
    let Outcome::Executed(value) = agent.submit("ok", draft("Exact")).unwrap() else {
        panic!("expected the registered executor");
    };
    assert_eq!(value, "Exact");
    assert_eq!(count.load(SeqCst), 1);
}

#[test]
fn invalid_arguments_reach_neither_approval_nor_execution() {
    for access in [Access::Review, Access::Allow] {
        let (firewall, count) = host(access);
        let agent = firewall.bind(EDITOR).unwrap();
        assert!(matches!(
            agent.submit("blank", draft(" ")),
            Err(Error::InvalidArguments)
        ));
        let malformed = Action::new(TOOL, POST, Value::Bool(true));
        assert!(agent.submit("wrong-type", malformed).is_err());
        assert_eq!(count.load(SeqCst), 0);
    }
}

#[test]
fn the_host_reviews_the_original_request_and_executes_it_once() {
    let (firewall, count) = host(Access::Review);
    let agent = firewall.bind(EDITOR).unwrap();
    let id = ticket(agent.submit("request-1", draft("Original")));
    assert!(matches!(
        agent.submit("request-1", draft("Replacement")),
        Err(Error::DuplicateRequest)
    ));
    assert!(
        firewall
            .bind("reader")
            .unwrap()
            .cancel("request-1")
            .is_err()
    );
    let review = firewall.review(&id).unwrap();
    assert_eq!(review.role, EDITOR);
    assert_eq!(review.request_id, "request-1");
    assert_eq!(review.ticket, id);
    assert_eq!(review.action.tool, TOOL);
    assert_eq!(review.action.resource, POST);
    assert_eq!(review.action.args, "Original");
    assert_eq!(count.load(SeqCst), 0);
    let Outcome::Executed(value) = firewall.approve(&id).unwrap() else {
        panic!("expected the reviewed action");
    };
    assert_eq!(value, "Original");
    assert!(firewall.approve(&id).is_err());
    assert!(firewall.reject(&id).is_err());
    assert!(agent.submit("request-1", draft("Original")).is_err());
    assert_eq!(count.load(SeqCst), 1);
}

#[test]
fn neither_cancelled_nor_rejected_actions_can_be_replayed() {
    let (firewall, count) = host(Access::Review);
    let agent = firewall.bind(EDITOR).unwrap();
    let cancelled = ticket(agent.submit("cancel", draft("One")));
    let rejected = ticket(agent.submit("reject", draft("Two")));
    assert!(matches!(agent.cancel("cancel"), Ok(Outcome::Cancelled)));
    assert!(matches!(firewall.reject(&rejected), Ok(Outcome::Rejected)));
    for id in [&cancelled, &rejected] {
        assert!(firewall.approve(id).is_err());
    }
    for key in ["cancel", "reject"] {
        assert!(agent.submit(key, draft("Replay")).is_err());
    }
    assert_eq!(count.load(SeqCst), 0);
}

#[test]
fn restoring_a_grant_does_not_revive_a_stale_ticket() {
    let (firewall, count) = host(Access::Review);
    let agent = firewall.bind(EDITOR).unwrap();
    let old = ticket(agent.submit("old", draft("Retired")));
    firewall.replace_policy(Policy::new()).unwrap();
    assert!(agent.submit("blocked", draft("Blocked")).is_err());
    firewall.replace_policy(policy(Access::Review)).unwrap();
    assert!(firewall.approve(&old).is_err());
    assert_eq!(count.load(SeqCst), 0);
    let current = ticket(agent.submit("new", draft("New")));
    assert!(matches!(
        firewall.approve(&current),
        Ok(Outcome::Executed(_))
    ));
    assert_eq!(count.load(SeqCst), 1);
}

#[test]
fn revocation_while_validation_is_running_prevents_dispatch() {
    let (started_tx, started_rx) = mpsc::channel();
    let (release_tx, release_rx) = mpsc::channel();
    let gate = Mutex::new(release_rx);
    let count = Arc::new(AtomicUsize::new(0));
    let calls = Arc::clone(&count);
    let mut builder = Firewall::builder();
    builder.register_role(EDITOR).unwrap();
    builder
        .register_tool(
            TOOL,
            move |_: &Action| {
                started_tx.send(()).unwrap();
                gate.lock()
                    .unwrap()
                    .recv_timeout(Duration::from_secs(5))
                    .map_err(|_| "validation gate timed out".to_owned())?;
                Ok(())
            },
            move |_: &Action| {
                calls.fetch_add(1, SeqCst);
                Ok(Value::Null)
            },
        )
        .unwrap();
    let firewall = builder.build(policy(Access::Allow)).unwrap();
    let agent = firewall.bind(EDITOR).unwrap();
    let submitting = thread::spawn(move || agent.submit("racing", draft("One")));
    started_rx.recv_timeout(Duration::from_secs(5)).unwrap();
    firewall.replace_policy(Policy::new()).unwrap();
    release_tx.send(()).unwrap();
    assert!(matches!(
        submitting.join().unwrap(),
        Err(Error::PolicyChanged | Error::Denied)
    ));
    assert_eq!(count.load(SeqCst), 0);
}

fn concurrent_successes(attempt: impl Fn() -> bool + Sync) -> usize {
    const WORKERS: usize = 8;
    let start = Barrier::new(WORKERS);
    thread::scope(|scope| {
        let handles: Vec<_> = (0..WORKERS)
            .map(|_| {
                scope.spawn(|| {
                    start.wait();
                    attempt()
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| usize::from(h.join().unwrap()))
            .sum()
    })
}

#[test]
fn eight_simultaneous_retries_have_one_effect() {
    let (firewall, count) = host(Access::Allow);
    let agent = firewall.bind(EDITOR).unwrap();
    let successes = concurrent_successes(|| {
        matches!(agent.submit("same", draft("One")), Ok(Outcome::Executed(_)))
    });
    assert_eq!(successes, 1);
    assert_eq!(count.load(SeqCst), 1);
}

#[test]
fn eight_simultaneous_approvals_have_one_effect() {
    let (firewall, count) = host(Access::Review);
    let id = ticket(firewall.bind(EDITOR).unwrap().submit("once", draft("One")));
    let successes =
        concurrent_successes(|| matches!(firewall.approve(&id), Ok(Outcome::Executed(_))));
    assert_eq!(successes, 1);
    assert_eq!(count.load(SeqCst), 1);
}

#[test]
fn a_failed_executor_is_not_replayed_after_an_uncertain_effect() {
    let mut builder = Firewall::builder();
    builder.register_role(EDITOR).unwrap();
    let count = Arc::new(AtomicUsize::new(0));
    let calls = Arc::clone(&count);
    builder
        .register_tool(
            TOOL,
            |_: &Action| Ok(()),
            move |_: &Action| {
                calls.fetch_add(1, SeqCst);
                Err("connection dropped after dispatch".into())
            },
        )
        .unwrap();
    let firewall = builder.build(policy(Access::Review)).unwrap();
    let agent = firewall.bind(EDITOR).unwrap();
    let id = ticket(agent.submit("uncertain", draft("One")));
    assert!(matches!(firewall.approve(&id), Err(Error::ToolFailed)));
    assert!(firewall.approve(&id).is_err());
    assert!(agent.submit("uncertain", draft("One")).is_err());
    assert_eq!(count.load(SeqCst), 1);
}

// Both the parent and a new copy of this test binary use the same private directory.
// Each execution creates a distinct marker, independent of SDK status reporting.
fn submit_with_receipts(root: &Path) -> Result<Outcome, Error> {
    let mut builder = Firewall::builder();
    builder.receipt_dir(root.join("receipts"))?;
    builder.register_role(EDITOR)?;
    let effects = root.join("effects");
    builder.register_tool(
        TOOL,
        |_: &Action| Ok(()),
        move |_: &Action| {
            tempfile::NamedTempFile::new_in(&effects)
                .and_then(|file| file.keep().map_err(|e| e.error))
                .map_err(|e| e.to_string())?;
            Ok(Value::Null)
        },
    )?;
    builder
        .build(policy(Access::Allow))?
        .bind(EDITOR)?
        .submit("stable-id", draft("Never persisted"))
}

#[test]
fn restarting_the_host_does_not_replay_an_executed_request() {
    const FLAG: &str = "JIG_SDK_TEST_RESTARTED_HOST";
    if env::var_os(FLAG).is_some() {
        assert_eq!(
            submit_with_receipts(Path::new(".")),
            Err(Error::DuplicateRequest)
        );
        return;
    }
    let root = tempfile::tempdir().unwrap();
    fs::create_dir(root.path().join("effects")).unwrap();
    fs::create_dir(root.path().join("receipts")).unwrap();
    assert_eq!(
        submit_with_receipts(root.path()),
        Ok(Outcome::Executed(Value::Null))
    );
    let mut child = Command::new(env::current_exe().unwrap());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        child.creation_flags(0x0800_0000);
    }
    let result = child
        .current_dir(root.path())
        .env(FLAG, "1")
        .args([
            "--exact",
            "restarting_the_host_does_not_replay_an_executed_request",
        ])
        .output()
        .unwrap();
    assert!(result.status.success(), "{result:?}");
    assert!(String::from_utf8_lossy(&result.stdout).contains("1 passed"));
    assert_eq!(
        fs::read_dir(root.path().join("effects")).unwrap().count(),
        1
    );
    let mut files = fs::read_dir(root.path().join("receipts")).unwrap();
    let receipt = files.next().unwrap().unwrap();
    assert!(files.next().is_none());
    assert_eq!(receipt.metadata().unwrap().len(), 0);
    let name = receipt.file_name();
    assert!(!name.to_string_lossy().contains("stable-id"));
}

#[test]
fn separate_hosts_contending_for_one_receipt_dispatch_exactly_once() {
    let root = tempfile::tempdir().unwrap();
    fs::create_dir(root.path().join("effects")).unwrap();
    fs::create_dir(root.path().join("receipts")).unwrap();
    let successes = concurrent_successes(|| match submit_with_receipts(root.path()) {
        Ok(Outcome::Executed(Value::Null)) => true,
        Err(Error::DuplicateRequest) => false,
        other => panic!("unexpected reservation result {other:?}"),
    });
    assert_eq!(successes, 1);
    assert_eq!(
        fs::read_dir(root.path().join("effects")).unwrap().count(),
        1
    );
    assert_eq!(
        fs::read_dir(root.path().join("receipts")).unwrap().count(),
        1
    );
}
