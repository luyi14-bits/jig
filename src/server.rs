//! Native HTTP/1.1 API. Only a local operator can resolve pending decisions.
use crate::engine::{Engine, RunResult};
use crate::firewall::{Action, Guard};
use crate::protocol::{MCP_VERSIONS, loopback};
use crate::skills;
use http_body_util::{BodyExt, Full, Limited, combinators::BoxBody};
use hyper::body::{Body, Bytes, Frame, Incoming};
use hyper::header::{AUTHORIZATION, CONTENT_TYPE, HOST, ORIGIN};
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper::{Request, Response, StatusCode};
use hyper_util::rt::{TokioIo, TokioTimer};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::VecDeque;
use std::convert::Infallible;
use std::net::{SocketAddr, TcpListener};
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::Duration;
use subtle::ConstantTimeEq;
use tokio::sync::{Semaphore, mpsc};
use tokio::time::timeout;
use url::Url;
use uuid::Uuid;

const VERSION: &str = env!("CARGO_PKG_VERSION");
const ROLE: &str = "Luyi14-pm-mentor";
const HISTORY: usize = 128;
const BODY_LIMIT: usize = 1024 * 1024;
type Reply = Response<BoxBody<Bytes, Infallible>>;

struct Service {
    guard: Guard,
    engine: Engine,
    token: Option<String>,
    public: Option<Url>,
    history: Mutex<VecDeque<Value>>,
    // Hold a permit for the whole job even when the requesting peer disconnects.
    workers: Arc<Semaphore>,
}

impl Service {
    fn record(&self, run: RunResult) -> Value {
        let mut value = json!(run);
        // Checkpoint fingerprints belong to the local review flow.
        if let Some(fields) = value.as_object_mut() {
            fields.remove("review_id");
        }
        let mut history = self.history.lock().unwrap_or_else(|e| e.into_inner());
        if history.len() == HISTORY {
            history.pop_front();
        }
        history.push_back(value.clone());
        value
    }

    fn authorized(&self, req: &Request<Incoming>) -> bool {
        let Some(token) = &self.token else {
            return false;
        };
        let mut values = req.headers().get_all(AUTHORIZATION).iter();
        let Some(auth) = values.next() else {
            return false;
        };
        values.next().is_none()
            && bool::from(auth.as_bytes().ct_eq(format!("Bearer {token}").as_bytes()))
    }

    fn base_url(&self, req: &Request<Incoming>, addr: SocketAddr) -> Option<String> {
        let host = req.headers().get(HOST)?.to_str().ok()?;
        let base = Url::parse(&format!("http://{host}")).ok()?;
        if !base.username().is_empty()
            || base.password().is_some()
            || base.path() != "/"
            || base.query().is_some()
            || base.fragment().is_some()
        {
            return None;
        }
        let local = base.port_or_known_default() == Some(addr.port())
            && match base.host()? {
                url::Host::Ipv4(ip) => addr.ip() == ip,
                url::Host::Ipv6(ip) => addr.ip() == ip,
                url::Host::Domain(_) => addr.ip().is_loopback() && loopback(&base),
            };
        let external = self.public.as_ref().is_some_and(|public| {
            let mut origin = base.clone();
            origin.set_scheme(public.scheme()).is_ok() && origin.origin() == public.origin()
        });
        if !local && !external {
            return None;
        }
        let endpoint = self.public.as_ref().unwrap_or(&base);
        let mut origins = req.headers().get_all(ORIGIN).iter();
        if let Some(origin) = origins.next()
            && (origins.next().is_some()
                || origin.to_str().ok()? != endpoint.origin().ascii_serialization())
        {
            return None;
        }
        Some(endpoint.as_str().trim_end_matches('/').to_owned())
    }
}

