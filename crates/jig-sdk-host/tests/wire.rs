//! Drive the shipped executable over both pipes. No in-process SDK or dispatcher mocks.
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, BufReader, Write},
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver, RecvTimeoutError, Sender},
    thread,
    time::{Duration, Instant},
};

const TIMEOUT: Duration = Duration::from_secs(5);

struct Host {
    child: Child,
    input: Option<Sender<Vec<u8>>>,
    output: Receiver<io::Result<String>>,
    seq: u64,
}

impl Host {
    fn spawn() -> Self {
        let mut command = Command::new(env!("CARGO_BIN_EXE_jig-sdk-host"));
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        // Keep both blocking pipe operations off the test thread. In particular,
        // a bad reader must not stall the suite halfway through an oversized frame.
        let (input, writes) = mpsc::channel::<Vec<u8>>();
        thread::spawn(move || {
            for bytes in writes {
                if stdin.write_all(&bytes).is_err() {
                    break;
                }
            }
        });
        let (reads, output) = mpsc::sync_channel(4);
        thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                if reads.send(line).is_err() {
                    break;
                }
            }
        });
        Self {
            child,
            input: Some(input),
            output,
            seq: 0,
        }
    }

    fn init(config: Value) -> Self {
        let mut host = Self::spawn();
        let ready = host.call(config, "ready");
        assert_eq!(ready["version"], env!("CARGO_PKG_VERSION"));
        host
    }

    fn write(&self, bytes: Vec<u8>) {
        self.input.as_ref().unwrap().send(bytes).unwrap();
    }

    fn reply(&self, mut value: Value) {
        value["v"] = json!(1);
        value["seq"] = json!(self.seq);
        let mut line = serde_json::to_vec(&value).unwrap();
        line.push(b'\n');
        self.write(line);
    }

    fn send(&mut self, op: Value) {
        self.seq += 1;
        self.reply(op);
    }

    #[track_caller]
    fn read(&self, event: &str) -> Value {
        let line = self.output.recv_timeout(TIMEOUT).unwrap().unwrap();
        let frame: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(frame["v"], 1);
        assert_eq!(frame["seq"], self.seq);
        assert_eq!(frame["event"], event, "{frame}");
        frame
    }

    #[track_caller]
    fn result(&self, status: &str) -> Value {
        let frame = self.read("result");
        assert_eq!(frame["status"], status);
        frame
    }

    fn call(&mut self, op: Value, status: &str) -> Value {
        self.send(op);
        self.result(status)
    }

    fn error(&self, code: &str) {
        assert_eq!(
            self.read("error"),
            json!({"v":1,"seq":self.seq,"event":"error","code":code})
        );
    }

    fn fails(&mut self, op: Value, code: &str) {
        self.send(op);
        self.error(code);
    }

    fn callback(&self, event: &str) {
        assert_eq!(
            self.read(event),
            json!({"v":1,"seq":self.seq,"event":event,"action":action()})
        );
    }

    fn validate(&self, ok: bool) {
        self.callback("validate");
        self.reply(json!({"op":"validated","ok":ok}));
    }

    fn execute(&self) {
        self.callback("execute");
        let output = json!({"saved":true,"body":["ok",null,17]});
        self.reply(json!({"op":"completed","ok":true,"output":output}));
        assert_eq!(self.result("executed")["output"], output);
    }

    fn queue(&mut self, op: Value) -> String {
        self.send(op);
        self.validate(true);
        let ticket = self.result("pending")["ticket"]
            .as_str()
            .unwrap()
            .to_owned();
        assert!(!ticket.is_empty());
        ticket
    }

    fn state(&mut self, id: &str, state: &str) {
        let r = self.call(
            json!({"op":"status","role":"editor","request_id":id}),
            "state",
        );
        assert_eq!(r["state"], state);
    }

    fn close(mut self) {
        self.call(json!({"op":"close"}), "closed");
        self.exit(true);
    }

    #[track_caller]
    fn exit(mut self, success: bool) {
        let deadline = Instant::now() + TIMEOUT;
        loop {
            if let Some(status) = self.child.try_wait().unwrap() {
                // A panic or an operating system crash is not a protocol rejection.
                assert_eq!(status.code(), Some(if success { 0 } else { 1 }), "{status}");
                break;
            }
            assert!(Instant::now() < deadline, "host did not exit");
            thread::sleep(Duration::from_millis(5));
        }
        // Observe EOF, including any extra callback already buffered before exit.
        assert!(matches!(
            self.output.recv_timeout(TIMEOUT),
            Err(RecvTimeoutError::Disconnected)
        ));
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn config(access: &str) -> Value {
    json!({"op":"init","roles":["editor","viewer"],"tools":["draft","send"],
        "grants":[{"role":"editor","tool":"draft","resource":"posts/first","access":access}]})
}

fn action() -> Value {
    json!({"tool":"draft","resource":"posts/first","args":{"body":"\u{8349}\u{7a3f}\n\"one\"","flags":[true,null]}})
}

fn submit(id: &str) -> Value {
    json!({"op":"submit","role":"editor","request_id":id,"action":action()})
}

#[test]
fn invalid_configuration_returns_a_typed_error_without_opening_a_session() {
    for (field, value, code) in [
        ("roles", json!(["editor", "editor"]), "duplicate_role"),
        ("tools", json!(["draft", "draft"]), "duplicate_tool"),
        ("capacity", json!(0), "invalid_capacity"),
        ("receipt_dir", json!("relative/path"), "storage_unavailable"),
    ] {
        let mut init = config("allow");
        init[field] = value;
        let mut h = Host::spawn();
        h.fails(init, code);
        h.exit(true);
    }
}

#[test]
fn deny_before_validation_then_dispatch_only_the_exact_grant_once() {
    let mut init = config("allow");
    init["capacity"] = json!(1);
    let mut h = Host::init(init);
    for (field, value, code) in [
        ("/role", "viewer", "denied"),
        ("/role", "admin", "unknown_role"),
        ("/action/resource", "posts/first/other", "denied"),
        ("/action/tool", "send", "denied"),
        ("/action/tool", "unregistered", "unknown_tool"),
    ] {
        let mut op = submit("one");
        *op.pointer_mut(field).unwrap() = json!(value);
        h.fails(op, code);
    }
    h.send(submit("one"));
    h.validate(true);
    h.execute();
    h.state("one", "executed");
    h.fails(submit("one"), "duplicate_request");
    h.fails(submit("two"), "capacity_exceeded");
    h.close();
}

#[test]
fn approval_revalidates_the_reviewed_snapshot_and_consumes_the_ticket() {
    let mut h = Host::init(config("review"));
    let ticket = h.queue(submit("one"));
    let snapshot =
        json!({"ticket":ticket,"role":"editor","request_id":"one","revision":1,"action":action()});
    h.state("one", "pending");
    assert_eq!(
        h.call(json!({"op":"review","ticket":ticket}), "review")["review"],
        snapshot
    );
    assert_eq!(
        h.call(json!({"op":"pending"}), "pending_list")["reviews"],
        json!([snapshot])
    );
    h.send(json!({"op":"approve","ticket":ticket}));
    h.validate(true);
    h.execute();
    h.fails(json!({"op":"approve","ticket":ticket}), "not_pending");
    assert_eq!(
        h.call(json!({"op":"pending"}), "pending_list")["reviews"],
        json!([])
    );
    h.close();
}

#[test]
fn forced_review_rejection_and_role_scoped_cancellation_never_dispatch() {
    let mut init = config("allow");
    let mut grant = init["grants"][0].clone();
    grant["role"] = json!("viewer");
    grant["access"] = json!("review");
    init["grants"].as_array_mut().unwrap().push(grant);
    let mut h = Host::init(init);
    let mut op = submit("one");
    op["force_review"] = json!(true);
    let first = h.queue(op);
    let cancel = json!({"op":"cancel","role":"viewer","request_id":"one"});
    h.fails(cancel.clone(), "no_such_request");
    let mut other = submit("one");
    other["role"] = json!("viewer");
    let second = h.queue(other);
    assert_ne!(first, second);
    h.call(cancel, "cancelled");
    h.fails(json!({"op":"approve","ticket":second}), "not_pending");
    h.state("one", "pending");
    h.call(json!({"op":"reject","ticket":first}), "rejected");
    h.state("one", "rejected");
    h.fails(json!({"op":"approve","ticket":first}), "not_pending");
    h.close();
}

#[test]
fn invalid_reload_is_atomic_and_restoring_grants_cannot_revive_a_ticket() {
    let mut h = Host::init(config("review"));
    let ticket = h.queue(submit("one"));
    let mut invalid = config("allow")["grants"].clone();
    invalid[0]["role"] = json!("unregistered");
    h.fails(
        json!({"op":"replace_policy","grants":invalid}),
        "unknown_role",
    );
    h.state("one", "pending");
    h.call(json!({"op":"replace_policy","grants":[]}), "updated");
    h.state("one", "revoked");
    h.fails(submit("two"), "denied");
    h.call(
        json!({"op":"replace_policy","grants":config("allow")["grants"]}),
        "updated",
    );
    h.fails(json!({"op":"approve","ticket":ticket}), "not_pending");
    h.send(submit("two"));
    h.validate(true);
    h.execute();
    h.close();
}

#[test]
fn failed_callbacks_are_terminal_for_the_request_but_not_the_connection() {
    let mut h = Host::init(config("allow"));
    h.send(submit("bad"));
    h.validate(false);
    h.error("invalid_arguments");
    let mut op = submit("changed");
    op["force_review"] = json!(true);
    let ticket = h.queue(op);
    h.send(json!({"op":"approve","ticket":ticket}));
    h.validate(false);
    h.error("invalid_arguments");
    h.send(submit("handler"));
    h.validate(true);
    h.callback("execute");
    h.reply(json!({"op":"completed","ok":false,"output":null}));
    h.error("tool_failed");
    for id in ["bad", "changed", "handler"] {
        h.state(id, "failed");
        h.fails(submit(id), "duplicate_request");
    }
    h.close();
}

#[test]
fn disconnect_during_a_callback_never_retries_or_releases_the_receipt() {
    let dir = tempfile::tempdir().unwrap();
    let mut init = config("allow");
    init["receipt_dir"] = json!(dir.path());
    for id in ["validate", "execute"] {
        let mut h = Host::init(init.clone());
        h.send(submit(id));
        if id == "execute" {
            h.validate(true);
        }
        h.callback(id);
        drop(h.input.take());
        h.exit(false);
        let mut reopened = Host::init(init.clone());
        reopened.fails(submit(id), "duplicate_request");
        reopened.close();
    }
}

#[test]
fn a_clean_restart_retains_claims_but_never_replays_or_restores_actions() {
    let dir = tempfile::tempdir().unwrap();
    let mut init = config("allow");
    init["receipt_dir"] = json!(dir.path());
    let mut h = Host::init(init.clone());
    h.send(submit("saved"));
    h.validate(true);
    h.execute();
    let mut op = submit("queued");
    op["force_review"] = json!(true);
    let ticket = h.queue(op);
    h.close();
    let mut reopened = Host::init(init);
    reopened.fails(submit("saved"), "duplicate_request");
    reopened.fails(submit("queued"), "duplicate_request");
    reopened.fails(json!({"op":"approve","ticket":ticket}), "not_pending");
    assert_eq!(
        reopened.call(json!({"op":"pending"}), "pending_list")["reviews"],
        json!([])
    );
    reopened.close();
}

#[test]
fn wrong_version_sequence_or_phase_cannot_authorize_dispatch() {
    for invalid in [
        json!({"v":1,"seq":3,"op":"validated","ok":true}),
        json!({"v":2,"seq":2,"op":"validated","ok":true}),
        json!({"v":1,"seq":2,"op":"completed","ok":true,"output":null}),
        json!({"v":1,"seq":2,"op":"validated","ok":true,"action":action()}),
    ] {
        let mut h = Host::init(config("allow"));
        h.send(submit("one"));
        h.callback("validate");
        h.write(format!("{invalid}\n").into_bytes());
        h.exit(false);
    }
}

#[test]
fn stale_or_repeated_callback_reply_never_triggers_a_second_execute() {
    for invalid in [
        json!({"v":1,"seq":1,"op":"completed","ok":true,"output":null}),
        json!({"v":1,"seq":2,"op":"validated","ok":true}),
    ] {
        let mut h = Host::init(config("allow"));
        h.send(submit("one"));
        h.validate(true);
        h.callback("execute");
        h.write(format!("{invalid}\n").into_bytes());
        h.exit(false);
    }
}

#[test]
fn malformed_request_or_repeated_sequence_terminates_the_session() {
    for line in [
        &b"{bad json}"[..],
        b"\xff",
        br#"{"v":1,"seq":1,"op":"pending"}"#,
        br#"{"v":1,"seq":2,"op":"pending","approved":true}"#,
        br#"{"v":1,"seq":2,"seq":2,"op":"pending"}"#,
        br#"{"v":1,"seq":2,"op":"init","roles":[],"tools":[],"grants":[]}"#,
        br#"{"v":1,"seq":2,"op":"replace_policy","grants":[["editor","draft","posts/first","allow"]]}"#,
        br#"{"v":1,"seq":2,"op":"submit","role":"editor","request_id":"one","action":["draft","posts/first",{}]}"#,
        br#"{"v":1,"seq":2,"op":"submit","role":"editor","request_id":"one","action":{"tool":"draft","resource":"posts/first","args":[{"x":1,"\u0078":2}]}}"#,
    ] {
        let h = Host::init(config("allow"));
        h.write([line, b"\n"].concat());
        h.exit(false);
    }
}

#[test]
fn the_first_frame_must_initialize_a_versioned_session() {
    for invalid in [
        json!({"v":1,"seq":1,"op":"pending"}),
        json!({"v":1,"seq":1,"op":"validated","ok":true}),
        json!({"v":1,"seq":1,"op":"init","roles":[],"tools":[]}),
        json!({"v":1,"seq":1,"op":"init","roles":[],"tools":[],"grants":[],"capacity":null}),
        json!({"v":1,"seq":1,"op":"init","roles":[],"tools":[],"grants":[],"receipt_dir":null}),
    ] {
        let h = Host::spawn();
        h.write(format!("{invalid}\n").into_bytes());
        h.exit(false);
    }
}

#[test]
fn pending_list_can_exceed_the_input_frame_limit_without_truncation() {
    let mut h = Host::init(config("review"));
    let body = "x".repeat(220 * 1024);
    let mut tickets = Vec::new();
    for n in 0..5 {
        let mut op = submit(&format!("big-{n}"));
        op["action"]["args"] = json!(body);
        h.send(op);
        assert_eq!(h.read("validate")["action"]["args"], body);
        h.reply(json!({"op":"validated","ok":true}));
        tickets.push(h.result("pending")["ticket"].as_str().unwrap().to_owned());
    }
    let list = h.call(json!({"op":"pending"}), "pending_list");
    for review in list["reviews"].as_array().unwrap() {
        assert_eq!(review["action"]["args"], body);
        let i = tickets.iter().position(|t| t == &review["ticket"]).unwrap();
        tickets.swap_remove(i);
    }
    assert!(tickets.is_empty());
    h.close();
}

#[test]
fn eof_does_not_commit_an_unterminated_request_or_callback() {
    for callback in [false, true] {
        let mut h = Host::init(config("allow"));
        let line = if callback {
            h.send(submit("one"));
            h.callback("validate");
            json!({"v":1,"seq":2,"op":"validated","ok":true})
        } else {
            json!({"v":1,"seq":2,"op":"pending"})
        };
        h.write(serde_json::to_vec(&line).unwrap());
        drop(h.input.take());
        h.exit(false);
    }
}

#[test]
fn input_limit_includes_the_newline_and_is_distinct_from_the_argument_limit() {
    let mut h = Host::init(config("allow"));
    let mut too_large = submit("one");
    too_large["action"]["args"] = json!("a".repeat(256 * 1024));
    h.fails(too_large, "too_large");
    h.seq += 1;
    let mut line = format!(r#"{{"v":1,"seq":{},"op":"pending"}}"#, h.seq).into_bytes();
    line.resize(1024 * 1024 - 1, b' ');
    line.push(b'\n');
    h.write(line);
    h.result("pending_list");
    h.send(submit("one"));
    h.validate(true);
    h.callback("execute");
    let mut reply = serde_json::to_vec(&json!({
        "v":1,"seq":h.seq,"op":"completed","ok":true,"output":null
    }))
    .unwrap();
    reply.resize(1024 * 1024, b' ');
    reply.push(b'\n');
    h.write(reply);
    h.exit(false);
}

#[test]
fn frame_limit_applies_to_requests_and_callback_replies_before_newline() {
    for callback in [false, true] {
        let mut h = Host::init(config("allow"));
        if callback {
            h.send(submit("one"));
            h.callback("validate");
        }
        // Valid JSON followed by too much whitespace and no delimiter. A reader
        // that waits for a newline before checking the size would block here.
        let mut bytes = if callback {
            br#"{"v":1,"seq":2,"op":"validated","ok":true}"#.to_vec()
        } else {
            br#"{"v":1,"seq":2,"op":"pending"}"#.to_vec()
        };
        bytes.resize(1024 * 1024 + 2, b' ');
        h.write(bytes);
        h.exit(false);
    }
}
