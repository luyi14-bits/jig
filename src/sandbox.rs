//! Host-only restricted process launch. There is no unsandboxed fallback.
use crate::firewall::Guard;
use serde::Serialize;
use std::path::Path;
use uuid::Uuid;

#[derive(Clone)]
pub struct Sandbox {
    guard: Guard,
    role: String,
    timeout: u64,
}

#[derive(Debug, Serialize)]
pub struct Report {
    pub id: String,
    pub isolation: &'static str,
    pub exit_code: u32,
    /// Includes refused requests. A zero exit code never approves a queued tool.
    pub requests: usize,
}

impl Sandbox {
    /// Assign a trusted role. Never take the role, executable or command line from a model.
    pub fn new(guard: Guard, role: &str) -> Result<Self, String> {
        crate::skills::find(role).ok_or("Unknown agent role")?;
        Ok(Self {
            guard,
            role: role.to_owned(),
            timeout: 60,
        })
    }

    pub fn timeout_secs(mut self, timeout: u64) -> Result<Self, String> {
        if !(1..=600).contains(&timeout) {
            return Err("Sandbox timeout must be 1..600 seconds".into());
        }
        self.timeout = timeout;
        Ok(self)
    }

    /// Launch a standalone agent and broker its JSON lines. This call blocks.
    pub fn run(&self, executable: &Path, args: &[&str]) -> Result<Report, String> {
        let id = Uuid::new_v4().simple().to_string();
        self.guard.sandbox_event(&self.role, &id, "authorized")?;
        let result = self.launch(executable, args, &id);
        let state = if result.as_ref().is_ok_and(|r| r.exit_code == 0) {
            "executed"
        } else {
            "failed"
        };
        self.guard.sandbox_event(&self.role, &id, state)?;
        result
    }

    #[cfg(windows)]
    fn launch(&self, executable: &Path, args: &[&str], id: &str) -> Result<Report, String> {
        let role = self.role.clone();
        let guard = self.guard.clone();
        let (exit_code, requests) = jig_isolation::run(
            executable,
            args,
            self.timeout,
            move |input, output, cancelled| {
                crate::channel::serve_until(
                    &guard,
                    &role,
                    std::io::BufReader::new(input),
                    output,
                    Some(128),
                    &cancelled,
                )
            },
        )?;
        Ok(Report {
            id: id.into(),
            isolation: "windows-lpac",
            exit_code,
            requests,
        })
    }

    #[cfg(not(windows))]
    fn launch(&self, _: &Path, _: &[&str], _: &str) -> Result<Report, String> {
        Err("Windows LPAC unavailable on this platform. The agent was not started.".into())
    }
}