/// Serve until the listener fails. Without a token only local discovery is enabled.
pub fn serve(
    listener: TcpListener,
    guard: Guard,
    engine: Engine,
    token: Option<String>,
) -> Result<(), String> {
    let addr = listener.local_addr().map_err(|e| e.to_string())?;
    let token = token.filter(|s| !s.trim().is_empty());
    if token.is_none() && !addr.ip().is_loopback() {
        return Err("A bearer token is required outside loopback".into());
    }
    if token
        .as_ref()
        .is_some_and(|s| !s.bytes().all(|b| b.is_ascii_graphic()))
    {
        return Err("Bearer token contains unsupported characters".into());
    }
    let public = std::env::var("JIG_PUBLIC_URL")
        .ok()
        .filter(|s| !s.is_empty())
        .map(|s| Url::parse(&s).map_err(|_| "Invalid JIG_PUBLIC_URL"))
        .transpose()?;
    if let Some(url) = &public
        && ((!loopback(url) && url.scheme() != "https")
            || !matches!(url.scheme(), "http" | "https")
            || url.host().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
            || url.query().is_some()
            || url.fragment().is_some())
    {
        return Err(
            "JIG_PUBLIC_URL must be a clean HTTPS base URL (HTTP allowed on loopback)".into(),
        );
    }
    listener.set_nonblocking(true).map_err(|e| e.to_string())?;
    let state = Arc::new(Service {
        guard,
        engine,
        token,
        public,
        history: Mutex::default(),
        workers: Arc::new(Semaphore::new(16)),
    });
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .map_err(|e| e.to_string())?;
    runtime.block_on(async move {
        let listener = tokio::net::TcpListener::from_std(listener).map_err(|e| e.to_string())?;
        let connections = Arc::new(Semaphore::new(128));
        loop {
            let permit = connections
                .clone()
                .acquire_owned()
                .await
                .map_err(|e| e.to_string())?;
            let (socket, _) = listener.accept().await.map_err(|e| e.to_string())?;
            let local = socket.local_addr().map_err(|e| e.to_string())?;
            let state = state.clone();
            tokio::spawn(async move {
                let _permit = permit;
                let handler = service_fn(move |req| {
                    let state = state.clone();
                    async move { Ok::<_, Infallible>(handle(req, state, local).await) }
                });
                let _ = http1::Builder::new()
                    .timer(TokioTimer::new())
                    .header_read_timeout(Duration::from_secs(10))
                    .max_buf_size(32768)
                    .serve_connection(TokioIo::new(socket), handler)
                    .await;
            });
        }
    })
}

fn json_response(status: u16, value: Value) -> Reply {
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .header("cache-control", "no-store")
        .body(Full::new(Bytes::from(value.to_string())).boxed())
        .unwrap()
}

fn error(status: u16, reason: &str) -> Reply {
    json_response(status, json!({"error":reason}))
}

fn unauthorized(configured: bool) -> Reply {
    if !configured {
        return error(
            403,
            "Configure a bearer token to enable execution and history",
        );
    }
    let mut reply = error(401, "Bearer authentication required");
    reply
        .headers_mut()
        .insert("www-authenticate", "Bearer".parse().unwrap());
    reply
}

fn rpc_error(id: &Value, code: i32, reason: &str) -> Reply {
    json_response(
        200,
        json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":reason}}),
    )
}

fn rpc_ok(id: &Value, result: Value) -> Reply {
    json_response(200, json!({"jsonrpc":"2.0","id":id,"result":result}))
}

fn tool_list() -> Value {
    let tools: Vec<_> = skills::all().iter().map(|skill| json!({
        "name":skill.name, "description":skill.description,
        "inputSchema":{"type":"object","properties":{"prompt":{"type":"string","minLength":1,"maxLength":102400}},
            "required":["prompt"],"additionalProperties":false}
    })).collect();
    json!({"tools":tools})
}

