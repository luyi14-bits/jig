//! Outbound protocol transports. Only the firewall calls these after authorization.
use reqwest::blocking::{Client, Response};
use reqwest::header::{ACCEPT, AUTHORIZATION, CONTENT_TYPE, HeaderMap, HeaderValue};
use serde_json::{Value, json};
use std::collections::HashSet;
use std::io::{BufRead, BufReader, Read};
use std::time::{Duration, Instant};
use url::{Host, Url};
use uuid::Uuid;

pub(crate) const MCP_VERSIONS: [&str; 3] = ["2025-11-25", "2025-06-18", "2025-03-26"];
const MAX_REPLY: u64 = 8 * 1024 * 1024;

pub(crate) fn loopback(url: &Url) -> bool {
    match url.host() {
        Some(Host::Domain(name)) => name.eq_ignore_ascii_case("localhost"),
        Some(Host::Ipv4(ip)) => ip.is_loopback(),
        Some(Host::Ipv6(ip)) => ip.is_loopback(),
        None => false,
    }
}

fn endpoint_url(value: &str) -> Result<Url, String> {
    let url = Url::parse(value).map_err(|_| "Invalid peer URL")?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
    {
        return Err("Peer must have an HTTP(S) URL without credentials or fragments".into());
    }
    Ok(url)
}

struct Wire {
    http: Client,
    url: Url,
    headers: HeaderMap,
    deadline: Instant,
}

impl Wire {
    fn new(endpoint: &str, token: Option<&str>) -> Result<Self, String> {
        let url = endpoint_url(endpoint)?;
        let mut headers = HeaderMap::new();
        if let Some(token) = token.filter(|t| !t.is_empty()) {
            if url.scheme() != "https" && !loopback(&url) {
                return Err("Bearer authentication requires HTTPS outside loopback".into());
            }
            let mut auth = HeaderValue::from_str(&format!("Bearer {token}"))
                .map_err(|_| "Invalid peer credential")?;
            auth.set_sensitive(true);
            headers.insert(AUTHORIZATION, auth);
        }
        // Never forward credentials to proxies, redirected requests or a second origin.
        let http = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(60))
            .build()
            .map_err(|_| "Unable to create protocol transport")?;
        Ok(Self {
            http,
            url,
            headers,
            deadline: Instant::now() + Duration::from_secs(90),
        })
    }

    fn rpc(&mut self, method: &str, params: Value) -> Result<Value, String> {
        let id = Uuid::new_v4().to_string();
        let notification = method.starts_with("notifications/");
        let mut message = json!({"jsonrpc":"2.0","method":method,"params":params});
        if !notification {
            message["id"] = json!(id);
        }
        // A peer may paginate tools. Bound the whole exchange, not only one page.
        let remaining = self
            .deadline
            .checked_duration_since(Instant::now())
            .ok_or("Peer deadline exceeded")?;
        let response = self
            .http
            .post(self.url.clone())
            .timeout(remaining.min(Duration::from_secs(60)))
            .headers(self.headers.clone())
            .header(CONTENT_TYPE, "application/json")
            .body(message.to_string())
            .send()
            .map_err(|_| format!("{method} transport failed"))?;
        if !response.status().is_success() {
            return Err(format!(
                "{method} returned HTTP {}",
                response.status().as_u16()
            ));
        }
        if notification {
            return if response.status().as_u16() == 202 {
                drain_ack(response);
                Ok(Value::Null)
            } else {
                Err("MCP initialization notification was not acknowledged".into())
            };
        }
        if method == "initialize"
            && let Some(session) = response.headers().get("mcp-session-id")
        {
            let mut value = session.clone();
            value.set_sensitive(true);
            self.headers.insert("mcp-session-id", value);
        }
        let reply = if response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|h| h.to_str().ok())
            .is_some_and(|h| h.split(';').next() == Some("text/event-stream"))
        {
            read_sse(response, &id)?
        } else {
            read_json(response)?
        };
        if reply["jsonrpc"] != "2.0" || reply["id"] != id {
            return Err("JSON-RPC response ID or version mismatch".into());
        }
        if let Some(error) = reply.get("error") {
            return Err(format!(
                "{method} JSON-RPC error {}",
                error["code"].as_i64().unwrap_or(-32603)
            ));
        }
        reply
            .get("result")
            .filter(|value| value.is_object())
            .cloned()
            .ok_or_else(|| format!("Missing {method} result"))
    }

    fn call_mcp(&mut self, tool: &str, arguments: &Value) -> Result<Value, String> {
        self.headers.insert(
            ACCEPT,
            HeaderValue::from_static("application/json, text/event-stream"),
        );
        let info = self.rpc(
            "initialize",
            json!({
                "protocolVersion":MCP_VERSIONS[0], "capabilities":{},
                "clientInfo":{"name":"jig","version":env!("CARGO_PKG_VERSION")}
            }),
        )?;
        let version = info["protocolVersion"]
            .as_str()
            .filter(|v| MCP_VERSIONS.contains(v))
            .ok_or("Unsupported MCP protocol version")?;
        self.headers.insert(
            "mcp-protocol-version",
            HeaderValue::from_str(version).map_err(|_| "Invalid version")?,
        );
        self.rpc("notifications/initialized", json!({}))?;
        let mut params = json!({});
        let mut seen = HashSet::new();
        loop {
            let page = self.rpc("tools/list", params)?;
            let tools = page["tools"].as_array().ok_or("Missing MCP tool list")?;
            if tools.iter().any(|item| item["name"] == tool) {
                break;
            }
            let cursor = page["nextCursor"]
                .as_str()
                .ok_or("Peer does not offer that tool")?;
            if seen.len() >= 100 || !seen.insert(cursor.to_owned()) {
                return Err("Invalid MCP pagination".into());
            }
            params = json!({"cursor":cursor});
        }
        let reply = self.rpc("tools/call", json!({"name":tool,"arguments":arguments}))?;
        if reply.get("isError").is_some_and(|v| v != false) || !reply["content"].is_array() {
            return Err("MCP tool did not return a successful result".into());
        }
        Ok(reply)
    }
}

