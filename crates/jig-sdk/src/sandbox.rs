//! Host-controlled, review-only bridge for standalone Windows agents.
//!
//! The child sends one JSON object per line on stdout and reads one answer
//! from stdin. Each request has exactly four fields:
//! `{"request_id":"job-1","tool":"draft","resource":"posts/one","args":"text"}`.
//! The host supplies the identity. Even a tool with an immediate grant queues
//! for review. The guest receives no approval ticket and cannot dispatch a tool.

use crate::{Agent, Error, Review};
use std::path::{Path, PathBuf};

#[path = "sandbox_json.rs"]
mod sandbox_json;
/// Strict JSON parser shared by both ends of the process bridge.
#[doc(hidden)]
pub use sandbox_json::decode as decode_frame;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Runtime {
    Python,
    Node,
}

/// Installed runtime files and OS launch permissions are checked on each launch.
pub const fn backend() -> Option<&'static str> {
    if cfg!(windows) {
        Some("windows-lpac")
    } else {
        None
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ScriptReport {
    pub process: Report,
    /// Only reviews from this run. Never send these tickets back to the guest.
    pub reviews: Vec<Review>,
}

/// Stage a trusted interpreter and individually selected files into a fresh LPAC.
/// On a launch, protocol or timeout failure, cancel this run's unconsumed reviews.
/// A nonzero exit code remains visible to the operator. No tool is auto-approved.
/// Keep the operator side private and wait for this call before reviewing tickets.
#[cfg(windows)]
pub fn run_script(
    agent: &Agent,
    runtime: Runtime,
    executable: &Path,
    script: &Path,
    args: &[&str],
    files: &[(PathBuf, String)],
    timeout_secs: u64,
) -> Result<ScriptReport, Error> {
    use std::sync::{Arc, Mutex};
    let kind = match runtime {
        Runtime::Node => jig_isolation::Runtime::Node,
        Runtime::Python => jig_isolation::Runtime::Python,
    };
    let tickets = Arc::new(Mutex::new(Vec::new()));
    let observed = tickets.clone();
    let bound = agent.clone();
    let result = jig_isolation::run_script(
        kind,
        executable,
        script,
        args,
        files,
        timeout_secs,
        move |input, output, stop| {
            channel::serve_tracked(
                &bound,
                std::io::BufReader::new(input),
                output,
                &stop,
                Some(&observed),
            )
        },
    );
    let ids = tickets.lock().map_err(|_| Error::Unavailable)?;
    let reviews: Vec<_> = ids
        .iter()
        .filter_map(|t| agent.host.review(t).ok())
        .collect();
    let Ok((exit_code, requests)) = result else {
        for review in reviews {
            let _ = agent.cancel(&review.request_id);
        }
        return Err(Error::IsolationFailed);
    };
    Ok(ScriptReport {
        process: Report {
            isolation: "windows-lpac",
            exit_code,
            requests,
        },
        reviews,
    })
}

#[cfg(not(windows))]
pub fn run_script(
    _: &Agent,
    _: Runtime,
    _: &Path,
    _: &Path,
    _: &[&str],
    _: &[(PathBuf, String)],
    _: u64,
) -> Result<ScriptReport, Error> {
    Err(Error::IsolationFailed)
}

/// A process receipt, independent from the decisions on individual actions.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Report {
    pub isolation: &'static str,
    pub exit_code: u32,
    /// Complete input frames processed, including refused requests.
    pub requests: usize,
}

/// Launch an executable selected by the trusted host under a Windows LPAC.
///
/// This call blocks. Use a dedicated agent identity and a fresh request ID for
/// each operation. Inspect the host's pending queue even after process failure.
/// A process exit or timeout does not revoke a previously submitted action.
/// On unsupported platforms the program is never started.
#[cfg(windows)]
pub fn run(
    agent: &Agent,
    program: &Path,
    args: &[&str],
    timeout_secs: u64,
) -> Result<Report, Error> {
    let agent = agent.clone();
    let (exit_code, requests) =
        jig_isolation::run(program, args, timeout_secs, move |input, output, stop| {
            channel::serve(&agent, std::io::BufReader::new(input), output, &stop)
        })
        .map_err(|_| Error::IsolationFailed)?;
    Ok(Report {
        isolation: "windows-lpac",
        exit_code,
        requests,
    })
}

/// Isolation is unavailable on this platform. The program is never started.
#[cfg(not(windows))]
pub fn run(_: &Agent, _: &Path, _: &[&str], _: u64) -> Result<Report, Error> {
    Err(Error::IsolationFailed)
}

#[cfg(windows)]
mod channel {
    use crate::{Action, Agent, Outcome};
    use serde_json::{Value, json};
    use std::io::{BufRead, Read, Write};
    use std::sync::{
        Mutex,
        atomic::{AtomicBool, Ordering},
    };

    const FRAME_BYTES: usize = 512 * 1024;
    const MAX_REQUESTS: usize = 128;

    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Request {
        request_id: String,
        tool: String,
        resource: String,
        args: Value,
    }

    fn portable(value: &Value, depth: u8) -> bool {
        if depth > 96 {
            return false;
        }
        match value {
            Value::Number(n) => n.as_f64().is_some_and(|v| {
                v.abs() <= 9_007_199_254_740_991.0 && !(v == 0.0 && v.is_sign_negative())
            }),
            Value::Object(fields) => fields.iter().all(|(k, v)| {
                !matches!(k.as_str(), "__proto__" | "prototype" | "constructor")
                    && portable(v, depth + 1)
            }),
            Value::Array(items) => items.iter().all(|v| portable(v, depth + 1)),
            _ => true,
        }
    }

