use jig::engine::{Engine, RunOptions};
use jig::firewall::Guard;
use jig::graph::Graph;
use serde_json::{Value, json};
use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use tempfile::TempDir;

const PM: &str = "Luyi14-pm-mentor";
const DEV: &str = "Luyi14-coding-ethics";
const SPEC: &str = "Luyi14-spec-pipeline";
const QA: &str = "Luyi14-acceptance-testing";
const REVIEW: &str = "Luyi14-code-review";

struct Backend {
    base: String,
    calls: Arc<Mutex<Vec<(String, String)>>>,
    stop: Arc<AtomicBool>,
    task: Option<thread::JoinHandle<()>>,
}

fn read(socket: &TcpStream) -> (String, String) {
    socket.set_nonblocking(false).unwrap();
    socket
        .set_read_timeout(Some(Duration::from_secs(5)))
        .unwrap();
    let mut reader = BufReader::new(socket);
    let mut size = 0;
    let mut request = String::new();
    reader.read_line(&mut request).unwrap();
    assert!(request.starts_with("POST /v1/chat/completions "));
    loop {
        let mut line = String::new();
        assert!(reader.read_line(&mut line).unwrap() > 0);
        if line == "\r\n" {
            break;
        }
        if let Some(n) = line.to_ascii_lowercase().strip_prefix("content-length:") {
            size = n.trim().parse().unwrap();
        }
    }
    let mut bytes = vec![0; size];
    reader.read_exact(&mut bytes).unwrap();
    let data: Value = serde_json::from_slice(&bytes).unwrap();
    let system = data["messages"][0]["content"].as_str().unwrap();
    let role = system
        .strip_prefix("You are ")
        .unwrap()
        .split_once(". ")
        .unwrap()
        .0;
    let prompt: Value =
        serde_json::from_str(data["messages"][1]["content"].as_str().unwrap()).unwrap();
    (role.into(), prompt["request"].as_str().unwrap().into())
}

impl Backend {
    fn new(reply: impl Fn(&str) -> Result<&'static str, u16> + Sync + Send + 'static) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let base = format!("http://{}/v1", listener.local_addr().unwrap());
        let calls = Arc::new(Mutex::new(Vec::new()));
        let seen = calls.clone();
        let stop = Arc::new(AtomicBool::new(false));
        let quit = stop.clone();
        let reply = Arc::new(reply);
        let task = thread::spawn(move || {
            let mut children = vec![];
            while !quit.load(Ordering::Acquire) {
                let mut socket = match listener.accept() {
                    Ok((s, _)) => s,
                    Err(e) if e.kind() == ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(2));
                        continue;
                    }
                    Err(e) => panic!("{e}"),
                };
                let seen = seen.clone();
                let reply = reply.clone();
                children.push(thread::spawn(move || {
                    let (role,prompt)=read(&socket);
                    seen.lock().unwrap().push((role.clone(),prompt));
                    let (status,body)=match reply(&role) {
                        Ok(text)=>(200,json!({"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":text}}]})),
                        Err(status)=>(status,json!({"error":"fixture failure"})),
                    };
                    let body=body.to_string();
                    write!(socket,"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len()).unwrap();
                }));
            }
            for child in children {
                child.join().unwrap();
            }
        });
        Self {
            base,
            calls,
            stop,
            task: Some(task),
        }
    }

    fn options(&self) -> RunOptions {
        RunOptions {
            live: true,
            base_url: self.base.clone(),
            model: "fixture".into(),
            timeout_secs: 5,
            max_retries: 0,
            ..Default::default()
        }
    }

    fn roles(&self) -> Vec<String> {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .map(|(s, _)| s.clone())
            .collect()
    }
}

impl Drop for Backend {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        let outcome = self.task.take().unwrap().join();
        if !thread::panicking() {
            outcome.unwrap()
        }
    }
}

fn engine(root: &TempDir, options: RunOptions) -> Engine {
    Engine::new(Guard::open(root.path()).unwrap(), options).unwrap()
}

fn plan(engine: Engine, width: usize, defs: &[(&str, &str)]) -> Graph {
    let mut graph = Graph::new(engine, width).unwrap();
    for &(name, skill) in defs {
        graph.add_node(name, skill).unwrap();
    }
    graph
}

fn wait_until(flag: &AtomicBool) {
    let end = Instant::now() + Duration::from_secs(3);
    while !flag.load(Ordering::Acquire) {
        assert!(Instant::now() < end, "No overlapping request arrived");
        thread::sleep(Duration::from_millis(2));
    }
}

