//! Mandatory, fail-closed dispatch for Jig-managed actions.
//! Inspection does not grant authority. Execution validates the actual input again.
use crate::{protocol, skills};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{
    Arc, RwLock,
    atomic::{AtomicBool, Ordering},
};
use std::time::{SystemTime, UNIX_EPOCH};
use url::Url;
use uuid::Uuid;

const MAX_TEXT: usize = 256 * 1024;
const AVAILABLE: [&str; 5] = ["List", "Read", "Write", "MCP", "A2A"];
const WRITERS: [&str; 4] = [
    "Luyi14-coding-ethics",
    "Luyi14-spec-pipeline",
    "Luyi14-devops",
    "Luyi14-project-secretary",
];

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Action {
    pub role: String,
    pub tool: String,
    pub args: Value,
}

/// Host restrictions only narrow built-in capabilities. Missing or malformed files
/// passed to with_policy are fatal. Nothing in the workspace auto-loads a policy.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct Policy {
    pub deny: BTreeSet<String>,
    pub require_approval: BTreeSet<String>,
    pub allow_by_role: BTreeMap<String, BTreeSet<String>>,
    pub model_origins: Option<BTreeSet<String>>,
}

impl Policy {
    pub fn from_file(path: impl AsRef<Path>) -> Result<Self, String> {
        let file = File::open(path).map_err(|_| "Could not open policy")?;
        let config: Self =
            serde_json::from_reader(BufReader::new(file)).map_err(|_| "Invalid policy JSON")?;
        config.validate()?;
        Ok(config)
    }

    fn validate(&self) -> Result<(), String> {
        if self.allow_by_role.keys().any(|r| skills::find(r).is_none()) {
            return Err("Unknown role in policy".into());
        }
        let mut action_tools = self
            .require_approval
            .iter()
            .chain(self.allow_by_role.values().flatten());
        if self.deny.iter().any(|name| {
            !matches!(name.as_str(), "Model" | "Sandbox") && !AVAILABLE.contains(&name.as_str())
        }) || action_tools.any(|name| !AVAILABLE.contains(&name.as_str()))
        {
            return Err("Unknown or unsupported tool in policy".into());
        }
        if let Some(origins) = &self.model_origins {
            for origin in origins {
                let url = endpoint(origin)?;
                if url.origin().ascii_serialization() != *origin {
                    return Err(
                        "Model origins must contain only scheme, host and optional port".into(),
                    );
                }
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Outcome {
    pub id: String,
    pub status: String,
    pub reason: String,
    pub output: Value,
}

#[derive(Clone)]
struct Peer {
    endpoint: String,
    token: Option<String>,
}

#[derive(Clone)]
pub struct Guard {
    root: PathBuf,
    state: PathBuf,
    policy: Arc<Policy>,
    peers: Arc<RwLock<BTreeMap<String, Peer>>>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Ticket {
    nonce: String,
    timestamp: u64,
    session_id: String,
    action: Action,
    destination: Option<String>,
    root: PathBuf,
}

impl Ticket {
    fn id(&self) -> Result<String, String> {
        let bytes = serde_json::to_vec(self).map_err(|_| "Cannot serialize action")?;
        Ok(format!("{:x}", Sha256::digest(bytes)))
    }
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}
fn error(_: std::io::Error) -> String {
    "Jig storage is unavailable".to_owned()
}

fn endpoint(value: &str) -> Result<Url, String> {
    let url = Url::parse(value).map_err(|_| "Invalid endpoint")?;
    if !(url.scheme() == "https" || (url.scheme() == "http" && protocol::loopback(&url)))
        || url.host().is_none()
        || url.password().is_some()
        || !url.username().is_empty()
        || url.fragment().is_some()
        || url.query().is_some()
    {
        return Err("Use a trusted HTTPS endpoint or loopback HTTP without embedded credentials, query or fragment".into());
    }
    Ok(url)
}

fn link(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return true;
        }
    }
    meta.file_type().is_symlink()
}

pub(crate) fn state_child(path: &Path, dir: bool) -> Result<(), String> {
    match path.symlink_metadata() {
        Ok(m) if !link(&m) && if dir { m.is_dir() } else { m.is_file() } => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && !dir => Ok(()),
        _ => Err("Invalid internal state path".into()),
    }
}

fn component(s: &str) -> bool {
    let base = s
        .split('.')
        .next()
        .unwrap_or("")
        .trim_end()
        .to_ascii_uppercase();
    !s.is_empty()
        && !s.starts_with('.')
        && !s.ends_with(['.', ' '])
        && !s
            .chars()
            .any(|c| c.is_control() || "<>:\"\\|?*~".contains(c))
        && !matches!(
            base.as_str(),
            "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
        )
        && !(base.len() == 4
            && (base.starts_with("COM") || base.starts_with("LPT"))
            && base.as_bytes()[3].is_ascii_digit())
        && !matches!(
            s.to_ascii_lowercase().as_str(),
            "credentials"
                | "credentials.json"
                | "id_rsa"
                | "id_ed25519"
                | "secrets"
                | "secrets.json"
                | "node_modules"
        )
        && ![".pem", ".key", ".p12", ".pfx", ".env", ".kdbx"]
            .iter()
            .any(|ext| s.to_ascii_lowercase().ends_with(ext))
}

fn required<'a>(args: &'a Value, key: &str) -> Result<&'a str, String> {
    args.get(key)
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| format!("Missing or empty {key}"))
}