fn drain_ack(response: Response) {
    let _ = std::io::copy(&mut response.take(8192), &mut std::io::sink());
}

fn read_json(response: Response) -> Result<Value, String> {
    let mut bytes = Vec::new();
    response
        .take(MAX_REPLY + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "Cannot read peer response")?;
    if bytes.len() as u64 > MAX_REPLY {
        return Err("Peer response exceeds 8 MiB".into());
    }
    serde_json::from_slice(&bytes).map_err(|_| "Invalid peer JSON".into())
}

fn read_sse(response: Response, id: &str) -> Result<Value, String> {
    let mut data = String::new();
    for line in BufReader::new(response.take(MAX_REPLY)).lines() {
        let line = line.map_err(|_| "Failed reading MCP event stream")?;
        if let Some(part) = line.strip_prefix("data:") {
            data.push_str(part.trim_start());
            data.push('\n');
        } else if line.is_empty() && !data.is_empty() {
            if data.trim().is_empty() {
                data.clear();
                continue;
            }
            let event: Value = serde_json::from_str(&data).map_err(|_| "Malformed MCP event")?;
            if event["id"] == id {
                return Ok(event);
            }
            data.clear();
        }
    }
    Err("MCP stream ended before the requested result".into())
}

pub(crate) fn mcp(
    endpoint: &str,
    token: Option<&str>,
    tool: &str,
    arguments: &Value,
) -> Result<Value, String> {
    if tool.trim().is_empty() || !arguments.is_object() {
        return Err("Expected an MCP tool name and argument object".into());
    }
    let mut wire = Wire::new(endpoint, token)?;
    let result = wire.call_mcp(tool, arguments);
    if wire.headers.contains_key("mcp-session-id") {
        // The call may already have taken effect. Never retry it on a close error.
        let _ = wire
            .http
            .delete(wire.url)
            .headers(wire.headers)
            .timeout(Duration::from_secs(3))
            .send()
            .map(drain_ack);
    }
    result
}

pub(crate) fn a2a(endpoint: &str, token: Option<&str>, prompt: &str) -> Result<Value, String> {
    if prompt.trim().is_empty() || prompt.chars().count() > 102400 {
        return Err("Invalid A2A prompt".into());
    }
    let mut wire = Wire::new(endpoint, token)?;
    if wire.url.query().is_some() {
        return Err("Use an A2A base URL without query parameters".into());
    }
    wire.headers
        .insert("a2a-version", HeaderValue::from_static("1.0"));
    wire.headers
        .insert(ACCEPT, HeaderValue::from_static("application/json"));
    let card_url = format!(
        "{}/.well-known/agent-card.json",
        wire.url.as_str().trim_end_matches('/')
    );
    let response = wire
        .http
        .get(card_url)
        .headers(wire.headers.clone())
        .send()
        .map_err(|_| "A2A discovery failed")?;
    if !response.status().is_success() {
        return Err(format!(
            "A2A discovery returned HTTP {}",
            response.status().as_u16()
        ));
    }
    let card = read_json(response)?;
    let endpoint = card["supportedInterfaces"]
        .as_array()
        .ok_or("Missing A2A interfaces")?
        .iter()
        .filter(|item| item["protocolBinding"] == "JSONRPC" && item["protocolVersion"] == "1.0")
        .filter_map(|item| endpoint_url(item["url"].as_str()?).ok())
        .find(|url| url.origin() == wire.url.origin())
        .ok_or("No same-origin A2A 1.0 JSONRPC endpoint")?;
    wire.url = endpoint;
    let result = wire.rpc("SendMessage", json!({
        "message":{"role":"ROLE_USER","messageId":Uuid::new_v4().to_string(),"parts":[{"text":prompt}]}
    }))?;
    let message = &result["message"];
    if message["role"] != "ROLE_AGENT"
        || !message["parts"].as_array().is_some_and(|parts| {
            parts
                .iter()
                .any(|p| p["text"].as_str().is_some_and(|s| !s.trim().is_empty()))
        })
    {
        return Err("Expected a completed A2A agent text reply".into());
    }
    Ok(result)
}
