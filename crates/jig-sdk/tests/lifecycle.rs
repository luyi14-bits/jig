//! Lifecycle tests use host observations rather than trusting tool responses.
use jig_sdk::{Access, Action, Error, Firewall, Outcome, Policy, Status, Value};
use std::sync::{
    Arc,
    atomic::{AtomicBool, AtomicUsize, Ordering::SeqCst},
    mpsc,
};
use std::time::Duration;

const ROLE: &str = "job";
const TOOL: &str = "draft";
const TARGET: &str = "documents/foo";
fn grant(access: Access) -> Policy {
    let mut p = Policy::new();
    p.grant(ROLE, TOOL, TARGET, access).unwrap();
    p
}
fn action() -> Action {
    Action::new(TOOL, TARGET, Value::Null)
}
fn pending(decision: Outcome) -> String {
    let Outcome::Pending(id) = decision else {
        panic!("expected pending")
    };
    id
}

#[test]
fn duplicate_registration_and_an_invalid_reload_leave_the_previous_handler_and_grants_intact() {
    let mut b = Firewall::builder();
    b.register_role(ROLE).unwrap();
    assert_eq!(b.register_role(ROLE), Err(Error::DuplicateRole));
    b.register_tool(TOOL, |_| Ok(()), |_| Ok(Value::Bool(true)))
        .unwrap();
    assert_eq!(
        b.register_tool(TOOL, |_| Ok(()), |_| panic!("replacement ran")),
        Err(Error::DuplicateTool)
    );
    let host = b.build(grant(Access::Allow)).unwrap();
    let a = host.bind(ROLE).unwrap();
    let ticket = pending(a.request_review("one", action()).unwrap());
    let mut invalid = Policy::new();
    invalid
        .grant(ROLE, "unregistered", TARGET, Access::Allow)
        .unwrap();
    assert_eq!(host.replace_policy(invalid), Err(Error::UnknownTool));
    assert_eq!(
        host.approve(&ticket),
        Ok(Outcome::Executed(Value::Bool(true)))
    );
    assert_eq!(host.status(ROLE, "one"), Ok(Status::Executed));
}

#[test]
fn changed_resource_state_is_checked_again_on_approval() {
    let mut b = Firewall::builder();
    b.register_role(ROLE).unwrap();
    let available = Arc::new(AtomicBool::new(true));
    let check = available.clone();
    let calls = Arc::new(AtomicUsize::new(0));
    let count = calls.clone();
    b.register_tool(
        TOOL,
        move |_| {
            check
                .load(SeqCst)
                .then_some(())
                .ok_or_else(|| "unavailable".into())
        },
        move |_| {
            count.fetch_add(1, SeqCst);
            Ok(Value::Null)
        },
    )
    .unwrap();
    let host = b.build(grant(Access::Review)).unwrap();
    let id = pending(host.bind(ROLE).unwrap().submit("op", action()).unwrap());
    available.store(false, SeqCst);
    assert_eq!(host.approve(&id), Err(Error::InvalidArguments));
    assert_eq!(host.approve(&id), Err(Error::NotPending));
    assert_eq!(host.status(ROLE, "op"), Ok(Status::Failed));
    assert_eq!(calls.load(SeqCst), 0);
}

#[test]
fn cancellation_can_win_during_review_validation() {
    let mut b = Firewall::builder();
    b.register_role(ROLE).unwrap();
    let calls = Arc::new(AtomicUsize::new(0));
    let count = calls.clone();
    let (start, started) = mpsc::channel();
    let (release, wait) = mpsc::channel();
    let wait = std::sync::Mutex::new(wait);
    let first = AtomicBool::new(true);
    b.register_tool(
        TOOL,
        move |_| {
            if !first.swap(false, SeqCst) {
                start.send(()).unwrap();
                wait.lock()
                    .unwrap()
                    .recv_timeout(Duration::from_secs(4))
                    .unwrap();
            }
            Ok(())
        },
        move |_| {
            count.fetch_add(1, SeqCst);
            Ok(Value::Null)
        },
    )
    .unwrap();
    let host = b.build(grant(Access::Review)).unwrap();
    let a = host.bind(ROLE).unwrap();
    let id = pending(a.submit("op", action()).unwrap());
    let h = host.clone();
    let thread = std::thread::spawn(move || h.approve(&id));
    started.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_eq!(a.cancel("op"), Ok(Outcome::Cancelled));
    release.send(()).unwrap();
    assert_eq!(thread.join().unwrap(), Err(Error::Cancelled));
    assert_eq!(host.status(ROLE, "op"), Ok(Status::Cancelled));
    assert_eq!(calls.load(SeqCst), 0);
}

#[test]
fn bounded_ledger_never_evicts_a_previous_claim_or_accepts_an_oversized_payload() {
    let mut b = Firewall::builder();
    assert_eq!(b.capacity(0), Err(Error::InvalidCapacity));
    b.capacity(1).unwrap();
    b.register_role(ROLE).unwrap();
    b.register_tool(TOOL, |_| Ok(()), |_| Ok(Value::Null))
        .unwrap();
    let host = b.build(grant(Access::Allow)).unwrap();
    let a = host.bind(ROLE).unwrap();
    let large = Action::new(TOOL, TARGET, Value::String("a".repeat(256 * 1024)));
    assert_eq!(a.submit("o", large), Err(Error::TooLarge));
    assert_eq!(
        a.submit("op1", action()),
        Ok(Outcome::Executed(Value::Null))
    );
    assert_eq!(a.submit("op2", action()), Err(Error::CapacityExceeded));
    assert_eq!(a.submit("op1", action()), Err(Error::DuplicateRequest));
}

#[test]
fn disappearing_receipt_storage_cannot_silently_turn_into_memory_only_mode() {
    let mut b = Firewall::builder();
    let dir = tempfile::tempdir().unwrap();
    b.receipt_dir(dir.path()).unwrap();
    b.register_role(ROLE).unwrap();
    b.register_tool(TOOL, |_| Ok(()), |_| panic!("should never be called"))
        .unwrap();
    let host = b.build(grant(Access::Allow)).unwrap();
    dir.close().unwrap();
    let err = host
        .bind(ROLE)
        .unwrap()
        .submit("test", action())
        .unwrap_err();
    assert_eq!(err, Error::StorageUnavailable);
    assert_eq!(err.code(), "storage_unavailable");
    assert_eq!(host.status(ROLE, "test"), Err(Error::NoSuchRequest));
}

#[test]
fn host_callback_panics_do_not_poison_the_firewall_or_replay_an_effect() {
    let mut b = Firewall::builder();
    b.register_role(ROLE).unwrap();
    let calls = Arc::new(AtomicUsize::new(0));
    let count = calls.clone();
    b.register_tool(
        TOOL,
        |_| Ok(()),
        move |_| {
            if count.fetch_add(1, SeqCst) == 0 {
                panic!("unknown result")
            }
            Ok(Value::Null)
        },
    )
    .unwrap();
    let host = b.build(grant(Access::Allow)).unwrap();
    let a = host.bind(ROLE).unwrap();
    assert_eq!(a.submit("op1", action()), Err(Error::ToolFailed));
    assert_eq!(a.submit("op1", action()), Err(Error::DuplicateRequest));
    assert_eq!(
        a.submit("op2", action()),
        Ok(Outcome::Executed(Value::Null))
    );
    assert_eq!(calls.load(SeqCst), 2);
}