fn fields(args: &Value, names: &[&str]) -> Result<(), String> {
    if args
        .as_object()
        .is_some_and(|m| m.len() == names.len() && names.iter().all(|n| m.contains_key(*n)))
    {
        Ok(())
    } else {
        Err("Arguments do not match the tool schema".into())
    }
}

impl Guard {
    pub fn open(root: impl AsRef<Path>) -> Result<Self, String> {
        Self::with_policy(root, Policy::default())
    }

    pub fn with_policy(root: impl AsRef<Path>, policy: Policy) -> Result<Self, String> {
        policy.validate()?;
        let root = fs::canonicalize(root).map_err(|_| "Workspace must be an existing directory")?;
        if !root.is_dir() {
            return Err("Workspace must be a directory".into());
        }
        let state = root.join(".jig");
        for dir in [&state, &state.join("pending")] {
            if let Err(e) = fs::create_dir(dir)
                && e.kind() != std::io::ErrorKind::AlreadyExists
            {
                return Err(error(e));
            }
            state_child(dir, true)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(dir, fs::Permissions::from_mode(0o700)).map_err(error)?;
            }
        }
        Ok(Self {
            root,
            state,
            policy: Arc::new(policy),
            peers: Default::default(),
        })
    }

    pub fn state_dir(&self) -> &Path {
        &self.state
    }

    /// Only the embedding host may populate the peer directory. Binding never connects.
    pub fn bind_peer(
        &self,
        name: &str,
        address: &str,
        token: Option<String>,
    ) -> Result<(), String> {
        if name.is_empty()
            || name.len() > 64
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
        {
            return Err("Invalid peer name".into());
        }
        let url = endpoint(address)?;
        let mut peers = self
            .peers
            .write()
            .map_err(|_| "Peer registry unavailable")?;
        if peers.contains_key(name) {
            return Err("Peer already bound".into());
        }
        peers.insert(
            name.to_owned(),
            Peer {
                endpoint: url.to_string(),
                token,
            },
        );
        Ok(())
    }

    fn peer(&self, args: &Value) -> Result<Peer, String> {
        let name = required(args, "peer")?;
        self.peers
            .read()
            .map_err(|_| "Peer registry unavailable")?
            .get(name)
            .cloned()
            .ok_or_else(|| "Peer must be bound by the host".into())
    }

    fn capable(&self, role: &str, tool: &str) -> bool {
        if skills::find(role).is_none()
            || self.policy.deny.contains(tool)
            || self
                .policy
                .allow_by_role
                .get(role)
                .is_some_and(|tools| !tools.contains(tool))
        {
            return false;
        }
        match tool {
            "Read" | "List" => true,
            "Write" => WRITERS.contains(&role),
            "MCP" | "A2A" => self.peers.read().is_ok_and(|m| !m.is_empty()),
            _ => false,
        }
    }

    pub fn tools_for(&self, role: &str) -> Vec<Value> {
        let mut mcp_names = vec!["Read", "List", "web_search", "fetch_page", "double"];
        mcp_names.extend(skills::all().iter().map(|s| s.name));
        let peer_names: Vec<String> = self
            .peers
            .read()
            .map(|m| m.keys().cloned().collect())
            .unwrap_or_default();
        AVAILABLE.iter().filter(|tool| self.capable(role,tool)).map(|tool| {
            let (desc,props)=match *tool {
                "Write"=>("Create a new UTF-8 file after operator approval",json!({"path":{"type":"string"},"content":{"type":"string"}})),
                "Read"=>("Read a workspace text file",json!({"path":{"type":"string"}})),
                "List"=>("List a workspace directory, use . for the root",json!({"path":{"type":"string"}})),
                "A2A"=>("Request a registered peer after approval",json!({"peer":{"type":"string","enum":peer_names},"prompt":{"type":"string"}})),
                _=>("Request a registered MCP tool after approval",json!({"peer":{"type":"string","enum":peer_names},"tool":{"type":"string","enum":mcp_names},"arguments":{"type":"object"}})),
            };
            let required:Vec<&String>=props.as_object().unwrap().keys().collect();
            json!({"type":"function","function":{"name":tool,"description":desc,"parameters":{"type":"object","properties":props,"additionalProperties":false,"required":required}}})
        }).collect()
    }

    fn local(&self, tool: &str, raw: &str) -> Result<PathBuf, String> {
        if tool == "List" && raw == "." {
            return Ok(self.root.clone());
        }
        if raw.len() > 1024 || raw.split('/').any(|p| !component(p)) {
            return Err(
                "Use a relative workspace path without hidden, sensitive or parent components"
                    .into(),
            );
        }
        let mut path = self.root.clone();
        let mut parts = raw.split('/').peekable();
        while let Some(part) = parts.next() {
            path.push(part);
            let last = parts.peek().is_none();
            let meta = path.symlink_metadata();
            if last && tool == "Write" {
                return match meta {
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(path),
                    _ => Err("Write is create-only and cannot replace an existing path".into()),
                };
            }
            let meta = meta.map_err(|_| "Path is not accessible")?;
            if link(&meta) || ((!last || tool == "List") && !meta.is_dir()) {
                return Err("Link or invalid directory in tool path".into());
            }
            if last && tool == "Read" && (!meta.is_file() || meta.len() > MAX_TEXT as u64) {
                return Err("Read requires a regular file up to 256 KiB".into());
            }
        }
        if !fs::canonicalize(&path)
            .map_err(|_| "Path unavailable")?
            .starts_with(&self.root)
        {
            return Err("Path escapes the workspace".into());
        }
        Ok(path)
    }

    fn inspect(&self, action: &Action) -> Result<bool, String> {
        let Action { role, tool, args } = action;
        if !self.capable(role, tool) {
            return Err("Role or tool not permitted by policy".into());
        }
        if serde_json::to_vec(args)
            .map_err(|_| "Invalid arguments")?
            .len()
            > MAX_TEXT * 2
        {
            return Err("Arguments too large".into());
        }
        match tool.as_str() {
            "Read" | "List" | "Write" => {
                if tool == "Write" {
                    fields(args, &["path", "content"])?;
                    if args["content"].as_str().is_none_or(|s| s.len() > MAX_TEXT) {
                        return Err("Expected UTF-8 content up to 256 KiB".into());
                    }
                } else {
                    fields(args, &["path"])?;
                }
                self.local(tool, required(args, "path")?)?;
            }
            "MCP" => {
                fields(args, &["peer", "tool", "arguments"])?;
                self.peer(args)?;
                let name = required(args, "tool")?;
                if (!matches!(
                    name,
                    "Read" | "List" | "web_search" | "fetch_page" | "double"
                ) && skills::find(name).is_none())
                    || !args["arguments"].is_object()
                {
                    return Err("Unapproved MCP method or invalid arguments".into());
                }
            }
            "A2A" => {
                fields(args, &["peer", "prompt"])?;
                self.peer(args)?;
                if required(args, "prompt")?.len() > 102400 {
                    return Err("Peer message too large".into());
                }
            }
            _ => return Err("Unsupported action".into()),
        }
        Ok(matches!(tool.as_str(), "Write" | "MCP" | "A2A")
            || self.policy.require_approval.contains(tool))
    }

    /// Informational only. A preview neither enqueues work nor authorizes a later call.
    pub fn preview(&self, action: &Action) -> Outcome {
        let (status, reason) = match self.inspect(action) {
            Ok(true) => ("pending", "Operator approval required".to_owned()),
            Ok(false) => ("allowed", "Permitted by current policy".to_owned()),
            Err(e) => ("denied", e),
        };
        Outcome {
            id: String::new(),
            status: status.into(),
            reason,
            output: Value::Null,
        }
    }

    fn lock(&self) -> Result<File, String> {
        self.lock_for(None)
    }

    fn lock_for(&self, cancelled: Option<&AtomicBool>) -> Result<File, String> {
        state_child(&self.state, true)?;
        state_child(&self.state.join("pending"), true)?;
        let path = self.state.join("guard.lock");
        state_child(&path, false)?;
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)
            .map_err(error)?;
        if let Some(cancelled) = cancelled {
            let started = std::time::Instant::now();
            loop {
                if cancelled.load(Ordering::Acquire) {
                    return Err("Request channel cancelled".into());
                }
                match file.try_lock() {
                    Ok(()) => break,
                    Err(std::fs::TryLockError::WouldBlock)
                        if started.elapsed() < std::time::Duration::from_secs(1) =>
                    {
                        std::thread::sleep(std::time::Duration::from_millis(5));
                    }
                    _ => return Err("Guard is busy, no action dispatched".into()),
                }
            }
            if cancelled.load(Ordering::Acquire) {
                return Err("Request channel cancelled".into());
            }
        } else {
            file.lock().map_err(error)?;
        }
        Ok(file)
    }

    /// Never copy prompts, URLs, tokens, file paths or tool payloads into this log.
    fn append(&self, action: &Action, id: &str, status: &str, reason: &str) -> Result<(), String> {
        let path = self.state.join("audit.jsonl");
        state_child(&path, false)?;
        let role = match action.role.as_str() {
            "jig-memory-summary" | "jig-memory-embedding" => action.role.as_str(),
            name if skills::find(name).is_some() => name,
            _ => "<unknown>",
        };
        let tool = if matches!(action.tool.as_str(), "Model" | "Sandbox")
            || AVAILABLE.contains(&action.tool.as_str())
        {
            action.tool.as_str()
        } else {
            "<unknown>"
        };
        let entry = json!({"id":id,"role":role,"tool":tool,"status":status,"reason":reason,"timestamp":now()});
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(path)
            .map_err(error)?;
        writeln!(file, "{entry}").map_err(error)?;
        file.sync_data().map_err(error)
    }

    fn record(
        &self,
        a: &Action,
        id: &str,
        status: &str,
        reason: &str,
        output: Value,
    ) -> Result<Outcome, String> {
        self.append(a, id, status, reason)?;
        Ok(Outcome {
            id: id.to_owned(),
            status: status.into(),
            reason: reason.to_owned(),
            output,
        })
    }

    fn destination(&self, a: &Action) -> Result<Option<String>, String> {
        if a.tool == "MCP" || a.tool == "A2A" {
            return Ok(Some(self.peer(&a.args)?.endpoint));
        }
        Ok(None)
    }

    /// The optional identifier is only a workflow binding, never an approval.
    pub fn execute(&self, a: &Action, session: Option<&str>) -> Result<Outcome, String> {
        self.execute_from(a, session, None)
    }

    pub(crate) fn execute_from(
        &self,
        a: &Action,
        session: Option<&str>,
        cancelled: Option<&AtomicBool>,
    ) -> Result<Outcome, String> {
        let lock = self.lock_for(cancelled)?;
        let id = Uuid::new_v4().simple().to_string();
        let inspection = self.inspect(a);
        if cancelled.is_some_and(|stop| stop.load(Ordering::Acquire)) {
            return Err("Request channel cancelled".into());
        }
        match inspection {
            Err(e) => self.record(a, &id, "denied", &e, Value::Null),
            Ok(false) => self.dispatch(a, &id, lock),
            Ok(true) => {
                let ticket = Ticket {
                    nonce: id,
                    timestamp: now(),
                    session_id: session.unwrap_or_default().to_string(),
                    action: a.clone(),
                    destination: self.destination(a)?,
                    root: self.root.clone(),
                };
                let id = ticket.id()?;
                let path = self.state.join("pending").join(format!("{id}.json"));
                let body = serde_json::to_vec(&ticket).map_err(|_| "Invalid ticket")?;
                let mut f = File::create_new(&path).map_err(error)?;
                f.write_all(&body).map_err(error)?;
                f.sync_all().map_err(error)?;
                drop(f);
                let result = self.record(
                    a,
                    &id,
                    "pending",
                    "Approval required before execution",
                    Value::Null,
                );
                if result.is_err() {
                    let _ = fs::remove_file(path);
                }
                result
            }
        }
    }

    pub fn execute_for_session(&self, a: &Action, session: &str) -> Result<Outcome, String> {
        if session.is_empty() || session.len() > 128 {
            return Err("Invalid session".into());
        }
        self.execute(a, Some(session))
    }

    fn load(&self, id: &str) -> Result<Ticket, String> {
        if id.len() != 64
            || !id
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        {
            return Err("Invalid approval ID".into());
        }
        let path = self.state.join("pending").join(format!("{id}.json"));
        state_child(&path, false)?;
        let file = File::open(path).map_err(|_| "Approval is missing or already consumed")?;
        let ticket: Ticket =
            serde_json::from_reader(file.take(1024 * 1024)).map_err(|_| "Unreadable approval")?;
        if ticket.id()? != id || ticket.root != self.root {
            return Err("Approval record changed".into());
        }
        Ok(ticket)
    }

    pub fn pending(&self) -> Result<Vec<Value>, String> {
        let _lock = self.lock()?;
        let mut out = Vec::new();
        for entry in fs::read_dir(self.state.join("pending")).map_err(error)? {
            let path = entry.map_err(error)?.path();
            if path.extension().and_then(|v| v.to_str()) != Some("json") {
                continue;
            }
            let id = path
                .file_stem()
                .and_then(|v| v.to_str())
                .ok_or("Invalid approval name")?;
            let t = self.load(id)?;
            out.push(json!({"id":id,"timestamp":t.timestamp,"session_id":t.session_id,
                "role":t.action.role,"tool":t.action.tool,"args":t.action.args,"destination":t.destination}));
        }
        out.sort_by_key(|t| t["timestamp"].as_u64());
        Ok(out)
    }

    pub fn resolve(&self, id: &str, approve: bool) -> Result<Outcome, String> {
        self.decide(id, approve, "")
    }

    pub fn resolve_for_session(
        &self,
        id: &str,
        approve: bool,
        session: &str,
    ) -> Result<Outcome, String> {
        if session.is_empty() {
            return Err("Expected a bound session".into());
        }
        self.decide(id, approve, session)
    }

    fn decide(&self, id: &str, approve: bool, session: &str) -> Result<Outcome, String> {
        let lock = self.lock()?;
        let t = self.load(id)?;
        if t.session_id != session {
            return Err("Use the original workflow to decide this approval".into());
        }
        let a = &t.action;
        let path = self.state.join("pending").join(format!("{id}.json"));
        let blocked = if !approve {
            Some(("rejected", "Rejected by operator"))
        } else if now().checked_sub(t.timestamp).is_none_or(|age| age > 3600) {
            Some(("denied", "Approval expired"))
        } else if self.inspect(a).is_err() || self.destination(a)? != t.destination {
            Some(("denied", "Policy or destination has changed"))
        } else {
            None
        };
        if let Some((status, message)) = blocked {
            let result = self.record(a, id, status, message, Value::Null)?;
            fs::remove_file(path).map_err(error)?;
            return Ok(result);
        }
        // Consume the immutable ticket under the OS lock before any side effect.
        // A crash after this point never makes it available for automatic replay.
        self.append(a, id, "approved", "Operator confirmed exact request")?;
        fs::remove_file(path).map_err(error)?;
        self.dispatch(a, id, lock)
    }

    fn dispatch(&self, a: &Action, id: &str, lock: File) -> Result<Outcome, String> {
        self.append(a, id, "authorized", "Pre-execution checks passed")?;
        let args = &a.args;
        let result = if matches!(a.tool.as_str(), "MCP" | "A2A") {
            let peer = self.peer(args)?;
            drop(lock);
            let reply = if a.tool == "MCP" {
                protocol::mcp(
                    &peer.endpoint,
                    peer.token.as_deref(),
                    required(args, "tool")?,
                    &args["arguments"],
                )
            } else {
                protocol::a2a(
                    &peer.endpoint,
                    peer.token.as_deref(),
                    required(args, "prompt")?,
                )
            };
            let _lock = self.lock()?;
            return match reply {
                Ok(value) if value.get("isError") != Some(&Value::Bool(true)) => {
                    self.record(a, id, "executed", "Peer responded", value)
                }
                _ => self.record(
                    a,
                    id,
                    "failed",
                    "Peer operation unconfirmed. Do not automatically replay.",
                    Value::Null,
                ),
            };
        } else {
            self.run_local(a)
        };
        match result {
            Ok(value) => self.record(a, id, "executed", "Local action completed", value),
            Err(message) => self.record(a, id, "failed", &message, Value::Null),
        }
    }

    fn run_local(&self, a: &Action) -> Result<Value, String> {
        let path = self.local(&a.tool, required(&a.args, "path")?)?;
        match a.tool.as_str() {
            "List" => {
                let mut names = Vec::new();
                for entry in fs::read_dir(path).map_err(error)? {
                    let entry = entry.map_err(error)?;
                    let Some(name) = entry.file_name().to_str().map(str::to_string) else {
                        continue;
                    };
                    if !component(&name) || link(&entry.path().symlink_metadata().map_err(error)?) {
                        continue;
                    }
                    if names.len() >= 1000 {
                        return Err("Directory listing exceeds limit".into());
                    }
                    names.push(name);
                }
                names.sort();
                Ok(json!(names))
            }
            "Read" => {
                let mut text = String::new();
                let file = File::open(path).map_err(error)?;
                let metadata = file.metadata().map_err(error)?;
                if !metadata.is_file() {
                    return Err("Not a regular file".into());
                }
                file.take(MAX_TEXT as u64 + 1)
                    .read_to_string(&mut text)
                    .map_err(|_| "Expected UTF-8 text")?;
                if text.len() > MAX_TEXT {
                    return Err("File too large".into());
                }
                Ok(Value::String(text))
            }
            "Write" => {
                let content = a.args["content"].as_str().ok_or("Missing content")?;
                let mut file = File::create_new(path).map_err(error)?;
                file.write_all(content.as_bytes()).map_err(error)?;
                file.sync_all().map_err(error)?;
                Ok(json!({"bytes":content.len()}))
            }
            _ => Err("Unknown action".into()),
        }
    }

    pub fn audit(&self, limit: usize) -> Result<Vec<Value>, String> {
        let _lock = self.lock()?;
        let path = self.state.join("audit.jsonl");
        state_child(&path, false)?;
        let max = limit.min(1000);
        if max == 0 || !path.exists() {
            return Ok(vec![]);
        }
        let mut records = std::collections::VecDeque::with_capacity(max);
        for line in BufReader::new(File::open(path).map_err(error)?).lines() {
            if records.len() == max {
                records.pop_front();
            }
            records.push_back(
                serde_json::from_str(&line.map_err(error)?).map_err(|_| "Invalid audit record")?,
            );
        }
        Ok(records.into_iter().rev().collect())
    }

    /// Preserve refusals made before dispatch (for example, an unadvertised tool).
    pub fn reject_input(&self, role: &str) -> Result<Outcome, String> {
        self.reject_from(role, None)
    }
    pub(crate) fn reject_from(
        &self,
        role: &str,
        cancelled: Option<&AtomicBool>,
    ) -> Result<Outcome, String> {
        let _lock = self.lock_for(cancelled)?;
        let action = Action {
            role: role.into(),
            tool: String::new(),
            args: Value::Null,
        };
        self.record(
            &action,
            &Uuid::new_v4().simple().to_string(),
            "denied",
            "Expected a single bounded tool and args object",
            Value::Null,
        )
    }

    pub(crate) fn record_denial(&self, role: &str, tool: &str) -> Result<(), String> {
        let _lock = self.lock()?;
        let action = Action {
            role: role.to_owned(),
            tool: tool.to_owned(),
            args: Value::Null,
        };
        self.append(
            &action,
            &Uuid::new_v4().simple().to_string(),
            "denied",
            "Tool request rejected before dispatch",
        )
    }

    /// Only the trusted host can request confinement. Agent tools never launch processes.
    pub(crate) fn sandbox_event(&self, role: &str, id: &str, status: &str) -> Result<(), String> {
        let _lock = self.lock_for(Some(&AtomicBool::new(false)))?;
        let action = Action {
            role: role.into(),
            tool: "Sandbox".into(),
            args: Value::Null,
        };
        if self.policy.deny.contains("Sandbox") || skills::find(role).is_none() {
            self.append(&action, id, "denied", "Sandbox launch denied by policy")?;
            return Err("Sandbox launch denied by policy".into());
        }
        let message = match status {
            "authorized" => "Host requested a restricted launch",
            "executed" => "Isolated process exited successfully",
            _ => "Isolation unavailable or agent failed",
        };
        self.append(&action, id, status, message)
    }

    /// Only the engine can supply the transport. No public 'send anyhow' path.
    pub(crate) fn model_call(
        &self,
        role: &str,
        url: &str,
        body: &Value,
        send: impl FnOnce() -> Result<Value, String>,
    ) -> Result<Value, String> {
        let a = Action {
            role: role.into(),
            tool: "Model".into(),
            args: Value::Null,
        };
        let id = Uuid::new_v4().simple().to_string();
        {
            let _lock = self.lock()?;
            let permitted = endpoint(url).is_ok_and(|u| {
                let path = u.path();
                (path.ends_with("/chat/completions") || path.ends_with("/embeddings"))
                    && self
                        .policy
                        .model_origins
                        .as_ref()
                        .is_none_or(|set| set.contains(&u.origin().ascii_serialization()))
            }) && (skills::find(role).is_some()
                || matches!(role, "jig-memory-summary" | "jig-memory-embedding"))
                && body.is_object()
                && !self.policy.deny.contains("Model");
            if !permitted {
                self.append(&a, &id, "denied", "Model endpoint or role denied")?;
                return Err("Model endpoint or role denied".into());
            }
            self.append(&a, &id, "authorized", "Pre-execution model policy passed")?;
        }
        let reply = send();
        let _lock = self.lock()?;
        if reply.is_ok() {
            self.append(&a, &id, "executed", "Model responded")?;
        } else {
            self.append(&a, &id, "failed", "Model request failed")?;
        }
        reply
    }
}
