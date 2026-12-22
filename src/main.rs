//! Local operator interface. Neither a model nor an HTTP caller receives CLI authority.
#![forbid(unsafe_code)]
use jig::engine::{Engine, RunOptions, RunResult};
use jig::firewall::{Action, Guard, Outcome, Policy};
use serde_json::{Value, json};
use std::{
    env,
    io::{self, BufRead, Read, Write},
    net::TcpListener,
    path::PathBuf,
    process::ExitCode,
};

const HELP: &str = r#"Jig · Pre-execution Agent Firewall
Intercept before they act.

jig [--root DIR] [--policy FILE] [--peer NAME=URL] COMMAND

  intercept ROLE             Guard a stream of {tool,args} JSON lines as one fixed role
  check ROLE TOOL JSON       Inspect a request without performing it
  act ROLE TOOL JSON         Execute only when policy permits it
  check - | act -            Read a single {role,tool,args} object from stdin
  pending                    List requests and workflows awaiting an operator
  approve ID | reject ID     Decide one independent action
  audit [LIMIT]              Inspect recent decisions, newest first
  list                       Show bundled roles
  run PROMPT                 Run the four-stage workflow, offline by default
  skill ROLE PROMPT          Run one role
  resume SESSION REVIEW_ID approve|reject|answer   Answer reads from stdin
  serve [HOST:PORT]          Start the HTTP, MCP and A2A service

Workflow flags before COMMAND
  --live  --tools  --five-stage  --recovery  --pause STEP  --stream
  --scope NAME  --recall  --summarize  --threshold SCORE

Use - for a prompt or JSON value on stdin. No shell commands are supported.
Set JIG_MODEL_URL, JIG_MODEL, JIG_MODEL_KEY and JIG_TIMEOUT for live inference.
Set JIG_SERVICE_TOKEN before serving requests. Operator approvals are local only."#;

fn stdin_text() -> Result<String, String> {
    let mut input = String::new();
    io::stdin()
        .take(524289)
        .read_to_string(&mut input)
        .map_err(|_| "Expected UTF-8 on stdin")?;
    if input.len() > 524288 {
        return Err("Input exceeds 512 KiB".into());
    }
    Ok(input)
}
fn text(input: &str) -> Result<String, String> {
    if input == "-" {
        stdin_text()
    } else {
        Ok(input.to_owned())
    }
}
fn parse_json<T: serde::de::DeserializeOwned>(input: &str) -> Result<T, String> {
    serde_json::from_str(input).map_err(|_| "Invalid request JSON".into())
}
fn output(data: impl serde::Serialize) -> Result<(), String> {
    println!(
        "{}",
        serde_json::to_string(&data).map_err(|_| "Cannot encode output")?
    );
    Ok(())
}
fn code(status: &str) -> u8 {
    match status {
        "completed" | "mock" | "allowed" | "executed" => 0,
        "pending" => 2,
        "denied" | "rejected" => 3,
        _ => 1,
    }
}
fn action_output(outcome: Outcome) -> Result<u8, String> {
    let status = code(&outcome.status);
    output(outcome)?;
    Ok(status)
}
fn run_output(run: RunResult) -> Result<u8, String> {
    let status = code(&run.status);
    output(run)?;
    Ok(status)
}

/// Assign roles outside the untrusted stream. Do not accept operator commands,
/// callback addresses, or an "approved" flag as substitutes for a decision.
fn intercept(guard: &Guard, role: &str) -> Result<u8, String> {
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Request {
        tool: String,
        args: Value,
    }
    jig::skills::find(role).ok_or("Unknown agent role")?;
    let mut input = io::stdin().lock();
    let mut out = io::stdout().lock();
    let mut line = Vec::new();
    loop {
        line.clear();
        let read = input
            .by_ref()
            .take(524289)
            .read_until(b'\n', &mut line)
            .map_err(|_| "Cannot read request")?;
        if read == 0 {
            break;
        }
        let request = serde_json::from_slice::<Request>(&line);
        let response = match request {
            Ok(request) if read <= 524288 => guard.execute(
                &Action {
                    role: role.into(),
                    tool: request.tool,
                    args: request.args,
                },
                None,
            )?,
            _ => guard.reject_input(role)?,
        };
        serde_json::to_writer(&mut out, &response).map_err(|_| "Cannot deliver outcome")?;
        out.write_all(b"\n")
            .and_then(|_| out.flush())
            .map_err(|_| "Cannot deliver outcome")?;
        if read > 524288 {
            return Err("Oversized frame, stream closed".into());
        }
    }
    Ok(0)
}