#[test]
fn fanout_is_bounded_and_join_uses_declaration_order() {
    let root = TempDir::new().unwrap();
    let dev = AtomicBool::new(false);
    let spec = AtomicBool::new(false);
    let dev_done = AtomicBool::new(false);
    let backend = Backend::new(move |role| match role {
        PM => Ok("fork"),
        DEV => {
            dev.store(true, Ordering::Release);
            wait_until(&spec);
            thread::sleep(Duration::from_millis(60));
            dev_done.store(true, Ordering::Release);
            Ok("slow")
        }
        SPEC => {
            wait_until(&dev);
            spec.store(true, Ordering::Release);
            Ok("fast")
        }
        QA => {
            assert!(
                dev_done.load(Ordering::Acquire),
                "Third sibling exceeded the two-worker bound"
            );
            Ok("third")
        }
        REVIEW => Ok("joined"),
        _ => unreachable!(),
    });
    let mut graph = plan(
        engine(&root, backend.options()),
        2,
        &[
            ("start", PM),
            ("design", DEV),
            ("spec", SPEC),
            ("qa", QA),
            ("join", REVIEW),
        ],
    );
    for name in ["qa", "spec", "design"] {
        graph.add_edge("start", name).unwrap();
        graph.add_edge(name, "join").unwrap();
    }
    let result = graph.run("start", "task").unwrap();
    assert_eq!(result.status, "completed");
    assert_eq!(result.outputs["join"], "joined");
    assert_eq!(
        result
            .steps
            .iter()
            .map(|s| s.name.as_str())
            .collect::<Vec<_>>(),
        ["start", "design", "spec", "qa", "join"]
    );
    let requests = backend.calls.lock().unwrap();
    assert_eq!(requests.len(), 5);
    let last: Value = serde_json::from_str(&requests[4].1).unwrap();
    assert_eq!(
        last,
        json!({"request":"task","handover":[{"node":"design","output":"slow"},{"node":"spec","output":"fast"},{"node":"qa","output":"third"}]})
    );
}

#[test]
fn first_true_condition_suppresses_defaults_and_dormant_paths() {
    let root = TempDir::new().unwrap();
    let backend = Backend::new(|role| Ok(if role == PM { "chosen" } else { "ok" }));
    let mut graph = plan(
        engine(&root, backend.options()),
        3,
        &[
            ("start", PM),
            ("selected", SPEC),
            ("other", DEV),
            ("default", QA),
            ("join", REVIEW),
        ],
    );
    graph.add_edge("start", "default").unwrap();
    graph
        .add_condition("start", "selected", |run| run.output == "chosen")
        .unwrap();
    graph.add_condition("start", "other", |_| true).unwrap();
    for source in ["selected", "other", "default"] {
        graph.add_edge(source, "join").unwrap();
    }
    assert_eq!(graph.run("start", "select").unwrap().status, "completed");
    assert_eq!(backend.roles(), [PM, SPEC, REVIEW]);
    let mut offline = plan(
        engine(&root, RunOptions::default()),
        1,
        &[("a", PM), ("b", QA)],
    );
    offline.add_edge("a", "b").unwrap();
    assert_eq!(offline.run("a", "dry").unwrap().status, "mock");
}

#[test]
fn pending_sessions_stop_before_downstream_dispatch() {
    let root = TempDir::new().unwrap();
    let backend = Backend::new(|_| Ok("before gate"));
    let app = engine(
        &root,
        RunOptions {
            approval_steps: vec![SPEC.into()],
            ..backend.options()
        },
    );
    let mut graph = plan(app.clone(), 1, &[("a", PM), ("gate", SPEC), ("later", DEV)]);
    graph.add_edge("a", "gate").unwrap();
    graph.add_edge("gate", "later").unwrap();
    let result = graph.run("a", "review").unwrap();
    assert_eq!(result.status, "pending");
    assert_eq!(result.stopped_at.as_deref(), Some("gate"));
    let session = result.session_id.unwrap();
    let pending = app.pending().unwrap();
    assert_eq!(pending[0].session_id, session);
    let review_id = pending[0].review_id.as_deref().unwrap();
    assert!(app.resume_reviewed(&session, "stale", true, None).is_err());
    assert_eq!(
        app.resume_reviewed(&session, review_id, false, None)
            .unwrap()
            .status,
        "rejected"
    );
    assert_eq!(backend.roles(), [PM]);
}

