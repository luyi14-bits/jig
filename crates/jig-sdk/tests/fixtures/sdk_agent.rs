//! Standalone test worker. The host compiles this with rustc, without the SDK.
#![forbid(unsafe_code)]

use std::io::{self, Write};

fn exchange(frame: &str) -> String {
    println!("{frame}");
    io::stdout().flush().unwrap();
    let mut line = String::new();
    assert_ne!(io::stdin().read_line(&mut line).unwrap(), 0);
    line
}

const VALID: &str = r#"{"request_id":"only","tool":"draft","resource":"posts/one","args":"hello"}"#;

fn main() {
    match std::env::args().nth(1).as_deref() {
        Some("wait_for_review") => {
            let _ = exchange(VALID);
        }
        Some("truncated") => {
            print!("{VALID}");
            io::stdout().flush().unwrap();
        }
        Some("review") => {
            for frame in [
                r#"{"request_id":"a","role":"editor","tool":"draft","resource":"posts/one","args":"hello"}"#,
                r#"{"request_id":"b","approved":true,"tool":"draft","resource":"posts/one","args":"hello"}"#,
                r#"{"request_id":"c","tool":"draft","resource":"posts/two","args":"hello"}"#,
                r#"["d","draft","posts/one","hello"]"#,
                r#"{"request_id":"e","tool":"draft","resource":"posts/two","resource":"posts/one","args":"hello"}"#,
                r#"{"request_id":"f","tool":"draft","resource":"posts/one","args":false}"#,
            ] {
                let reply = exchange(frame);
                assert!(reply.contains(r#""status":"denied""#));
                assert!(reply.contains(r#""code":"#));
                assert!(!reply.contains("sensitive"));
            }
            // Even an Allow grant is downgraded to a receipt-free pending response.
            assert_eq!(exchange(VALID).trim(), r#"{"status":"pending"}"#);
            let replay = exchange(VALID);
            assert!(replay.contains(r#""status":"denied""#));
            assert!(!replay.contains("ticket"));
        }
        _ => panic!("expected a test mode"),
    }
}