fn card(base: &str) -> Value {
    let skills: Vec<_> = skills::all()
        .iter()
        .map(|s| {
            json!({
                "id":s.name, "name":s.name, "description":s.description, "tags":["jig"]
            })
        })
        .collect();
    json!({
        "name":"Jig", "description":"Run a registered Jig skill", "version":VERSION, "skills":skills,
        "supportedInterfaces":[{"url":format!("{base}/a2a"),"protocolBinding":"JSONRPC","protocolVersion":"1.0"}],
        "defaultInputModes":["text/plain"], "defaultOutputModes":["text/plain"],
        "capabilities":{"streaming":false,"pushNotifications":false},
        "securitySchemes":{"bearer":{"httpAuthSecurityScheme":{"scheme":"Bearer"}}},
        "securityRequirements":[{"schemes":{"bearer":{}}}]
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct GuardRequest {
    tool: String,
    args: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Workflow {
    prompt: String,
    #[serde(default)]
    context: serde_json::Map<String, Value>,
}

fn valid_prompt(prompt: &str) -> bool {
    !prompt.trim().is_empty() && prompt.chars().count() <= 102400
}

async fn handle(req: Request<Incoming>, state: Arc<Service>, addr: SocketAddr) -> Reply {
    let Some(base) = state.base_url(&req, addr) else {
        return error(403, "Invalid Host or Origin");
    };
    let path = req.uri().path().to_owned();
    if req.method() == "GET" && path == "/health" {
        return json_response(200, json!({"status":"ok","version":VERSION}));
    }
    let authorized = state.authorized(&req);
    let discovery = matches!(
        path.as_str(),
        "/mcp" | "/mcp/tools" | "/.well-known/agent-card.json"
    );
    if !authorized && (state.token.is_some() || !discovery) {
        return unauthorized(state.token.is_some());
    }
    if req.method() == "GET" {
        return match path.as_str() {
            "/mcp" => {
                let mut reply = error(405, "Only POST is supported");
                reply.headers_mut().insert("allow", "POST".parse().unwrap());
                reply
            }
            "/mcp/tools" => json_response(200, tool_list()),
            "/.well-known/agent-card.json" => json_response(200, card(&base)),
            "/status" => {
                let history = state.history.lock().unwrap_or_else(|e| e.into_inner());
                let sessions: Vec<_> = history
                    .iter()
                    .rev()
                    .map(|r| json!({"session_id":r["session_id"],"status":r["status"]}))
                    .collect();
                json_response(200, json!({"sessions":sessions}))
            }
            path if path.starts_with("/status/") => {
                let history = state.history.lock().unwrap_or_else(|e| e.into_inner());
                match history
                    .iter()
                    .rev()
                    .find(|r| r["session_id"] == path[8..])
                    .cloned()
                {
                    Some(run) => json_response(200, run),
                    None => error(404, "Unknown session"),
                }
            }
            _ => error(404, "Unknown route"),
        };
    }
    if req.method() != "POST"
        || !matches!(
            path.as_str(),
            "/mcp"
                | "/a2a"
                | "/mcp/call"
                | "/execute"
                | "/stream"
                | "/guard/check"
                | "/guard/execute"
        )
    {
        return error(404, "Unknown route");
    }
    let (parts, body) = req.into_parts();
    if !parts
        .headers
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.split(';').next())
        .is_some_and(|s| s.trim().eq_ignore_ascii_case("application/json"))
    {
        return error(415, "Expected application/json");
    }
    let bytes = match timeout(
        Duration::from_secs(10),
        Limited::new(body, BODY_LIMIT).collect(),
    )
    .await
    {
        Ok(Ok(data)) => data.to_bytes(),
        Ok(Err(_)) => return error(413, "Maximum request size is 1 MiB"),
        Err(_) => return error(408, "Request timed out"),
    };
    let value: Value = match serde_json::from_slice(&bytes) {
        Ok(value) => value,
        Err(_) if matches!(path.as_str(), "/mcp" | "/a2a") => {
            return rpc_error(&Value::Null, -32700, "Parse error");
        }
        Err(_) => return error(400, "Invalid JSON"),
    };
    let Ok(permit) = state.workers.clone().try_acquire_owned() else {
        return error(503, "Server busy");
    };
    if matches!(path.as_str(), "/execute" | "/stream") {
        let Ok(mut job) = serde_json::from_value::<Workflow>(value) else {
            return error(422, "Invalid workflow request");
        };
        if !valid_prompt(&job.prompt) {
            return error(422, "Invalid prompt");
        }
        if !job.context.is_empty() {
            job.prompt
                .push_str(&format!("\n\n[请求上下文]\n{}", Value::Object(job.context)));
            if !valid_prompt(&job.prompt) {
                return error(422, "Prompt and context exceed 102400 characters");
            }
        }
        if path == "/stream" {
            return stream(state, job.prompt, permit);
        }
        return tokio::task::spawn_blocking(move || {
            let _permit = permit;
            match state.engine.run(&job.prompt) {
                Ok(run) => json_response(200, state.record(run)),
                Err(_) => error(500, "Execution failed"),
            }
        })
        .await
        .unwrap_or_else(|_| error(500, "Worker failed"));
    }
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        match path.as_str() {
            "/guard/check" | "/guard/execute" => {
                let Ok(input) = serde_json::from_value::<GuardRequest>(value) else {
                    return error(422, "Expected only tool and args");
                };
                if !input.args.is_object() {
                    return error(422, "Expected an argument object");
                }
                let action = Action {
                    role: ROLE.into(),
                    tool: input.tool,
                    args: input.args,
                };
                if path == "/guard/check" {
                    return json_response(200, json!(state.guard.preview(&action)));
                }
                match state.guard.execute(&action, None) {
                    Ok(result) => json_response(200, json!(result)),
                    Err(_) => error(500, "Guard execution failed"),
                }
            }
            "/mcp/call" => match skill_call(&state, &value) {
                Ok(run) => json_response(200, run),
                Err((_, reason)) => error(422, reason),
            },
            _ => protocol(&state, &parts, &value, authorized),
        }
    })
    .await
    .unwrap_or_else(|_| error(500, "Worker failed"))
}

type RpcResult = Result<Value, (i32, &'static str)>;

fn skill_call(state: &Service, params: &Value) -> RpcResult {
    let name = params["name"]
        .as_str()
        .and_then(skills::find)
        .ok_or((-32602, "Unknown skill"))?
        .name;
    let args = params["arguments"]
        .as_object()
        .filter(|args| args.len() == 1)
        .ok_or((-32602, "Expected only prompt"))?;
    let prompt = args
        .get("prompt")
        .and_then(Value::as_str)
        .filter(|p| valid_prompt(p))
        .ok_or((-32602, "Invalid prompt"))?;
    let run = state
        .engine
        .run_skill(name, prompt)
        .map_err(|_| (-32603, "Execution failed"))?;
    Ok(state.record(run))
}

fn mcp(state: &Service, method: &str, params: &Value) -> RpcResult {
    match method {
        "initialize" => {
            let requested = params["protocolVersion"]
                .as_str()
                .filter(|_| params["clientInfo"].is_object())
                .ok_or((-32602, "Invalid initialization parameters"))?;
            let version = if MCP_VERSIONS.contains(&requested) {
                requested
            } else {
                MCP_VERSIONS[0]
            };
            Ok(json!({
                "protocolVersion":version, "capabilities":{"tools":{"listChanged":false}},
                "serverInfo":{"name":"jig-toolguard","version":VERSION}
            }))
        }
        "ping" => Ok(json!({})),
        "tools/list" => Ok(tool_list()),
        "tools/call" => {
            let reply = skill_call(state, params)?;
            let text = reply["output"]
                .as_str()
                .filter(|s| !s.is_empty())
                .or_else(|| reply["summary"].as_str())
                .unwrap_or("No completed result");
            Ok(
                json!({"content":[{"type":"text","text":text}],"structuredContent":reply,"isError":reply["status"] != "completed"}),
            )
        }
        _ => Err((-32601, "Method not found")),
    }
}

fn a2a(state: &Service, method: &str, params: &Value) -> RpcResult {
    if method != "SendMessage" {
        return Err((-32601, "Method not found"));
    }
    let message = &params["message"];
    if message["role"] != "ROLE_USER"
        || !message["messageId"].as_str().is_some_and(|s| !s.is_empty())
    {
        return Err((-32602, "Expected a user message with messageId"));
    }
    if message.get("taskId").is_some() {
        return Err((-32001, "Task not found"));
    }
    let parts = message["parts"]
        .as_array()
        .filter(|parts| !parts.is_empty())
        .ok_or((-32005, "Only text parts are supported"))?;
    let prompt = parts
        .iter()
        .map(|p| p["text"].as_str())
        .collect::<Option<Vec<_>>>()
        .ok_or((-32005, "Only text parts are supported"))?
        .join("\n");
    if params.get("metadata").is_some_and(|m| !m.is_object()) {
        return Err((-32602, "Invalid metadata"));
    }
    let name = match params["metadata"].get("skill") {
        Some(v) => v.as_str().ok_or((-32602, "Invalid skill"))?,
        None => ROLE,
    };
    let result = skill_call(state, &json!({"name":name,"arguments":{"prompt":prompt}}))?;
    if result["status"] != "completed"
        || !result["output"]
            .as_str()
            .is_some_and(|s| !s.trim().is_empty())
    {
        return Err((-32006, "No completed skill result"));
    }
    let context = message["contextId"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| Uuid::new_v4().to_string());
    Ok(
        json!({"message":{"messageId":Uuid::new_v4().to_string(),"role":"ROLE_AGENT",
        "contextId":context,"parts":[{"text":result["output"]}],"metadata":{"skill":name}}}),
    )
}

fn protocol(
    state: &Service,
    parts: &hyper::http::request::Parts,
    request: &Value,
    authorized: bool,
) -> Reply {
    let id = &request["id"];
    let Some(method) = request["method"]
        .as_str()
        .filter(|_| request["jsonrpc"] == "2.0")
    else {
        return rpc_error(&Value::Null, -32600, "Invalid request");
    };
    let is_mcp = parts.uri.path() == "/mcp";
    if is_mcp
        && parts
            .headers
            .get("mcp-protocol-version")
            .is_some_and(|v| !v.to_str().is_ok_and(|s| MCP_VERSIONS.contains(&s)))
    {
        return error(400, "Unsupported MCP protocol version");
    }
    if is_mcp && request.get("id").is_none() {
        return Response::builder()
            .status(StatusCode::ACCEPTED)
            .body(Full::new(Bytes::new()).boxed())
            .unwrap();
    }
    if !id.is_string() && !id.is_i64() && !id.is_u64() {
        return rpc_error(&Value::Null, -32600, "Invalid request ID");
    }
    if !authorized && !(is_mcp && matches!(method, "initialize" | "ping" | "tools/list")) {
        return unauthorized(false);
    }
    let empty = json!({});
    let params = request.get("params").unwrap_or(&empty);
    if !params.is_object() {
        return rpc_error(id, -32602, "Invalid parameters");
    }
    let result = if is_mcp {
        mcp(state, method, params)
    } else {
        let version = parts
            .headers
            .get("a2a-version")
            .and_then(|h| h.to_str().ok())
            .or_else(|| {
                parts
                    .uri
                    .query()?
                    .split('&')
                    .find_map(|p| p.strip_prefix("A2A-Version="))
            });
        if version != Some("1.0") {
            return rpc_error(id, -32009, "Expected A2A-Version 1.0");
        }
        a2a(state, method, params)
    };
    match result {
        Ok(result) => rpc_ok(id, result),
        Err((code, message)) => rpc_error(id, code, message),
    }
}

struct Events(mpsc::Receiver<Bytes>);

impl Body for Events {
    type Data = Bytes;
    type Error = Infallible;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Infallible>>> {
        self.0
            .poll_recv(cx)
            .map(|option| option.map(|data| Ok(Frame::data(data))))
    }
}

fn stream(state: Arc<Service>, prompt: String, permit: tokio::sync::OwnedSemaphorePermit) -> Reply {
    let (tx, rx) = mpsc::channel(16);
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let event = |kind: &str, value: Value| {
            let _ = tx.blocking_send(Bytes::from(format!("event: {kind}\ndata: {value}\n\n")));
        };
        event("start", json!({"status":"running"}));
        match state
            .engine
            .run_with_progress(&prompt, |name| event("step", json!({"name":name})))
        {
            Ok(run) => event("result", state.record(run)),
            Err(_) => event(
                "error",
                json!({"status":"failed","error":"Execution failed"}),
            ),
        }
    });
    Response::builder()
        .header(CONTENT_TYPE, "text/event-stream")
        .header("cache-control", "no-store")
        .header("x-accel-buffering", "no")
        .body(Events(rx).boxed())
        .unwrap()
}
