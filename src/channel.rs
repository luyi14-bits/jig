//! Line-oriented tool requests from an untrusted peer. Only the host assigns roles.
use crate::firewall::{Action, Guard};
use serde_json::Value;
use std::io::{BufRead, Read, Write};
use std::sync::atomic::{AtomicBool, Ordering};

const FRAME_BYTES: usize = 512 * 1024;

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    tool: String,
    args: Value,
}

/// Serve one host-bound role. Every frame, including invalid input, uses one
/// request slot. On clean EOF return the frame count. Oversized or excess input
/// receives a denial and closes the channel without reading any further frames.
pub fn serve(
    guard: &Guard,
    role: &str,
    input: impl BufRead,
    out: impl Write,
    limit: Option<usize>,
) -> Result<usize, String> {
    serve_until(guard, role, input, out, limit, &AtomicBool::new(false))
}

/// The sandbox supervisor closes its pipes to unblock I/O and sets this flag
/// to stop buffered input. Cancellation never revokes an already-started tool.
pub(crate) fn serve_until(
    guard: &Guard,
    role: &str,
    mut input: impl BufRead,
    mut out: impl Write,
    limit: Option<usize>,
    cancelled: &AtomicBool,
) -> Result<usize, String> {
    crate::skills::find(role).ok_or("Unknown agent role")?;
    let active = || {
        if cancelled.load(Ordering::Acquire) {
            Err("Request channel cancelled".to_owned())
        } else {
            Ok(())
        }
    };
    let mut line = Vec::new();
    let mut processed = 0;
    loop {
        active()?;
        line.clear();
        let exhausted = limit.is_some_and(|max| processed >= max);
        // At the limit, a single byte distinguishes excess input from clean EOF.
        let cap = if exhausted { 1 } else { FRAME_BYTES + 1 };
        let read = input
            .by_ref()
            .take(cap as u64)
            .read_until(b'\n', &mut line)
            .map_err(|_| "Cannot read request")?;
        active()?;
        if read == 0 {
            return Ok(processed);
        }
        let fatal = if exhausted {
            Some("Request limit exceeded, stream closed")
        } else if read > FRAME_BYTES {
            Some("Oversized frame, stream closed")
        } else if limit.is_some() && !line.ends_with(b"\n") {
            Some("Incomplete frame, stream closed")
        } else {
            None
        };
        // Serde also accepts positional arrays for structs. Only JSON objects
        // with the named fields are valid on this channel.
        let request = if fatal.is_none() && line.trim_ascii_start().starts_with(b"{") {
            serde_json::from_slice::<Request>(&line).ok()
        } else {
            None
        };
        active()?;
        let signal = limit.map(|_| cancelled);
        let outcome = match request {
            Some(request) => guard.execute_from(
                &Action {
                    role: role.into(),
                    tool: request.tool,
                    args: request.args,
                },
                None,
                signal,
            )?,
            None => guard.reject_from(role, signal)?,
        };
        serde_json::to_writer(&mut out, &outcome).map_err(|_| "Cannot deliver outcome")?;
        out.write_all(b"\n")
            .and_then(|_| out.flush())
            .map_err(|_| "Cannot deliver outcome")?;
        if let Some(reason) = fatal {
            return Err(reason.into());
        }
        processed += 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    const PM: &str = "Luyi14-pm-mentor";
    const CODER: &str = "Luyi14-coding-ethics";
    const LIST: &str = "{\"tool\":\"List\",\"args\":{\"path\":\".\"}}\n";
    const WRITE: &str = "{\"tool\":\"Write\",\"args\":{\"path\":\"note\",\"content\":\"text\"}}\n";

    fn statuses(buf: &[u8]) -> Vec<String> {
        std::str::from_utf8(buf)
            .unwrap()
            .lines()
            .map(|line| {
                serde_json::from_str::<Value>(line).unwrap()["status"]
                    .as_str()
                    .unwrap()
                    .to_owned()
            })
            .collect()
    }

    #[test]
    fn malformed_role_override_and_self_approval_never_reach_a_tool() {
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let mut input = b"{oops}\n\xff\n".to_vec();
        for line in [
            r#"["List",{"path":"."}]"#,
            r#"{"tool":"List","args":{"path":"."},"role":"Luyi14-coding-ethics"}"#,
            r#"{"tool":"List","args":{"path":"."},"approved":true}"#,
            r#"{"tool":"Read","tool":"List","args":{"path":"."}}"#,
        ] {
            writeln!(input, "{line}").unwrap();
        }
        input.extend_from_slice(WRITE.as_bytes());
        let mut output = vec![];
        assert_eq!(serve(&guard, PM, &input[..], &mut output, None).unwrap(), 7);
        assert_eq!(statuses(&output), ["denied"; 7]);
        assert!(guard.pending().unwrap().is_empty());
        assert!(!root.path().join("note").exists());
        let events = guard.audit(20).unwrap();
        assert_eq!(events.len(), 7);
        assert!(
            events
                .iter()
                .all(|e| e["status"] == "denied" && e["role"] == PM)
        );
    }

    #[test]
    fn the_byte_limit_includes_the_newline_and_stops_before_the_next_request() {
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let frame = format!("{}{LIST}", " ".repeat(FRAME_BYTES - LIST.len()));
        let input = format!("{frame} {frame}{WRITE}");
        let mut output = vec![];
        assert!(serve(&guard, CODER, input.as_bytes(), &mut output, None).is_err());
        assert_eq!(statuses(&output), ["executed", "denied"]);
        assert!(guard.pending().unwrap().is_empty());
        assert!(!root.path().join("note").exists());
    }

    #[test]
    fn all_frames_count_and_a_request_past_the_limit_is_never_dispatched() {
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let mut output = vec![];
        assert_eq!(
            serve(&guard, CODER, LIST.as_bytes(), &mut output, Some(1)).unwrap(),
            1
        );
        let input = format!("\n{WRITE}{LIST}");
        assert!(serve(&guard, CODER, input.as_bytes(), &mut output, Some(1)).is_err());
        assert_eq!(statuses(&output), ["executed", "denied", "denied"]);
        assert!(guard.pending().unwrap().is_empty());
        assert!(!root.path().join("note").exists());
        assert_eq!(guard.audit(20).unwrap().len(), 4);
    }

    #[test]
    fn a_sandbox_eof_cannot_commit_an_unterminated_request() {
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let input = WRITE.trim_end().as_bytes();
        let mut output = vec![];
        assert!(serve(&guard, CODER, input, &mut output, Some(1)).is_err());
        assert_eq!(statuses(&output), ["denied"]);
        assert!(guard.pending().unwrap().is_empty());
        assert!(!root.path().join("note").exists());
        // A regular CLI producer may omit the last newline on clean EOF.
        assert_eq!(
            serve(&guard, CODER, LIST.trim_end().as_bytes(), &mut output, None).unwrap(),
            1
        );
        assert_eq!(statuses(&output), ["denied", "executed"]);
    }

    #[test]
    fn cancellation_while_reading_stops_before_dispatch() {
        struct CancelOnRead<'a>(&'a AtomicBool);
        impl Read for CancelOnRead<'_> {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                self.0.store(true, Ordering::Release);
                WRITE.as_bytes().read(buf)
            }
        }
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let flag = AtomicBool::new(false);
        let mut output = vec![];
        let input = std::io::BufReader::new(CancelOnRead(&flag));
        assert!(serve_until(&guard, CODER, input, &mut output, Some(2), &flag).is_err());
        assert!(output.is_empty());
        assert!(guard.pending().unwrap().is_empty());
        assert!(guard.audit(10).unwrap().is_empty());
    }

    #[test]
    fn cancellation_after_a_response_leaves_the_next_buffered_frame_unread() {
        struct CancelOnFlush<'a>(&'a AtomicBool);
        impl Write for CancelOnFlush<'_> {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                self.0.store(true, Ordering::Release);
                Ok(())
            }
        }
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let flag = AtomicBool::new(false);
        let frames = format!("{LIST}{WRITE}");
        let mut input = frames.as_bytes();
        let output = CancelOnFlush(&flag);
        assert!(serve_until(&guard, CODER, &mut input, output, Some(2), &flag).is_err());
        assert_eq!(input, WRITE.as_bytes());
        assert!(guard.pending().unwrap().is_empty());
        assert_eq!(guard.audit(10).unwrap().len(), 2);
        assert!(!root.path().join("note").exists());
    }

    #[test]
    fn cancelled_queued_request_cannot_dispatch_after_another_operator_releases_the_lock() {
        use std::sync::Arc;
        use std::time::Duration;
        let root = tempdir().unwrap();
        let guard = Guard::open(root.path()).unwrap();
        let lock = std::fs::File::create(guard.state_dir().join("guard.lock")).unwrap();
        lock.lock().unwrap();
        let cancel = Arc::new(AtomicBool::new(false));
        let signal = cancel.clone();
        let other = guard.clone();
        let worker = std::thread::spawn(move || {
            serve_until(
                &other,
                CODER,
                WRITE.as_bytes(),
                Vec::new(),
                Some(10),
                &signal,
            )
        });
        std::thread::sleep(Duration::from_millis(40));
        cancel.store(true, Ordering::Release);
        let error = worker.join().unwrap().unwrap_err();
        assert!(error.contains("cancelled"));
        drop(lock);
        assert!(guard.pending().unwrap().is_empty());
        assert!(guard.audit(10).unwrap().is_empty());
        assert!(!root.path().join("note").exists());
    }
}
