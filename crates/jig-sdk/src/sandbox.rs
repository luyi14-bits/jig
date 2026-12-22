//! Host-controlled, review-only bridge for standalone Windows agents.
//!
//! The child sends one JSON object per line on stdout and reads one answer
//! from stdin. Each request has exactly four fields:
//! `{"request_id":"job-1","tool":"draft","resource":"posts/one","args":"text"}`.
//! The host supplies the identity. Even a tool with an immediate grant queues
//! for review. The guest receives no approval ticket and cannot dispatch a tool.

use crate::{Agent, Error};
use std::path::Path;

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
    use std::sync::atomic::{AtomicBool, Ordering};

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

    fn receive(agent: &Agent, line: &[u8], stop: &AtomicBool) -> Value {
        // Serde can also deserialize a struct from a positional array.
        let parsed = line
            .trim_ascii_start()
            .starts_with(b"{")
            .then(|| serde_json::from_slice::<Request>(line).ok())
            .flatten();
        let Some(request) = parsed else {
            return json!({"status":"denied","code":"invalid_frame"});
        };
        let action = Action::new(&request.tool, &request.resource, request.args);
        match agent.request_review_until(&request.request_id, action, stop) {
            Ok(Outcome::Pending(_)) => json!({"status":"pending"}),
            Err(error) => json!({"status":"denied","code":error.code()}),
            // Never send host results or review metadata down this channel.
            Ok(_) => json!({"status":"denied","code":"unexpected_outcome"}),
        }
    }

    pub(super) fn serve(
        agent: &Agent,
        mut input: impl BufRead,
        mut output: impl Write,
        stop: &AtomicBool,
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
                receive(agent, &line, stop)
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
