//! Drive the same private language host used by the wheels and npm packages.
//! Real guest tests need absolute JIG_TEST_PYTHON and JIG_TEST_NODE paths.
#![forbid(unsafe_code)]

use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Write},
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver},
    thread,
    time::Duration,
};

struct Host {
    child: Child,
    output: Receiver<String>,
    seq: u64,
}

impl Host {
    fn new() -> Self {
        Self::open(None)
    }

    fn open(receipts: Option<&std::path::Path>) -> Self {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_jig-sdk-host"));
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
        }
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let stdout = child.stdout.take().unwrap();
        let (tx, output) = mpsc::sync_channel(4);
        thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if tx.send(line).is_err() {
                    break;
                }
            }
        });
        let mut host = Self {
            child,
            output,
            seq: 0,
        };
        let mut init = json!({"op":"init","roles":["editor","viewer"],"tools":["draft"],
                "grants":[{"role":"editor","tool":"draft","resource":"posts/first","access":"allow"}]});
        if let Some(path) = receipts {
            init["receipt_dir"] = json!(path);
        }
        let ready = host.call(init, "ready");
        assert_eq!(ready["version"], env!("CARGO_PKG_VERSION"));
        host
    }

    fn reply(&mut self, mut data: Value) {
        data["v"] = json!(1);
        data["seq"] = json!(self.seq);
        writeln!(self.child.stdin.as_mut().unwrap(), "{data}").unwrap();
    }

    fn send(&mut self, data: Value) {
        self.seq += 1;
        self.reply(data);
    }

    #[track_caller]
    fn read(&self, event: &str) -> Value {
        let line = self.output.recv_timeout(Duration::from_secs(35)).unwrap();
        let frame: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(frame["v"], 1);
        assert_eq!(frame["seq"], self.seq);
        assert_eq!(frame["event"], event, "{frame}");
        frame
    }

    #[track_caller]
    fn result(&self, status: &str) -> Value {
        let frame = self.read("result");
        assert_eq!(frame["status"], status, "{frame}");
        frame
    }

    #[track_caller]
    fn call(&mut self, data: Value, status: &str) -> Value {
        self.send(data);
        self.result(status)
    }

    #[track_caller]
    fn error(&self, code: &str) {
        assert_eq!(
            self.read("error"),
            json!({"v":1,"seq":self.seq,"event":"error","code":code})
        );
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[test]
fn capabilities_are_explicit_and_missing_runtime_never_launches() {
    let mut host = Host::new();
    let info = host.call(json!({"op":"capabilities"}), "capabilities");
    if cfg!(windows) {
        assert_eq!(info["backend"], "windows-lpac");
        assert_eq!(info["runtimes"], json!(["python", "node"]));
    } else {
        assert_eq!(info["backend"], "unsupported");
        assert_eq!(info["runtimes"], json!([]));
    }
    let dir = tempfile::tempdir().unwrap();
    let script = dir.path().join("no-default.py");
    std::fs::write(&script, "raise SystemExit(29)").unwrap();
    let mut launch = json!({"op":"isolate","role":"editor","runtime":"python",
                            "executable":dir.path().join("python.exe"),"script":script,
                            "args":[],"files":[],"timeout_secs":5});
    host.send(launch.clone());
    host.error("isolation_failed");
    launch["role"] = json!("not-registered");
    host.send(launch);
    host.error("unknown_role");
    assert_eq!(
        host.call(json!({"op":"pending"}), "pending_list")["reviews"],
        json!([])
    );
    host.call(json!({"op":"close"}), "closed");
}

#[test]
fn isolate_requires_named_dependencies_and_rejects_identity_or_permission_overrides() {
    let base = json!({"op":"isolate","role":"editor","runtime":"node",
                      "executable":"node.exe","script":"program.js",
                      "args":[],"files":[],"timeout_secs":5});
    for (field, invalid) in [
        ("files", json!([["source", "target"]])),
        (
            "files",
            json!([{"source":"data.txt","target":"a","write":true}]),
        ),
        ("grants", json!([])),
        ("env", json!({"X":"exported"})),
        ("timeout_secs", json!(null)),
    ] {
        let mut host = Host::new();
        let mut malformed = base.clone();
        malformed[field] = invalid;
        host.send(malformed);
        assert!(
            matches!(
                host.output.recv_timeout(Duration::from_secs(5)),
                Err(mpsc::RecvTimeoutError::Disconnected)
            ),
            "field: {field}"
        );
        assert_eq!(host.child.wait().unwrap().code(), Some(1));
    }
}

#[cfg(windows)]
mod windows {
    use super::*;
    use std::{
        env, fs,
        os::windows::process::CommandExt,
        path::{Path, PathBuf},
    };

    // Each guest reads only a declared file in its private image. It checks every
    // byte-level request's parsed answer, including the absence of any ticket.
    const PYTHON: &str = r#"
import json, sys, time
with open('inputs/plan.json', encoding='utf-8') as f:
    plan = json.load(f)
if sys.argv[1:] != ['--guest-arg', 'two words']:
    sys.exit(9)
for i, (wire, expected) in enumerate(plan['frames']):
    print(wire, flush=True)
    if json.loads(sys.stdin.readline()) != expected:
        sys.exit(10 + i)
if plan.get('wait'):
    time.sleep(60)
sys.exit(23)
"#;

    const NODE: &str = r#"
const fs = require('node:fs');
const { isDeepStrictEqual } = require('node:util');
const plan = JSON.parse(fs.readFileSync('inputs/plan.json', 'utf8'));
if (!isDeepStrictEqual(process.argv.slice(2), ['--guest-arg', 'two words'])) process.exit(9);
for (const [i, [wire, expected]] of plan.frames.entries()) {
  fs.writeSync(1, wire + '\n');
  const b = Buffer.alloc(1);
  let reply = '';
  while (fs.readSync(0, b, 0, 1, null) === 1 && b[0] !== 10) reply += String.fromCharCode(b[0]);
  if (!isDeepStrictEqual(JSON.parse(reply), expected)) process.exit(10 + i);
}
if (plan.truncated) fs.writeSync(1, '{"request_id":"unfinished"');
process.exit(23);
"#;

    fn program(dir: &Path, runtime: &str, role: &str, plan: Value) -> Value {
        let (var, filename, body) = match runtime {
            "python" => ("JIG_TEST_PYTHON", "source script.py", PYTHON),
            "node" => ("JIG_TEST_NODE", "source script.cjs", NODE),
            _ => unreachable!(),
        };
        let executable = PathBuf::from(env::var_os(var).unwrap_or_else(|| panic!("set {var}")));
        assert!(
            executable.is_absolute() && executable.is_file(),
            "check {var}"
        );
        let script = dir.join(filename);
        let source = dir.join("private plan.json");
        fs::write(&script, body).unwrap();
        fs::write(&source, plan.to_string()).unwrap();
        json!({"op":"isolate","role":role,"runtime":runtime,"executable":executable,
               "script":script,"args":["--guest-arg","two words"],
               "files":[{"source":source,"target":"inputs/plan.json"}],"timeout_secs":10})
    }

    fn action(text: &str) -> Value {
        json!({"tool":"draft","resource":"posts/first","args":{"text":text}})
    }

    fn request(id: &str, text: &str) -> Value {
        let mut r = action(text);
        r["request_id"] = json!(id);
        r
    }

    fn denied(code: &str) -> Value {
        json!({"status":"denied","code":code})
    }

    impl Host {
        fn validate(&mut self, text: &str, accept: bool) {
            assert_eq!(self.read("validate")["action"], action(text));
            self.reply(json!({"op":"validated","ok":accept}));
        }

        fn existing(&mut self) -> Value {
            self.send(json!({"op":"submit","role":"editor","request_id":"prior",
                             "force_review":true,"action":action("old")}));
            self.validate("old", true);
            let old = self.result("pending");
            self.call(json!({"op":"review","ticket":old["ticket"]}), "review")["review"].clone()
        }

        fn pending(&mut self) -> Value {
            self.call(json!({"op":"pending"}), "pending_list")["reviews"].clone()
        }
    }

    fn check_bridge(runtime: &str) {
        let dir = tempfile::tempdir().unwrap();
        let mut host = Host::new();
        let old = host.existing();
        let mut spoofed = request("forged", "forged");
        spoofed["role"] = json!("editor");
        let first = request("guest", "first").to_string();
        let invalid = denied("invalid_frame");
        // Even a hostile guest must not poison the trusted host's Python/JS
        // decoder or disrupt pending reviews belonging to another invocation.
        let unportable = denied("invalid_arguments");
        let argument = |s: &str| {
            format!(
                r#"{{"request_id":"guest","tool":"draft","resource":"posts/first","args":{s}}}"#
            )
        };
        let deep = format!("{}0{}", "[".repeat(100), "]".repeat(100));
        let plan = json!({"frames":[
            ["not JSON", invalid],
            [spoofed.to_string(), invalid],
            [json!({"op":"approve","ticket":old["ticket"]}).to_string(),invalid],
            [argument(r#"{"x":1,"\u0078":2}"#), invalid],
            [argument(r#"{"x":[9007199254740992]}"#), unportable],
            [argument(r#"{"x":[-0.0]}"#), unportable],
            [argument(r#"{"x":[{"__proto__":"bad"}]}"#), unportable],
            [argument(&deep), unportable],
            [request("bad", "bad").to_string(), denied("invalid_arguments")],
            [first, {"status":"pending"}],
            [first, denied("duplicate_request")],
            [request("second", "second").to_string(), {"status":"pending"}]
        ]});
        host.send(program(dir.path(), runtime, "editor", plan));
        host.validate("bad", false);
        host.validate("first", true);
        host.validate("second", true);
        // "allow" still queues a review and never sends an execute callback.
        let report = host.result("isolated");
        assert_eq!(report["isolation"], "windows-lpac");
        assert_eq!(report["exit_code"], 23, "{report}");
        assert_eq!(report["requests"], 12);
        let reviews = report["reviews"].as_array().unwrap();
        assert_eq!(reviews.len(), 2);
        let all = host.pending();
        let all = all.as_array().unwrap();
        assert_eq!(all.len(), 3);
        assert!(all.contains(&old));
        for (id, text) in [("guest", "first"), ("second", "second")] {
            let review = reviews.iter().find(|r| r["request_id"] == id).unwrap();
            assert!(all.contains(review));
            let ticket = review["ticket"].as_str().unwrap();
            assert!(!ticket.is_empty());
            assert_eq!(
                *review,
                json!({"role":"editor","revision":1,"request_id":id,
                                       "action":action(text),"ticket":ticket})
            );
            if id == "guest" {
                let op = json!({"op":"approve","ticket":ticket});
                host.send(op.clone());
                host.validate("first", true);
                assert_eq!(host.read("execute")["action"], action("first"));
                host.reply(json!({"op":"completed","ok":true,"output":"saved"}));
                assert_eq!(host.result("executed")["output"], "saved");
                host.send(op);
                host.error("not_pending");
            } else {
                host.call(json!({"op":"reject","ticket":ticket}), "rejected");
            }
        }
        let viewer = json!({"frames":[[request("view","blocked").to_string(),denied("denied")]]});
        let denied = host.call(program(dir.path(), runtime, "viewer", viewer), "isolated");
        assert_eq!(denied["exit_code"], 23);
        assert_eq!(denied["requests"], 1);
        assert_eq!(denied["reviews"], json!([]));
        assert_eq!(host.pending(), json!([old]));
        host.call(json!({"op":"close"}), "closed");
    }

    #[test]
    #[ignore = "requires a real Windows CPython installation (JIG_TEST_PYTHON)"]
    fn python_is_always_reviewed_and_cannot_inject_host_commands() {
        check_bridge("python");
    }

    #[test]
    #[ignore = "requires a real Windows Node.js runtime (JIG_TEST_NODE)"]
    fn node_is_always_reviewed_and_cannot_inject_host_commands() {
        check_bridge("node");
    }

    #[test]
    #[ignore = "requires a real Windows Node.js runtime (JIG_TEST_NODE)"]
    fn canonicalized_interpreter_script_and_dependency_run_together() {
        use std::path::{Component, Prefix};
        let dir = tempfile::tempdir().unwrap();
        let mut host = Host::new();
        let plan = json!({"frames":[
            [request("canonical","from dependency").to_string(), {"status":"pending"}]
        ]});
        let mut launch = program(dir.path(), "node", "editor", plan);
        for field in ["/executable", "/script", "/files/0/source"] {
            let value = launch.pointer_mut(field).unwrap();
            let path = fs::canonicalize(value.as_str().unwrap()).unwrap();
            assert!(matches!(path.components().next(),
                Some(Component::Prefix(p)) if matches!(p.kind(), Prefix::VerbatimDisk(_))));
            *value = json!(path);
        }
        host.send(launch);
        host.validate("from dependency", true);
        let report = host.result("isolated");
        assert_eq!(report["isolation"], "windows-lpac");
        assert_eq!(report["exit_code"], 23);
        assert_eq!(report["requests"], 1);
        assert_eq!(report["reviews"][0]["request_id"], "canonical");
        let ticket = &report["reviews"][0]["ticket"];
        host.call(json!({"op":"reject","ticket":ticket}), "rejected");
        assert_eq!(host.pending(), json!([]));
        host.call(json!({"op":"close"}), "closed");
    }

    #[test]
    #[ignore = "requires a real Windows CPython installation (JIG_TEST_PYTHON)"]
    fn timeout_cancels_this_runs_reviews_without_touching_previous_tickets() {
        let dir = tempfile::tempdir().unwrap();
        let mut host = Host::new();
        let old = host.existing();
        let plan = json!({"wait":true,"frames":[
            [request("new","temporary").to_string(),{"status":"pending"}]
        ]});
        let mut op = program(dir.path(), "python", "editor", plan);
        op["timeout_secs"] = json!(2);
        host.send(op);
        host.validate("temporary", true);
        host.error("isolation_failed");
        assert_eq!(host.pending(), json!([old]));
        let state = host.call(
            json!({"op":"status","role":"editor","request_id":"new"}),
            "state",
        );
        assert_eq!(state["state"], "cancelled");
        host.call(json!({"op":"reject","ticket":old["ticket"]}), "rejected");
        assert_eq!(host.pending(), json!([]));
        host.call(json!({"op":"close"}), "closed");
    }

    #[test]
    #[ignore = "requires a real Windows Node.js runtime (JIG_TEST_NODE)"]
    fn guest_eof_rolls_back_new_reviews_but_not_their_durable_claims() {
        let dir = tempfile::tempdir().unwrap();
        let receipts = tempfile::tempdir().unwrap();
        let mut host = Host::open(Some(receipts.path()));
        let old = host.existing();
        let plan = json!({"truncated":true,"frames":[
            [request("reserved","temporary").to_string(), {"status":"pending"}]
        ]});
        host.send(program(dir.path(), "node", "editor", plan));
        host.validate("temporary", true);
        host.error("isolation_failed");
        assert_eq!(host.pending(), json!([old]));
        let state = host.call(
            json!({"op":"status","role":"editor","request_id":"reserved"}),
            "state",
        );
        assert_eq!(state["state"], "cancelled");
        host.call(json!({"op":"close"}), "closed");
        drop(host);
        let mut restarted = Host::open(Some(receipts.path()));
        restarted.send(
            json!({"op":"submit","role":"editor","request_id":"reserved",
                              "action":action("retry")}),
        );
        restarted.error("duplicate_request");
        assert_eq!(restarted.pending(), json!([]));
        restarted.call(json!({"op":"close"}), "closed");
    }

    #[test]
    #[ignore = "requires a real Windows Node.js runtime (JIG_TEST_NODE)"]
    fn operator_disconnect_during_validation_never_grants_or_releases_the_id() {
        let dir = tempfile::tempdir().unwrap();
        let receipts = tempfile::tempdir().unwrap();
        let mut host = Host::open(Some(receipts.path()));
        let plan = json!({"frames":[
            [request("reserved","temporary").to_string(), denied("invalid_arguments")]
        ]});
        host.send(program(dir.path(), "node", "editor", plan));
        assert_eq!(host.read("validate")["action"], action("temporary"));
        drop(host.child.stdin.take());
        assert!(matches!(
            host.output.recv_timeout(Duration::from_secs(20)),
            Err(mpsc::RecvTimeoutError::Disconnected)
        ));
        assert_eq!(host.child.wait().unwrap().code(), Some(1));
        let mut restarted = Host::open(Some(receipts.path()));
        restarted.send(
            json!({"op":"submit","role":"editor","request_id":"reserved",
                              "action":action("retry")}),
        );
        restarted.error("duplicate_request");
        assert_eq!(restarted.pending(), json!([]));
        restarted.call(json!({"op":"close"}), "closed");
    }

    #[test]
    #[ignore = "requires a real Windows Node.js runtime (JIG_TEST_NODE)"]
    fn invalid_manifest_never_falls_back_to_running_the_original_script() {
        let dir = tempfile::tempdir().unwrap();
        let mut host = Host::new();
        let mut base = program(dir.path(), "node", "editor", json!({"frames":[]}));
        let script = base["script"].as_str().unwrap();
        let marker = dir.path().join("launched");
        fs::write(
            script,
            "require('node:fs').appendFileSync(process.argv[2], 'run');",
        )
        .unwrap();
        let control = Command::new(base["executable"].as_str().unwrap())
            .creation_flags(0x0800_0000)
            .arg(script)
            .arg(&marker)
            .status()
            .unwrap();
        assert!(control.success());
        assert_eq!(fs::read_to_string(&marker).unwrap(), "run");
        base["args"] = json!([marker]);
        let source = &base["files"][0]["source"];
        let mut lists = vec![
            json!([{"source":dir.path().join("missing"),"target":"data.txt"}]),
            json!([{"source":dir.path(),"target":"directory"}]),
            json!([{"source":source,"target":"A.txt"},{"source":source,"target":"a.TXT"}]),
        ];
        for target in [
            "agent.cjs",
            "scripts/../x",
            "data/./x",
            "aux.txt",
            "name:stream",
            "file.",
            "data\\x",
            ".hidden",
        ] {
            lists.push(json!([{"source":source,"target":target}]));
        }
        for files in lists {
            let mut bad = base.clone();
            bad["files"] = files;
            host.send(bad);
            host.error("isolation_failed");
            assert_eq!(fs::read_to_string(&marker).unwrap(), "run");
        }
        assert_eq!(host.pending(), json!([]));
        host.call(json!({"op":"close"}), "closed");
    }
}