fn start() -> Result<u8, String> {
    let mut args = env::args().skip(1).peekable();
    let mut root = PathBuf::from(".");
    let mut policy = Policy::default();
    let mut peers = vec![];
    let mut options = RunOptions::default();
    let mut stream = false;
    let mut read_option = |arg: &str, value: String| -> Result<(), String> {
        match arg {
            "--root" => root = PathBuf::from(value),
            "--policy" => policy = Policy::from_file(value)?,
            "--peer" => peers.push(value),
            "--scope" => options.scope = value,
            "--pause" => options.approval_steps.push(value),
            "--threshold" => {
                options.semantic_threshold = Some(value.parse().map_err(|_| "Expected a number")?)
            }
            _ => return Err("Unknown option".into()),
        }
        Ok(())
    };
    let command = loop {
        let Some(arg) = args.next() else {
            println!("{HELP}");
            return Ok(0);
        };
        match arg.as_str() {
            "--help" | "-h" | "help" => {
                println!("{HELP}");
                return Ok(0);
            }
            "--version" | "-V" => {
                println!("jig {}", env!("CARGO_PKG_VERSION"));
                return Ok(0);
            }
            "--root" | "--policy" | "--peer" | "--pause" | "--scope" | "--threshold" => {
                read_option(&arg, args.next().ok_or("Option requires a value")?)?;
            }
            "--live" => options.live = true,
            "--tools" => options.tools = true,
            "--recovery" => options.recovery = true,
            "--five-stage" => options.five_stage = true,
            "--recall" => options.recall = true,
            "--summarize" => options.auto_summary = true,
            "--stream" => stream = true,
            "--run" => break "run".to_owned(),
            "--list" => break "list".to_owned(),
            "--server" => break "serve".to_owned(),
            _ => break arg,
        }
    };
    let mut tail: Vec<String> = args.collect();
    tail.insert(0, command);
    let argv: Vec<&str> = tail.iter().map(String::as_str).collect();
    if argv == ["list"] {
        output(jig::skills::all())?;
        return Ok(0);
    }
    let guard = Guard::with_policy(root, policy)?;
    for peer in peers {
        let (name, endpoint) = peer.split_once('=').ok_or("Expected --peer NAME=URL")?;
        let token = env::var(format!("JIG_PEER_TOKEN_{name}")).ok();
        guard.bind_peer(name, endpoint, token)?;
    }
    let engine = || -> Result<Engine, String> {
        if options.live {
            if let Ok(endpoint) = env::var("JIG_MODEL_URL") {
                options.base_url = endpoint;
                options.api_key = env::var("JIG_MODEL_KEY").unwrap_or_default();
            } else {
                options.api_key = env::var("JIG_MODEL_KEY")
                    .or_else(|_| env::var("DEEPSEEK_API_KEY"))
                    .unwrap_or_default();
            }
            if let Ok(model) = env::var("JIG_MODEL") {
                options.model = model;
            }
            if let Ok(timeout) = env::var("JIG_TIMEOUT") {
                options.timeout_secs = timeout.parse().map_err(|_| "Invalid JIG_TIMEOUT")?;
            }
            options.summary_model = env::var("JIG_SUMMARY_MODEL").unwrap_or_default();
            options.embedding_model = env::var("JIG_EMBEDDING_MODEL").unwrap_or_default();
        }
        Engine::new(guard.clone(), options)
    };
    match argv.as_slice() {
        ["intercept", role] => intercept(&guard, role),
        [cmd @ ("act" | "check"), ..] => {
            let request = match &argv[1..] {
                ["-"] => parse_json::<Action>(&stdin_text()?)?,
                [role, tool, arguments] => Action {
                    role: role.to_string(),
                    tool: tool.to_string(),
                    args: parse_json::<Value>(&text(arguments)?)?,
                },
                _ => return Err("Expected ROLE TOOL JSON or -".into()),
            };
            action_output(if *cmd == "check" {
                guard.preview(&request)
            } else {
                guard.execute(&request, None)?
            })
        }
        [cmd @ ("approve" | "reject"), id] => action_output(guard.resolve(id, *cmd == "approve")?),
        ["audit"] | ["audit", _] => {
            let count = argv
                .get(1)
                .map(|v| v.parse::<usize>())
                .transpose()
                .map_err(|_| "Invalid audit limit")?
                .unwrap_or(50);
            output(guard.audit(count)?)?;
            Ok(0)
        }
        ["pending"] => {
            let workflows = engine()?.pending()?;
            let actions: Vec<_> = guard
                .pending()?
                .into_iter()
                .filter(|a| {
                    a["session_id"] == ""
                        || workflows.iter().any(|run| {
                            a["session_id"] == run.session_id
                                && run.pending_id.as_deref() == a["id"].as_str()
                        })
                })
                .collect();
            // Review context is only for the local operator. Never put it on HTTP responses.
            let reviews: Vec<_> = workflows
                .iter()
                .map(|run| {
                    let mut value = json!(run);
                    value["review_prompt"] = json!(run.review_prompt);
                    value["review_role"] = json!(run.review_role);
                    value
                })
                .collect();
            output(json!({"actions":actions,"workflows":reviews}))?;
            Ok(0)
        }
        ["run", prompt] => {
            let request = text(prompt)?;
            let result = engine()?.run_with_progress(&request, |step| {
                if stream {
                    println!("{}", json!({"event":"node_done","step":step}));
                }
            })?;
            run_output(result)
        }
        ["skill", role, prompt] => run_output(engine()?.run_skill(role, &text(prompt)?)?),
        [
            "resume",
            id,
            review_id,
            choice @ ("approve" | "reject" | "answer"),
        ] => {
            let answer = if *choice == "answer" {
                Some(stdin_text()?)
            } else {
                None
            };
            run_output(engine()?.resume_reviewed(
                id,
                review_id,
                *choice != "reject",
                answer.as_deref(),
            )?)
        }
        ["serve"] | ["serve", _] => {
            let address = argv.get(1).copied().unwrap_or("127.0.0.1:8787");
            let listener = TcpListener::bind(address).map_err(|_| "Cannot bind server address")?;
            let instance = engine()?;
            eprintln!(
                "Jig listening on {}",
                listener.local_addr().map_err(|_| "Invalid address")?
            );
            jig::server::serve(
                listener,
                guard,
                instance,
                env::var("JIG_SERVICE_TOKEN").ok(),
            )?;
            Ok(0)
        }
        _ => Err("Unknown command or unexpected arguments. Run jig --help.".into()),
    }
}

fn main() -> ExitCode {
    match start() {
        Ok(status) => ExitCode::from(status),
        Err(message) => {
            eprintln!("{}", json!({"status":"error","reason":message}));
            ExitCode::FAILURE
        }
    }
}