    fn receive(
        agent: &Agent,
        line: &[u8],
        stop: &AtomicBool,
        tickets: Option<&Mutex<Vec<String>>>,
    ) -> Value {
        // Serde can also deserialize a struct from a positional array.
        let parsed = line
            .trim_ascii_start()
            .starts_with(b"{")
            .then(|| super::decode_frame(line).ok())
            .flatten()
            .and_then(|v| serde_json::from_value::<Request>(v).ok());
        let Some(request) = parsed else {
            return json!({"status":"denied","code":"invalid_frame"});
        };
        if tickets.is_some() && !portable(&request.args, 0) {
            return json!({"status":"denied","code":"invalid_arguments"});
        }
        let action = Action::new(&request.tool, &request.resource, request.args);
        match agent.request_review_until(&request.request_id, action, stop) {
            Ok(Outcome::Pending(ticket)) => {
                if let Some(ids) = tickets {
                    let mut ids = ids.lock().expect("only this broker records tickets");
                    if stop.load(Ordering::Acquire) {
                        let _ = agent.cancel(&request.request_id);
                        return json!({"status":"denied","code":"cancelled"});
                    }
                    ids.push(ticket);
                }
                json!({"status":"pending"})
            }
            Err(error) => json!({"status":"denied","code":error.code()}),
            // Never send host results or review metadata down this channel.
            Ok(_) => json!({"status":"denied","code":"unexpected_outcome"}),
        }
    }

    pub(super) fn serve(
        agent: &Agent,
        input: impl BufRead,
        output: impl Write,
        stop: &AtomicBool,
    ) -> Result<usize, String> {
        serve_tracked(agent, input, output, stop, None)
    }

    pub(super) fn serve_tracked(
        agent: &Agent,
        mut input: impl BufRead,
        mut output: impl Write,
        stop: &AtomicBool,
        tickets: Option<&Mutex<Vec<String>>>,
    ) -> Result<usize, String> {
        let mut line = Vec::new();
        let mut count = 0;
        while !stop.load(Ordering::Acquire) {
            line.clear();
            let exhausted = count == MAX_REQUESTS;
            let cap = if exhausted { 1 } else { FRAME_BYTES + 1 };
            let bytes = input
                .by_ref()
                .take(cap as u64)
                .read_until(b'\n', &mut line)
                .map_err(|_| "Cannot read isolated request")?;
            if stop.load(Ordering::Acquire) {
                break;
            }
            if bytes == 0 {
                return Ok(count);
            }
            let fatal = exhausted || bytes > FRAME_BYTES || !line.ends_with(b"\n");
            let reply = if fatal {
                json!({"status":"denied","code":"stream_limit"})
            } else {
                receive(agent, &line, stop, tickets)
            };
            if stop.load(Ordering::Acquire) {
                break;
            }
            writeln!(output, "{reply}")
                .and_then(|_| output.flush())
                .map_err(|_| "Cannot reply to isolated agent")?;
            if fatal {
                return Err("Isolated request stream closed".into());
            }
            count += 1;
        }
        Err("Isolated request stream cancelled".into())
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use crate::{Access, Firewall, Policy};
        use std::sync::Arc;

        const REQUEST: &[u8] =
            b"{\"request_id\":\"one\",\"tool\":\"draft\",\"resource\":\"posts/one\",\"args\":true}\n";

        fn host(stop_during_validation: Option<Arc<AtomicBool>>) -> Firewall {
            let mut builder = Firewall::builder();
            builder.register_role("editor").unwrap();
            builder
                .register_tool(
                    "draft",
                    move |_: &Action| {
                        if let Some(flag) = &stop_during_validation {
                            flag.store(true, Ordering::Release);
                        }
                        Ok(())
                    },
                    |_: &Action| panic!("unexpected dispatch"),
                )
                .unwrap();
            let mut policy = Policy::new();
            policy
                .grant("editor", "draft", "posts/one", Access::Allow)
                .unwrap();
            builder.build(policy).unwrap()
        }

        #[test]
        fn cancellation_after_validation_cannot_leave_a_late_review() {
            let stop = Arc::new(AtomicBool::new(false));
            let host = host(Some(stop.clone()));
            let agent = host.bind("editor").unwrap();
            let mut output = Vec::new();
            assert!(serve(&agent, REQUEST, &mut output, &stop).is_err());
            assert!(stop.load(Ordering::Acquire));
            assert!(output.is_empty());
            assert!(host.pending().unwrap().is_empty());
        }

        #[test]
        fn neither_oversized_requests_nor_extra_frames_reach_the_queue() {
            let host = host(None);
            let agent = host.bind("editor").unwrap();
            let stop = AtomicBool::new(false);
            let mut oversized = vec![b' '; FRAME_BYTES];
            oversized.extend_from_slice(REQUEST);
            let mut excess = b"{}\n".repeat(MAX_REQUESTS);
            excess.extend_from_slice(REQUEST);
            for frame in [oversized, excess] {
                let mut out = Vec::new();
                assert!(serve(&agent, frame.as_slice(), &mut out, &stop).is_err());
                let last = String::from_utf8(out).unwrap();
                assert!(last.lines().last().unwrap().contains("stream_limit"));
                assert!(host.pending().unwrap().is_empty());
            }
        }
    }
}
