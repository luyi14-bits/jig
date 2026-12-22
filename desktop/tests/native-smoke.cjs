// SPDX-License-Identifier: LicenseRef-MITNC-1.0
// Run against a release executable with WebView2. Never reuse a user's profile or provider keys.
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const assert = require("node:assert/strict");

const exe = path.resolve(process.argv[2] || "src-tauri/target/release/tree-sop-desktop.exe");
const python = path.resolve(process.env.JIG_PYTHON || "../.venv/Scripts/python.exe");
assert(fs.existsSync(exe) && fs.existsSync(python), "Set JIG_PYTHON and provide the built executable path");
const home = fs.mkdtempSync(path.join(os.tmpdir(), "jig-desktop-test-"));
const output = process.env.JIG_SMOKE_OUTPUT && path.resolve(process.env.JIG_SMOKE_OUTPUT);
if (output) fs.mkdirSync(output, { recursive: true });
const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
  /^(SYSTEMROOT|WINDIR|PATH|PATHEXT|COMSPEC|TEMP|TMP|SYSTEMDRIVE|PROGRAMFILES.*|PROGRAMW6432|PROCESSOR_ARCHITECTURE)$/i.test(key)));
Object.assign(env, {
  USERPROFILE: home, HOME: home, APPDATA: home, LOCALAPPDATA: home, DEEPSEEK_API_KEY: "",
  JIG_PYTHON: python, JIG_DESKTOP_DATA_DIR: path.join(home, "workspace"),
  JIG_SKILLS_DIR: path.resolve(__dirname, "../../skills"),
  WEBVIEW2_USER_DATA_FOLDER: path.join(home, "webview2"),
});

let calls = 0;
const local = http.createServer(async (request, response) => {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const { method, id, params } = JSON.parse(Buffer.concat(chunks));
  let result;
  if (method === "initialize") {
    result = { protocolVersion: params.protocolVersion, capabilities: { tools: {} },
      serverInfo: { name: "desktop-offline-test", version: "1" } };
  } else if (method === "notifications/initialized") {
    response.writeHead(202); response.end(); return;
  } else if (method === "tools/list") {
    result = { tools: [{ name: "echo", description: "Local fixture", inputSchema: { type: "object" } }] };
  } else if (method === "tools/call") {
    calls++;
    assert.equal(params.name, "echo");
    assert.equal(params.arguments.text, "hello");
    assert.equal(request.headers.authorization, undefined);
    result = { content: [{ type: "text", text: "local echo: " + params.arguments.text }], isError: false };
  } else { response.writeHead(400); response.end(); return; }
  response.writeHead(200, { "Content-Type": "application/json" });
  response.end(JSON.stringify({ jsonrpc: "2.0", id, result }));
});

async function check(phase) {
  const instance = spawn(exe, [], { cwd: home, env, windowsHide: true, stdio: "ignore" });
  try {
    const probe = spawn("pwsh.exe", ["-NoProfile", "-NonInteractive", "-File",
      path.join(__dirname, "native-ui.ps1"), "-NativeId", String(instance.pid), "-Phase", String(phase),
      "-Port", String(local.address().port), "-Evidence", output || ""],
      { cwd: home, windowsHide: true, stdio: "inherit" });
    const [code] = await once(probe, "exit");
    assert.equal(code, 0, "Native UI phase " + phase + " failed");
  } finally {
    if (instance.exitCode === null) {
      const stopped = once(instance, "exit");
      instance.kill();
      await stopped;
    }
  }
}

async function run() {
  local.listen(0, "127.0.0.1");
  await once(local, "listening");
  await check(1);
  await check(2);
  assert.equal(calls, 1);
  console.log("Native smoke passed");
}
run().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
}).finally(() => {
  local.closeAllConnections();
  local.close();
  fs.rmSync(home, { recursive: true, force: true, maxRetries: 12, retryDelay: 250 });
});
