//! The server runs in its own executable. All peers and model fixtures use loopback.
use jig::firewall::{Action, Guard};
use reqwest::blocking::Client;
use serde_json::{Value, json};
use std::fs;
use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};
use tempfile::{TempDir, tempdir};
use uuid::Uuid;

const PM: &str = "Luyi14-pm-mentor";

// Interoperability oracle only. Neither the library nor the binary links to or starts Python.
const SDK_ORACLE: &str = r#"
import asyncio, os, socket, pathlib
import httpx, uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from a2a.client import ClientConfig, create_client
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (AgentCard, AgentCapabilities, AgentInterface, AgentSkill,
                       Message, Part, Role, SendMessageRequest)

async def check_clients():
    base = os.environ["JIG_ORACLE_BASE"]
    headers = {"Authorization": "Bearer " + os.environ["JIG_ORACLE_TOKEN"]}
    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=10) as http:
        async with streamable_http_client(base + "/mcp", http_client=http) as (read,write,_):
            async with ClientSession(read,write) as session:
                assert (await session.initialize()).serverInfo.name == "jig-toolguard"
                assert "Luyi14-pm-mentor" in {tool.name for tool in (await session.list_tools()).tools}
                result = await session.call_tool("Luyi14-pm-mentor",{"prompt":"official"})
                assert not result.isError and result.content[0].text == "laiciffo"
        client = await create_client(base, ClientConfig(streaming=False, httpx_client=http))
        try:
            request = SendMessageRequest(message=Message(
                message_id="oracle", role=Role.ROLE_USER, parts=[Part(text="official")]))
            replies = [item async for item in client.send_message(request)]
            assert len(replies) == 1 and replies[0].message.role == Role.ROLE_AGENT
            assert replies[0].message.parts[0].text == "laiciffo"
        finally:
            await client.close()

class Echo(AgentExecutor):
    async def execute(self, context, event_queue):
        await event_queue.enqueue_event(Message(message_id="reply", role=Role.ROLE_AGENT,
            parts=[Part(text=context.get_user_input().upper())]))
    async def cancel(self, context, event_queue):
        raise AssertionError("unexpected cancellation")

async def run():
    await check_clients()
    mcp = FastMCP("reference", json_response=False, stateless_http=False)
    @mcp.tool()
    def double(value: int) -> int:
        return 2 * value
    app = mcp.streamable_http_app()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        host, port = sock.getsockname()
        card = AgentCard(name="oracle", description="Uppercase", version="1",
            supported_interfaces=[AgentInterface(url=f"http://{host}:{port}/rpc",
                protocol_binding="JSONRPC", protocol_version="1.0")],
            capabilities=AgentCapabilities(), default_input_modes=["text/plain"],
            default_output_modes=["text/plain"],
            skills=[AgentSkill(id="upper",name="upper",description="Uppercase",tags=["text"])])
        handler = DefaultRequestHandler(agent_executor=Echo(),task_store=InMemoryTaskStore(),agent_card=card)
        app.routes.extend(create_agent_card_routes(card))
        app.routes.extend(create_jsonrpc_routes(handler,"/rpc"))
        server = uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if task.done():
                return await task
            await asyncio.sleep(0.01)
        pathlib.Path("ready").write_text(f"{host}:{port}")
        await task

asyncio.run(run())
"#;

#[test]
#[ignore = "requires JIG_INTEROP_PYTHON with official MCP and A2A SDKs"]
fn official_sdks_in_both_directions() {
    let python = std::env::var_os("JIG_INTEROP_PYTHON").expect("JIG_INTEROP_PYTHON");
    let service = Service::start(true, true);
    let dir = tempdir().unwrap();
    let mut command = Command::new(python);
    let mut oracle = Process(
        hidden(&mut command)
            .args(["-I", "-c", SDK_ORACLE])
            .current_dir(dir.path())
            .env("JIG_ORACLE_BASE", service.base)
            .env("JIG_ORACLE_TOKEN", service.token)
            .spawn()
            .unwrap(),
    );
    let base = wait_address(&mut oracle, dir.path());
    let guard = Guard::open(dir.path()).unwrap();
    bind(&guard, &base, None);
    let mut double = action("MCP");
    double.args = json!({"peer":"mcp","tool":"double","arguments":{"value":21}});
    assert_eq!(approved(&guard, &double)["content"][0]["text"], "42");
    assert_eq!(
        approved(&guard, &action("A2A"))["message"]["parts"][0]["text"],
        "ABC中文"
    );
}