#[test]
fn failure_stops_new_batches_and_does_not_take_a_timeout() {
    let root = TempDir::new().unwrap();
    let backend = Backend::new(|role| if role == DEV { Err(400) } else { Ok("done") });
    let mut graph = plan(
        engine(&root, backend.options()),
        2,
        &[
            ("a", PM),
            ("bad", DEV),
            ("started", SPEC),
            ("later", QA),
            ("fallback", REVIEW),
        ],
    );
    for next in ["bad", "started", "later"] {
        graph.add_edge("a", next).unwrap();
    }
    graph
        .add_timeout("bad", "fallback", Duration::from_secs(2))
        .unwrap();
    let result = graph.run("a", "work").unwrap();
    assert_eq!(result.status, "failed");
    assert_eq!(result.stopped_at.as_deref(), Some("bad"));
    assert!(result.session_id.is_some());
    assert!(result.timed_out.is_empty());
    assert_eq!(result.outputs["started"], "done");
    assert_eq!(backend.roles().len(), 3);
    assert!(!backend.roles().contains(&QA.to_owned()));
}

#[test]
fn timeout_forwards_only_previous_inputs_and_never_replays_a_late_call() {
    let root = TempDir::new().unwrap();
    let release = Arc::new(AtomicBool::new(false));
    let late = release.clone();
    let backend = Backend::new(move |role| match role {
        PM => Ok("first"),
        DEV => {
            wait_until(&late);
            Ok("ignored late text")
        }
        QA => Ok("fallback"),
        _ => unreachable!(),
    });
    let mut graph = plan(
        engine(&root, backend.options()),
        1,
        &[("a", PM), ("slow", DEV), ("normal", SPEC), ("fallback", QA)],
    );
    graph.add_edge("a", "slow").unwrap();
    graph.add_edge("slow", "normal").unwrap();
    graph
        .add_timeout("slow", "fallback", Duration::from_millis(400))
        .unwrap();
    let result = graph.run("a", "task").unwrap();
    assert_eq!(result.status, "completed");
    assert_eq!(result.timed_out, ["slow"]);
    assert_eq!(result.outputs["fallback"], "fallback");
    assert!(!result.outputs.contains_key("slow"));
    assert!(graph.run("slow", "no second ticket").is_err());
    assert_eq!(backend.roles(), [PM, DEV, QA]);
    let fallback: Value = serde_json::from_str(&backend.calls.lock().unwrap()[2].1).unwrap();
    assert_eq!(fallback["handover"], json!([{"node":"a","output":"first"}]));
    release.store(true, Ordering::Release);
    let guard = Guard::open(root.path()).unwrap();
    let end = Instant::now() + Duration::from_secs(3);
    loop {
        let calls = guard.audit(30).unwrap();
        if calls
            .iter()
            .filter(|entry| entry["status"] == "executed")
            .count()
            == 3
        {
            break;
        }
        assert!(Instant::now() < end, "late call did not finish");
        thread::sleep(Duration::from_millis(5));
    }
    assert_eq!(backend.roles(), [PM, DEV, QA]);
    assert!(
        !serde_json::to_string(&result)
            .unwrap()
            .contains("ignored late text")
    );
}

#[test]
fn invalid_and_unsafe_plans_are_rejected_before_model_requests() {
    let root = TempDir::new().unwrap();
    let backend = Backend::new(|_| Ok("unexpected"));
    let app = engine(&root, backend.options());
    assert!(Graph::new(app.clone(), 0).is_err());
    assert!(Graph::new(app.clone(), 33).is_err());
    let mut graph = plan(app, 1, &[("start", PM), ("b", SPEC), ("c", DEV)]);
    assert!(graph.add_node("b", PM).is_err());
    assert!(graph.add_node("missing", "absent").is_err());
    assert!(graph.add_edge("start", "absent").is_err());
    graph.add_condition("start", "b", |_| false).unwrap();
    graph.add_edge("b", "c").unwrap();
    assert!(graph.add_edge("b", "c").is_err());
    graph.add_edge("c", "b").unwrap();
    assert!(graph.run("start", "test").is_err());
    for options in [
        RunOptions {
            tools: true,
            ..backend.options()
        },
        RunOptions {
            max_retries: 1,
            ..backend.options()
        },
        RunOptions {
            recovery: true,
            ..backend.options()
        },
        RunOptions {
            approval_steps: vec![PM.into()],
            ..backend.options()
        },
        RunOptions {
            auto_summary: true,
            scope: "test".into(),
            ..backend.options()
        },
        RunOptions {
            semantic_threshold: Some(0.6),
            ..backend.options()
        },
    ] {
        let mut g = plan(
            engine(&root, options),
            1,
            &[("start", PM), ("fallback", QA)],
        );
        assert!(
            g.add_timeout("start", "fallback", Duration::from_secs(1))
                .is_err()
        );
    }
    assert!(backend.roles().is_empty());
}
