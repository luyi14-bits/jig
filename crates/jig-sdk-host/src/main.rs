//! The trusted application owns both ends of this protocol. Never expose it as an agent API.
#![forbid(unsafe_code)]
mod wire;

use jig_sdk::sandbox::{self, Runtime};
use jig_sdk::{Access, Action, Error, Firewall, Outcome, Policy, Review, Value};
use serde::Deserialize;
use serde_json::json;
use std::{path::PathBuf, process::ExitCode};
use wire::{Channel, Wire, action_json, callback};

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Level {
    Allow,
    Review,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grant {
    role: String,
    tool: String,
    resource: String,
    access: Level,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Input {
    tool: String,
    resource: String,
    args: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Dependency {
    source: PathBuf,
    target: String,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Init {
        roles: Vec<String>,
        tools: Vec<String>,
        grants: Vec<Grant>,
        receipt_dir: Option<PathBuf>,
        capacity: Option<usize>,
    },
    Submit {
        role: String,
        request_id: String,
        action: Input,
        #[serde(default)]
        force_review: bool,
    },
    Cancel {
        role: String,
        request_id: String,
    },
    Approve {
        ticket: String,
    },
    Reject {
        ticket: String,
    },
    Review {
        ticket: String,
    },
    Pending {},
    Capabilities {},
    Isolate {
        role: String,
        runtime: String,
        executable: PathBuf,
        script: PathBuf,
        args: Vec<String>,
        files: Vec<Dependency>,
        timeout_secs: u64,
    },
    ReplacePolicy {
        grants: Vec<Grant>,
    },
    Status {
        role: String,
        request_id: String,
    },
    Close {},
}

fn parse(frame: Value) -> Result<Request, ()> {
    // Serde also accepts positional arrays for structs. Only named fields are on the wire.
    if !frame["op"].is_string()
        || frame.get("capacity").is_some_and(Value::is_null)
        || frame.get("receipt_dir").is_some_and(Value::is_null)
        || frame
            .get("files")
            .and_then(Value::as_array)
            .is_some_and(|files| files.iter().any(|file| !file.is_object()))
        || frame.get("action").is_some_and(|v| !v.is_object())
        || frame
            .get("grants")
            .and_then(Value::as_array)
            .is_some_and(|a| a.iter().any(|v| !v.is_object() || !v["access"].is_string()))
    {
        return Err(());
    }
    serde_json::from_value(frame).map_err(|_| ())
}

fn policy(grants: Vec<Grant>) -> Result<Policy, Error> {
    let mut p = Policy::new();
    for g in grants {
        let access = match g.access {
            Level::Allow => Access::Allow,
            Level::Review => Access::Review,
        };
        p.grant(&g.role, &g.tool, &g.resource, access)?;
    }
    Ok(p)
}

fn init(
    channel: &Channel,
    roles: Vec<String>,
    tools: Vec<String>,
    grants: Vec<Grant>,
    receipts: Option<PathBuf>,
    capacity: Option<usize>,
) -> Result<Firewall, Error> {
    let mut builder = Firewall::builder();
    for role in roles {
        builder.register_role(&role)?;
    }
    for name in tools {
        let validate = channel.clone();
        let execute = channel.clone();
        builder.register_tool(
            &name,
            move |a| callback(&validate, "validate", a).map(|_| ()),
            move |a| callback(&execute, "execute", a),
        )?;
    }
    if let Some(path) = receipts {
        if !path.is_absolute() {
            return Err(Error::StorageUnavailable);
        }
        builder.receipt_dir(path)?;
    }
    if let Some(limit) = capacity {
        builder.capacity(limit)?;
    }
    builder.build(policy(grants)?)
}

fn outcome(result: Outcome) -> Value {
    match result {
        Outcome::Executed(output) => json!({"status":"executed","output":output}),
        Outcome::Pending(ticket) => json!({"status":"pending","ticket":ticket}),
        Outcome::Cancelled => json!({"status":"cancelled"}),
        Outcome::Rejected => json!({"status":"rejected"}),
    }
}

fn review(r: Review) -> Value {
    json!({"role":r.role,"request_id":r.request_id,"ticket":r.ticket,
        "revision":r.revision,"action":action_json(&r.action)})
}

fn dispatch(host: &Firewall, request: Request) -> Result<Value, Error> {
    Ok(match request {
        Request::Submit {
            role,
            request_id,
            action,
            force_review,
        } => {
            let agent = host.bind(&role)?;
            let a = Action::new(&action.tool, &action.resource, action.args);
            outcome(if force_review {
                agent.request_review(&request_id, a)?
            } else {
                agent.submit(&request_id, a)?
            })
        }
        Request::Approve { ticket } => outcome(host.approve(&ticket)?),
        Request::Reject { ticket } => outcome(host.reject(&ticket)?),
        Request::Cancel { role, request_id } => outcome(host.bind(&role)?.cancel(&request_id)?),
        Request::Review { ticket } => {
            json!({"status":"review","review":review(host.review(&ticket)?)})
        }
        Request::Pending {} => {
            json!({"status":"pending_list","reviews":host.pending()?.into_iter().map(review).collect::<Vec<_>>()})
        }
        Request::Status { role, request_id } => {
            json!({"status":"state","state":host.status(&role,&request_id)?.code()})
        }
        Request::ReplacePolicy { grants } => {
            host.replace_policy(policy(grants)?)?;
            json!({"status":"updated"})
        }
        Request::Capabilities {} => match sandbox::backend() {
            Some(name) => {
                json!({"status":"capabilities","backend":name,"runtimes":["python","node"]})
            }
            None => json!({"status":"capabilities","backend":"unsupported","runtimes":[]}),
        },
        Request::Isolate {
            role,
            runtime,
            executable,
            script,
            args,
            files,
            timeout_secs,
        } => {
            let agent = host.bind(&role)?;
            let runtime = match runtime.as_str() {
                "python" => Runtime::Python,
                "node" => Runtime::Node,
                _ => return Err(Error::IsolationFailed),
            };
            let args: Vec<_> = args.iter().map(String::as_str).collect();
            let files: Vec<_> = files.into_iter().map(|f| (f.source, f.target)).collect();
            let report = sandbox::run_script(
                &agent,
                runtime,
                &executable,
                &script,
                &args,
                &files,
                timeout_secs,
            )?;
            json!({"status":"isolated","isolation":report.process.isolation,"exit_code":report.process.exit_code,
                "requests":report.process.requests,"reviews":report.reviews.into_iter().map(review).collect::<Vec<_>>()})
        }
        Request::Close {} => json!({"status":"closed"}),
        Request::Init { .. } => return Err(Error::Unavailable),
    })
}

fn run() -> Result<(), ()> {
    let channel = Wire::open();
    let mut host = None;
    loop {
        // Do not hold the wire lock during dispatch. The SDK runs its callbacks synchronously.
        let frame = channel.lock().map_err(|_| ())?.next()?;
        let Some(frame) = frame else {
            return Ok(());
        };
        let request = parse(frame)?;
        let closing = matches!(request, Request::Close {});
        let result = match (&host, request) {
            (
                None,
                Request::Init {
                    roles,
                    tools,
                    grants,
                    receipt_dir,
                    capacity,
                },
            ) => init(&channel, roles, tools, grants, receipt_dir, capacity).map(|h| {
                host = Some(h);
                json!({"status":"ready","version":env!("CARGO_PKG_VERSION")})
            }),
            (None, _) | (Some(_), Request::Init { .. }) => return Err(()),
            (Some(h), op) => dispatch(h, op),
        };
        let response = match result {
            Ok(mut v) => {
                v["event"] = "result".into();
                v
            }
            Err(e) => json!({"event":"error","code":e.code()}),
        };
        channel.lock().map_err(|_| ())?.emit(response)?;
        if closing || host.is_none() {
            return Ok(());
        }
    }
}

fn main() -> ExitCode {
    let mut args = std::env::args_os().skip(1);
    if let Some(arg) = args.next() {
        if arg == "--version" && args.next().is_none() {
            println!("jig-sdk-host {}", env!("CARGO_PKG_VERSION"));
            return ExitCode::SUCCESS;
        }
        return ExitCode::FAILURE;
    }
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(()) => ExitCode::FAILURE,
    }
}