struct Process(Child);

impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn hidden(command: &mut Command) -> &mut Command {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    command
}

fn wait_address(process: &mut Process, directory: &Path) -> String {
    let end = Instant::now() + Duration::from_secs(30);
    loop {
        assert!(
            process.0.try_wait().unwrap().is_none(),
            "Service exited at startup"
        );
        if let Ok(address) = fs::read_to_string(directory.join("ready"))
            && let Ok(address) = address.trim().parse::<std::net::SocketAddr>()
        {
            assert!(address.ip().is_loopback());
            return format!("http://{address}");
        }
        assert!(Instant::now() < end, "Service startup timed out");
        thread::sleep(Duration::from_millis(20));
    }
}

fn listener() -> TcpListener {
    TcpListener::bind("127.0.0.1:0").unwrap()
}

fn read_request(socket: &mut TcpStream) -> (String, Vec<u8>) {
    socket
        .set_read_timeout(Some(Duration::from_secs(5)))
        .unwrap();
    let mut input = BufReader::new(socket);
    let mut first = String::new();
    input.read_line(&mut first).unwrap();
    let mut length = 0;
    loop {
        let mut line = String::new();
        assert!(input.read_line(&mut line).unwrap() > 0);
        if line == "\r\n" {
            break;
        }
        if let Some(n) = line.to_ascii_lowercase().strip_prefix("content-length:") {
            length = n.trim().parse().unwrap();
        }
    }
    assert!(length <= 2 * 1024 * 1024);
    let mut body = vec![0; length];
    input.read_exact(&mut body).unwrap();
    (first, body)
}

fn reply(socket: &mut TcpStream, status: &str, extra: &str, value: Value) {
    let body = value.to_string();
    write!(socket, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nConnection: close\r\n{extra}Content-Length: {}\r\n\r\n{body}", body.len()).unwrap();
}

// A real OpenAI-compatible local HTTP endpoint. It derives each answer from its input.
fn model_provider(listener: TcpListener, stop: mpsc::Receiver<()>) {
    listener.set_nonblocking(true).unwrap();
    while stop.recv_timeout(Duration::from_millis(5)) == Err(mpsc::RecvTimeoutError::Timeout) {
        let mut socket = match listener.accept() {
            Ok((socket, _)) => socket,
            Err(e) if e.kind() == ErrorKind::WouldBlock => continue,
            Err(e) => panic!("Model fixture failed to accept: {e}"),
        };
        socket.set_nonblocking(false).unwrap();
        let (line, body) = read_request(&mut socket);
        assert!(line.starts_with("POST /v1/chat/completions "));
        let request: Value = serde_json::from_slice(&body).unwrap();
        let payload: Value =
            serde_json::from_str(request["messages"][1]["content"].as_str().unwrap()).unwrap();
        let result: String = payload["request"].as_str().unwrap().chars().rev().collect();
        reply(
            &mut socket,
            "200 OK",
            "",
            json!({
                "choices":[{"finish_reason":"stop","message":{"role":"assistant","content":result}}]
            }),
        );
    }
}

struct Service {
    _process: Process,
    _provider: mpsc::Sender<()>,
    dir: TempDir,
    base: String,
    token: String,
}

impl Service {
    fn start(live: bool, auth: bool) -> Self {
        Self::configured(live, auth, &[])
    }

    fn configured(live: bool, auth: bool, options: &[&str]) -> Self {
        let dir = tempdir().unwrap();
        let token = Uuid::new_v4().to_string();
        let model = listener();
        let (provider, stop) = mpsc::channel();
        let mut command = Command::new(env!("CARGO_BIN_EXE_jig"));
        hidden(&mut command)
            .current_dir(dir.path())
            .stderr(Stdio::piped())
            .env_remove("JIG_PUBLIC_URL")
            .env_remove("JIG_SERVICE_TOKEN")
            .env_remove("JIG_MODEL_KEY")
            .env_remove("DEEPSEEK_API_KEY")
            .env(
                "JIG_MODEL_URL",
                format!("http://{}/v1", model.local_addr().unwrap()),
            )
            .env("JIG_MODEL", "local-reverse")
            .env("JIG_TIMEOUT", "5");
        thread::spawn(move || model_provider(model, stop));
        if auth {
            command.env("JIG_SERVICE_TOKEN", &token);
        }
        if live {
            command.arg("--live");
        }
        command.args(options).args(["serve", "127.0.0.1:0"]);
        let mut process = Process(command.spawn().unwrap());
        let stderr = process.0.stderr.take().unwrap();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let mut stderr = BufReader::new(stderr);
            let mut line = String::new();
            stderr.read_line(&mut line).unwrap();
            let _ = tx.send(line);
            let _ = std::io::copy(&mut stderr, &mut std::io::sink());
        });
        let startup = rx.recv_timeout(Duration::from_secs(10)).unwrap();
        let address = startup
            .trim()
            .strip_prefix("Jig listening on ")
            .expect("CLI failed to serve")
            .parse::<std::net::SocketAddr>()
            .unwrap();
        assert!(address.ip().is_loopback());
        let base = format!("http://{address}");
        Service {
            _process: process,
            _provider: provider,
            dir,
            base,
            token,
        }
    }
}

fn http() -> Client {
    Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(15))
        .build()
        .unwrap()
}

#[test]
fn checkpoint_details_stay_on_the_local_operator_channel() {
    let server = Service::configured(false, true, &["--pause", PM]);
    let client = http();
    let pending: Value = client
        .post(format!("{}/execute", server.base))
        .bearer_auth(&server.token)
        .json(&json!({"prompt":"private review request"}))
        .send()
        .unwrap()
        .json()
        .unwrap();
    assert_eq!(pending["status"], "pending");
    for field in ["review_prompt", "review_id", "review_role"] {
        assert!(pending.get(field).is_none());
    }
    let session = pending["session_id"].as_str().unwrap();
    let status: Value = client
        .get(format!("{}/status/{session}", server.base))
        .bearer_auth(&server.token)
        .send()
        .unwrap()
        .json()
        .unwrap();
    assert_eq!(pending, status);
    let reviewed = hidden(&mut Command::new(env!("CARGO_BIN_EXE_jig")))
        .current_dir(server.dir.path())
        .args(["--pause", PM, "pending"])
        .output()
        .unwrap();
    assert!(reviewed.status.success());
    let local: Value = serde_json::from_slice(&reviewed.stdout).unwrap();
    let view = &local["workflows"][0];
    assert_eq!(view["session_id"], session);
    assert!(view["review_id"].as_str().is_some_and(|s| !s.is_empty()));
    assert_eq!(view["review_role"], PM);
    assert!(
        view["review_prompt"]
            .as_str()
            .unwrap()
            .contains("private review request")
    );
}

fn action(protocol: &str) -> Action {
    Action {
        role: PM.into(),
        tool: protocol.into(),
        args: match protocol {
            "MCP" => json!({"peer":"mcp","tool":PM,"arguments":{"prompt":"abc中文"}}),
            "A2A" => json!({"peer":"agent","prompt":"abc中文"}),
            _ => unreachable!(),
        },
    }
}

fn bind(guard: &Guard, base: &str, token: Option<String>) {
    guard
        .bind_peer("mcp", &format!("{base}/mcp"), token.clone())
        .unwrap();
    guard.bind_peer("agent", base, token).unwrap();
}

fn approved(guard: &Guard, action: &Action) -> Value {
    let pending = guard.execute(action, None).unwrap();
    assert_eq!(pending.status, "pending");
    let done = guard.resolve(&pending.id, true).unwrap();
    assert_eq!(done.status, "executed", "{}", done.reason);
    assert!(
        guard.resolve(&pending.id, true).is_err(),
        "no ticket replay"
    );
    done.output
}

#[test]
fn rejected_and_denied_peers_receive_zero_connections_including_discovery() {
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    let peer = listener();
    peer.set_nonblocking(true).unwrap();
    let none = || assert_eq!(peer.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
    bind(
        &guard,
        &format!("http://{}", peer.local_addr().unwrap()),
        None,
    );
    none();
    for method in ["MCP", "A2A"] {
        let mut action = action(method);
        assert_eq!(guard.preview(&action).status, "pending");
        let pending = guard.execute(&action, None).unwrap();
        assert_eq!(pending.status, "pending");
        none();
        assert_eq!(
            guard.resolve(&pending.id, false).unwrap().status,
            "rejected"
        );
        assert!(guard.resolve(&pending.id, true).is_err());
        action.role = "unknown".into();
        assert_eq!(guard.execute(&action, None).unwrap().status, "denied");
        none();
    }
}

#[test]
fn no_redirect_or_cross_origin_card_can_forward_a_credential() {
    let sink = listener();
    sink.set_nonblocking(true).unwrap();
    let other = format!("http://{}/rpc", sink.local_addr().unwrap());
    for (method, redirect) in [("MCP", true), ("A2A", true), ("A2A", false)] {
        let server = listener();
        let dir = tempdir().unwrap();
        let guard = Guard::open(dir.path()).unwrap();
        let base = format!("http://{}", server.local_addr().unwrap());
        bind(&guard, &base, Some(Uuid::new_v4().to_string()));
        let pending = guard.execute(&action(method), None).unwrap();
        assert_eq!(pending.status, "pending");
        let target = other.clone();
        let (sender, receiver) = std::sync::mpsc::channel();
        thread::spawn(move || {
            let mut socket = server.accept().unwrap().0;
            let (request, _) = read_request(&mut socket);
            if redirect {
                reply(
                    &mut socket,
                    "307 Temporary Redirect",
                    &format!("Location: {target}\r\n"),
                    json!({}),
                );
            } else {
                reply(
                    &mut socket,
                    "200 OK",
                    "",
                    json!({"supportedInterfaces":[{
                        "url":target,"protocolBinding":"JSONRPC","protocolVersion":"1.0"
                    }]}),
                );
            }
            sender.send(request).unwrap();
        });
        let done = guard.resolve(&pending.id, true).unwrap();
        assert_eq!(done.status, "failed");
        let line = receiver.recv_timeout(Duration::from_secs(3)).unwrap();
        let prefix = if method == "MCP" {
            "POST /mcp "
        } else {
            "GET /.well-known/agent-card.json "
        };
        assert!(line.starts_with(prefix));
        assert_eq!(sink.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
    }
}

#[test]
fn approved_native_clients_call_a_separate_native_process() {
    let server = Service::start(true, true);
    let dir = tempdir().unwrap();
    let guard = Guard::open(dir.path()).unwrap();
    bind(&guard, &server.base, Some(server.token.clone()));
    let mcp = approved(&guard, &action("MCP"));
    assert_eq!(mcp["content"][0]["text"], "文中cba");
    assert_eq!(mcp["structuredContent"]["status"], "completed");
    let a2a = approved(&guard, &action("A2A"));
    assert_eq!(a2a["message"]["parts"][0]["text"], "文中cba");
}

#[test]
fn execution_history_and_guard_are_authenticated_and_cannot_approve() {
    let server = Service::start(true, true);
    let client = http();
    let url = |path: &str| format!("{}{path}", server.base);
    let post = |path: &str| client.post(url(path)).bearer_auth(&server.token);
    assert_eq!(client.get(url("/health")).send().unwrap().status(), 200);
    for path in [
        "/execute",
        "/stream",
        "/guard/check",
        "/guard/execute",
        "/mcp",
        "/a2a",
    ] {
        assert_eq!(
            client
                .post(url(path))
                .json(&json!({}))
                .send()
                .unwrap()
                .status(),
            401
        );
    }
    for path in ["/status", "/status/abc", "/.well-known/agent-card.json"] {
        assert_eq!(client.get(url(path)).send().unwrap().status(), 401);
    }
    for path in ["/guard/resolve", "/approve", "/resume", "/guard/bind"] {
        assert_eq!(
            post(path)
                .json(&json!({"approve":true}))
                .send()
                .unwrap()
                .status(),
            404
        );
    }
    let write = json!({"tool":"Write","args":{"path":"out.txt","content":"never"}});
    for path in ["/guard/check", "/guard/execute"] {
        for (key, value) in [
            ("role", json!("Luyi14-coding-ethics")),
            ("approval", json!(true)),
            ("session", json!("untrusted")),
        ] {
            let mut attempt = write.clone();
            attempt[key] = value;
            assert_eq!(post(path).json(&attempt).send().unwrap().status(), 422);
        }
        let denied: Value = post(path).json(&write).send().unwrap().json().unwrap();
        assert_eq!(denied["status"], "denied");
    }
    assert!(!server.dir.path().join("out.txt").exists());
    let result: Value = post("/execute")
        .json(&json!({"prompt":"jig data"}))
        .send()
        .unwrap()
        .json()
        .unwrap();
    assert_eq!(result["status"], "completed");
    assert_eq!(result["output"], "atad gij");
    let id = result["session_id"].as_str().unwrap();
    let stored: Value = client
        .get(url(&format!("/status/{id}")))
        .bearer_auth(&server.token)
        .send()
        .unwrap()
        .json()
        .unwrap();
    assert_eq!(stored, result);
    let events = post("/stream")
        .json(&json!({"prompt":"trial"}))
        .send()
        .unwrap()
        .text()
        .unwrap();
    assert!(events.starts_with("event: start\n"));
    assert_eq!(events.matches("event: step\n").count(), 4);
    assert_eq!(events.matches("event: result\n").count(), 1);
    assert!(events.contains("\"output\":\"lairt\""));
}

#[test]
fn protocol_validation_and_offline_results_are_truthful() {
    let service = Service::start(false, true);
    let client = http();
    let post = |path: &str| {
        client
            .post(format!("{}{path}", service.base))
            .bearer_auth(&service.token)
    };
    let ping = json!({"jsonrpc":"2.0","id":7,"method":"ping"});
    assert_eq!(
        post("/mcp")
            .header("Origin", "https://unexpected.invalid")
            .json(&ping)
            .send()
            .unwrap()
            .status(),
        403
    );
    assert_eq!(
        post("/mcp")
            .header("Host", "unexpected.invalid")
            .json(&ping)
            .send()
            .unwrap()
            .status(),
        403
    );
    assert_eq!(
        post("/mcp")
            .header("MCP-Protocol-Version", "bad")
            .json(&ping)
            .send()
            .unwrap()
            .status(),
        400
    );
    assert_eq!(
        post("/mcp")
            .json(&ping)
            .send()
            .unwrap()
            .json::<Value>()
            .unwrap(),
        json!({"jsonrpc":"2.0","id":7,"result":{}})
    );
    let notify = post("/mcp")
        .json(&json!({"jsonrpc":"2.0","method":"notifications/initialized"}))
        .send()
        .unwrap();
    assert_eq!(notify.status(), 202);
    assert!(notify.bytes().unwrap().is_empty());
    let mcp: Value = post("/mcp")
        .json(
            &json!({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
        "name":PM,"arguments":{"prompt":"offline"}}}),
        )
        .send()
        .unwrap()
        .json()
        .unwrap();
    assert_eq!(mcp["result"]["isError"], true);
    assert_eq!(mcp["result"]["structuredContent"]["status"], "mock");
    let msg = json!({"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{
        "role":"ROLE_USER","messageId":"test","parts":[{"text":"offline"}]}}});
    for (version, expected) in [("0.3", -32009), ("1.0", -32006)] {
        let result: Value = post("/a2a")
            .header("A2A-Version", version)
            .json(&msg)
            .send()
            .unwrap()
            .json()
            .unwrap();
        assert_eq!(result["error"]["code"], expected);
    }
    assert_eq!(
        post("/execute")
            .json(&json!({"prompt":"x".repeat(1024*1024)}))
            .send()
            .unwrap()
            .status(),
        413
    );
}

#[test]
fn no_token_means_discovery_only_even_on_loopback() {
    let service = Service::start(true, false);
    let client = http();
    let post = |path: &str| client.post(format!("{}{path}", service.base));
    let tools = json!({"jsonrpc":"2.0","id":1,"method":"tools/list"});
    assert_eq!(post("/mcp").json(&tools).send().unwrap().status(), 200);
    let invoke = json!({"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":PM,"arguments":{"prompt":"forbidden"}}});
    assert_eq!(post("/mcp").json(&invoke).send().unwrap().status(), 403);
    for path in [
        "/execute",
        "/stream",
        "/guard/check",
        "/guard/execute",
        "/mcp/call",
        "/a2a",
    ] {
        assert_eq!(post(path).json(&json!({})).send().unwrap().status(), 403);
    }
    assert_eq!(
        client
            .get(format!("{}/status", service.base))
            .send()
            .unwrap()
            .status(),
        403
    );
}
