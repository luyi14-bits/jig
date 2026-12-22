// SPDX-License-Identifier: LicenseRef-MITNC-1.0
import React, { useCallback, useEffect, useRef, useState } from "react";
import { Channel, invoke } from "@tauri-apps/api/core";

interface Agent { name: string; display_name: string; description: string; model: string }
interface Address { name: string; origin: string }
type Mode = "offline" | "session" | "saved";
interface Preferences { has_saved_key: boolean; mcp_servers: Address[] }
interface Desktop extends Preferences { key_mode: Mode; agents: Agent[]; pending: Record<string, string> }
interface Step { node: string; idx: number; total: number; session_id: string }
interface McpTool { name: string; description: string; inputSchema: object }
interface RunResult {
  status: "completed" | "failed" | "pending" | "mock" | "rejected";
  summary: string; session_id: string; completed_steps: string[];
  pending: Record<string, string>;
}

const modes = { offline: "离线演示", session: "本次密钥", saved: "旧配置密钥" };
const outcomes = { completed: "已完成", failed: "执行失败", pending: "待审批", mock: "离线演示", rejected: "已拒绝" };
const stages = { "pm-analysis": "需求", "spec-breakdown": "规格", coding: "编码", acceptance: "验收" };
const stageLabel = (node: string) => stages[node as keyof typeof stages] ?? node;
const inputStyle: React.CSSProperties = {
  width: "100%", padding: "10px 14px", margin: "8px 0",
  background: "#3c3c3c", border: "1px solid #666", color: "#eee", borderRadius: 6,
};
const buttonStyle: React.CSSProperties = {
  padding: "8px 14px", background: "#0078d4", color: "#fff", margin: "6px 8px 6px 0",
  border: "none", borderRadius: 6, cursor: "pointer", fontSize: 13,
};

function AgentList({ agents }: { agents: Agent[] }) {
  return <div style={styles.agentList}>
    {agents.map(agent => (
      <div key={agent.name} style={styles.agentCard}>
        <div style={styles.agentInfo}>
          <div title={agent.name} style={styles.agentName}>{agent.display_name || agent.name}</div>
          <div title={agent.description} style={styles.agentDesc}>{agent.description}</div>
        </div>
        <span style={{ ...styles.agentModel, background: agent.model === "pro" ? "#1a3a5c" : "#2d4a2d" }}>
          {agent.model}
        </span>
      </div>
    ))}
  </div>;
}

function McpEndpoint({ server, disabled, execute, remove }: {
  server: Address; disabled: boolean; remove: () => void;
  execute: (label: string, action: () => Promise<string>) => Promise<void>;
}) {
  const token = useRef<HTMLInputElement>(null);
  const [tools, setTools] = useState<McpTool[]>([]);
  const [tool, setTool] = useState("");
  const [args, setArgs] = useState("{}");
  const [output, setOutput] = useState("");
  const request = (call: boolean) => execute(call ? "正在调用工具…" : "正在连接 MCP…", async () => {
    const auth = { ...server, token: token.current?.value.trim() || null };
    setOutput("");
    if (!call) {
      setTools([]); setTool(""); setArgs("{}");
      const response = await invoke<{ tools: McpTool[]; protocol: string }>("mcp_request", auth);
      setTools(response.tools);
      return "连接成功 · " + response.protocol + " · " + response.tools.length + " 个工具";
    }
    let parameters;
    try { parameters = JSON.parse(args); } catch { throw new Error("请输入有效的 JSON 参数。"); }
    if (!parameters || Array.isArray(parameters) || typeof parameters !== "object") {
      throw new Error("工具参数必须是 JSON 对象。");
    }
    const result = await invoke<{ status: string; content: string }>("mcp_request",
      { ...auth, tool, arguments: parameters });
    setOutput(result.content);
    return "工具状态 · " + result.status;
  });
  return <div style={{ margin: "12px 0", padding: 12, background: "#2b2b2b" }}>
    <strong>{server.name}</strong> · {server.origin || "旧配置，地址已隐藏"}
    <button style={buttonStyle} disabled={disabled} onClick={remove}>移除</button>
    {server.origin && <>
      <input type="password" autoComplete="off" ref={token} style={inputStyle} disabled={disabled}
        aria-label={server.name + " 的 MCP 访问令牌"} placeholder="独立访问令牌，本机免认证服务可留空" />
      <button style={buttonStyle} disabled={disabled} onClick={() => request(false)}>检查连接并获取工具</button>
      {tools.length > 0 && <>
        <select style={inputStyle} disabled={disabled} value={tool} aria-label="选择 MCP 工具"
          onChange={e => { setTool(e.target.value); setArgs("{}"); setOutput(""); }}>
          <option value="">选择要调用的工具</option>
          {tools.map(item => <option key={item.name} value={item.name}>{item.name}</option>)}
        </select>
        {tool && <>
          <div>{tools.find(item => item.name === tool)?.description}</div>
          <details><summary>参数格式</summary>
            <pre style={styles.message}>{JSON.stringify(tools.find(item => item.name === tool)?.inputSchema, null, 2)}</pre>
          </details>
          <textarea style={inputStyle} value={args} disabled={disabled} aria-label="JSON 工具参数"
            onChange={e => setArgs(e.target.value)} rows={4} />
          <button style={buttonStyle} disabled={disabled} onClick={() => request(true)}>调用所选工具</button>
        </>}
      </>}
      {output && <pre style={styles.message}>{output}</pre>}
    </>}
  </div>;
}

const App: React.FC = () => {
  const [desktop, setDesktop] = useState<Desktop | null>(null);
  const [input, setInput] = useState("");
  const [messages, setMessages] = useState<string[]>([]);
  const [settings, setSettings] = useState(false);
  const [tab, setTab] = useState<"api" | "mcp" | "skills">("api");
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [confirmClear, setConfirmClear] = useState(false);
  const [status, setStatus] = useState("正在连接本地 Python 引擎…");
  const [busy, setBusy] = useState(false);
  const [approvalSteps, setApprovalSteps] = useState<string[]>([]);
  const [progress, setProgress] = useState<string[]>([]);
  const [running, setRunning] = useState(false);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const pending = useRef(false);
  const password = useRef<HTMLInputElement>(null);

  const execute = useCallback(async (label: string, action: () => Promise<string>) => {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setStatus(label);
    try {
      setStatus(await action());
    } catch (error) {
      setStatus("操作失败 · " + String(error));
    } finally {
      setBusy(false);
      pending.current = false;
    }
  }, []);

  const load = useCallback(() => execute("正在连接本地 Python 引擎…", async () => {
    const data = await invoke<Desktop>("list_skills");
    if (!Array.isArray(data.agents) || !(data.key_mode in modes)) {
      throw new Error("请检查桌面端和 Python 包的版本。");
    }
    setDesktop(data);
    return data.agents.length ? "已加载 " + data.agents.length + " 个技能" : "未找到技能，请检查 JIG_SKILLS_DIR。";
  }), [execute]);

  useEffect(() => { void load(); }, [load]);

  const setMode = (mode: Mode) => execute("正在更新模式…", async () => {
    const value = mode === "session" ? password.current?.value.trim() : undefined;
    if (password.current) password.current.value = "";
    if (mode === "session" && !value) throw new Error("请输入密钥。");
    const key_mode = await invoke<Mode>("set_key_mode", { mode, value });
    setDesktop(previous => previous && { ...previous, key_mode });
    setConfirmClear(false);
    return "当前模式 · " + modes[key_mode];
  });

  const clearSavedKey = () => execute("正在清除旧密钥…", async () => {
    const data = await invoke<Preferences & { key_mode: Mode }>("clear_saved_key");
    setDesktop(previous => previous && { ...previous, ...data });
    setConfirmClear(false);
    return "旧配置中的明文密钥已清除。";
  });

  const editAddress = (remove?: string) => execute("正在更新本地地址簿…", async () => {
    const data = remove
      ? await invoke<Preferences>("remove_mcp_server", { name: remove })
      : await invoke<Preferences>("add_mcp_server", { name, url });
    setDesktop(previous => previous && { ...previous, ...data });
    if (!remove) { setName(""); setUrl(""); }
    return remove ? "地址已移除。" : "地址已保存到本地，尚未连接。";
  });

  const run = (sid?: string, approve = true) => {
    if (!sid && (!desktop?.agents.length || !input.trim())) return;
    const prompt = input;
    void execute("正在运行…", async () => {
      setRunning(true);
      if (!sid) {
        setInput("");
        setProgress([]);
        setMessages(previous => [...previous, "> " + prompt]);
      }
      try {
        const onProgress = new Channel<Step>();
        onProgress.onmessage = event => {
          setProgress(previous => [...previous, stageLabel(event.node)]);
          setStatus("步骤 " + (event.idx + 1) + "/" + event.total + " · " + stageLabel(event.node));
        };
        const result = sid
          ? await invoke<RunResult>("decide_pending", {
              sessionId: sid, approve, answer: approve ? answers[sid]?.trim() || null : null,
            })
          : await invoke<RunResult>("run_pipeline", { prompt, approvalSteps, onProgress });
        if (!(result.status in outcomes) || !result.summary) throw new Error("引擎响应不完整。");
        setDesktop(previous => previous && { ...previous, pending: result.pending });
        setProgress(result.completed_steps.map(stageLabel));
        if (sid) setAnswers(previous => ({ ...previous, [sid]: "" }));
        const outcome = outcomes[result.status];
        setMessages(previous => [...previous, "[" + outcome + "] " + result.summary]);
        return [outcome, result.completed_steps.join(" → "), result.session_id].filter(Boolean).join(" · ");
      } catch (error) {
        setMessages(previous => [...previous, "[未取得结果] " + String(error)]);
        throw error;
      } finally {
        setRunning(false);
      }
    });
  };

  const controlsDisabled = busy || !desktop;
  return <div style={styles.container}>
    <header style={styles.titleBar}>
      <span style={styles.title}>Jig</span>
      <span style={styles.subtitle}>{settings ? "设置" : "多智能体管道"}</span>
      <span style={styles.agentsBadge}>{desktop ? modes[desktop.key_mode] : "引擎未连接"}</span>
      <button disabled={busy} style={buttonStyle} onClick={load}>刷新技能</button>
      <button disabled={controlsDisabled} style={buttonStyle}
        onClick={() => { setSettings(!settings); setConfirmClear(false); }}>
        {settings ? "返回" : "设置"}
      </button>
    </header>
    {settings && desktop ? <>
      <div style={{ padding: "8px 20px" }}>
        {(["api", "mcp", "skills"] as const).map(t => (
          <button key={t} disabled={busy} onClick={() => { setTab(t); setConfirmClear(false); }}
            style={{ ...buttonStyle, background: tab === t ? "#0078d4" : "#404040" }}>
            {t === "api" ? "DeepSeek 密钥" : t === "mcp" ? "MCP 工具" : "技能"}
          </button>
        ))}
      </div>
      <div style={{ flex: 1, padding: 20, overflow: "auto", lineHeight: 1.8 }}>
        {tab === "api" && <>
          <p>启动时默认离线。启用密钥后，发送请求会调用 DeepSeek 官方接口，可能产生费用。</p>
          <p>新密钥仅用于本次桌面进程，切回离线或退出应用即清除。</p>
          <input style={inputStyle} ref={password} type="password" autoComplete="off" maxLength={4096}
            aria-label="本次使用的 DeepSeek 密钥" placeholder="输入本次使用的密钥" disabled={busy} />
          <button style={buttonStyle} disabled={busy} onClick={() => setMode("session")}>本次使用</button>
          <button style={buttonStyle} disabled={busy} onClick={() => setMode("offline")}>切回离线</button>
          {desktop.has_saved_key && <>
            <p>旧配置 ~/.tree-sop/config.json 含明文密钥。只有主动选择后才会使用。</p>
            <button style={buttonStyle} disabled={busy} onClick={() => setMode("saved")}>本次启用旧密钥</button>
            <button style={buttonStyle} disabled={busy}
              onClick={() => confirmClear ? clearSavedKey() : setConfirmClear(true)}>
              {confirmClear ? "确认从本地文件永久清除" : "清除旧密钥"}
            </button>
            {confirmClear && <button style={buttonStyle} onClick={() => setConfirmClear(false)}>取消</button>}
          </>}
        </>}
        {tab === "mcp" && <>
          <p>保存地址不会自动连接。点击检查或调用时才会请求对应服务。请确认工具权限和费用。</p>
          {desktop.mcp_servers.map((server, index) => (
            <McpEndpoint key={server.name + server.origin + index} server={server} disabled={busy}
              execute={execute} remove={() => editAddress(server.name)} />
          ))}
          <input style={inputStyle} value={name} onChange={e => setName(e.target.value)} placeholder="服务名称" maxLength={100} />
          <input style={inputStyle} value={url} onChange={e => setUrl(e.target.value)} placeholder="https://example.com/mcp" maxLength={2048} />
          <button style={buttonStyle} disabled={busy || !name.trim() || !url.trim()} onClick={() => editAddress()}>保存地址</button>
        </>}
        {tab === "skills" && <AgentList agents={desktop.agents} />}
      </div>
    </> : <main style={styles.main}>
      <aside style={styles.sidebar}>
        <div style={styles.sidebarHeader}>技能 · {desktop?.agents.length ?? 0}</div>
        <AgentList agents={desktop?.agents ?? []} />
      </aside>
      <div style={styles.center}>
        <div style={styles.chatArea} role="log">
          {!messages.length && desktop && <p>每次发送独立运行一次管道。当前模式为{modes[desktop.key_mode]}。</p>}
          {messages.map((message, index) => <div key={index} style={styles.message}>{message}</div>)}
        </div>
        <div style={{ padding: "6px 14px", fontSize: 13, overflow: "auto", maxHeight: "42vh" }}>
          {!!progress.length && <div aria-live="polite">已执行 · {progress.join(" → ")}</div>}
          {Object.entries(desktop?.pending ?? {}).map(([sid, node]) => (
            <div style={{ padding: 10, background: "#303139", margin: "8px 0" }} key={sid}>
              <strong>待审批 · {stageLabel(node)}</strong> · {sid}
              <input style={inputStyle} value={answers[sid] || ""} disabled={busy}
                onChange={e => setAnswers({ ...answers, [sid]: e.target.value })}
                placeholder="仅在节点故障需要人工接管时填写替代结果" />
              <button disabled={busy} style={buttonStyle} onClick={() => run(sid)}>批准并继续</button>
              <button disabled={busy} style={{ ...buttonStyle, background: "#874043" }} onClick={() => run(sid, false)}>拒绝并停止</button>
            </div>
          ))}
          <span>下次执行前审批</span>
          {Object.entries(stages).map(([node, label]) => (
            <label key={node} style={{ marginLeft: 12 }}>
              <input type="checkbox" disabled={busy} checked={approvalSteps.includes(node)}
                onChange={e => setApprovalSteps(e.target.checked
                  ? [...approvalSteps, node] : approvalSteps.filter(step => step !== node))} /> {label}
            </label>
          ))}
        </div>
        <div style={styles.inputBar}>
          <input style={styles.input} value={input} maxLength={102400} disabled={!desktop?.agents.length}
            onChange={e => setInput(e.target.value)} placeholder="输入本次任务"
            onKeyDown={e => { if (e.key === "Enter" && !e.nativeEvent.isComposing && !e.repeat) run(); }} />
          {running
            ? <button style={styles.sendBtn} onClick={() => invoke<void>("stop_task").catch(e => setStatus(String(e)))}>停止执行</button>
            : <button style={styles.sendBtn} onClick={() => run()} disabled={busy || !desktop?.agents.length || !input.trim()}>发送</button>}
        </div>
      </div>
    </main>}
    <div role="status" style={styles.status}>{status}</div>
  </div>;
};

const styles: Record<string, React.CSSProperties> = {
  container: { display: "flex", flexDirection: "column", height: "100vh", background: "#1e1e1e", color: "#ccc", fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif", fontSize: 13 },
  titleBar: { display: "flex", alignItems: "center", gap: 10, padding: "8px 14px", background: "#2d2d2d", borderBottom: "1px solid #3c3c3c", userSelect: "none" },
  title: { fontSize: 14, fontWeight: 600, color: "#fff" },
  subtitle: { fontSize: 11, color: "#aaa" },
  agentsBadge: { marginLeft: "auto", fontSize: 11, background: "#3c3c3c", padding: "2px 8px", borderRadius: 10, display: "flex", alignItems: "center", gap: 6 },
  main: { display: "flex", flex: 1, overflow: "hidden" },
  sidebar: { width: 240, background: "#252526", borderRight: "1px solid #3c3c3c", display: "flex", flexDirection: "column", flexShrink: 0 },
  sidebarHeader: { padding: "10px 14px", fontSize: 10, fontWeight: 600, textTransform: "uppercase", color: "#888", borderBottom: "1px solid #3c3c3c", letterSpacing: 1 },
  agentList: { overflow: "auto", flex: 1 },
  agentCard: { display: "flex", alignItems: "center", gap: 8, padding: "7px 12px", borderBottom: "1px solid #2a2a2a" },
  agentInfo: { flex: 1, minWidth: 0 },
  agentName: { fontSize: 12, fontWeight: 500, color: "#4fc1ff" },
  agentDesc: { fontSize: 10, color: "#aaa", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" },
  agentModel: { fontSize: 9, padding: "1px 6px", borderRadius: 8, color: "#ccc", flexShrink: 0 },
  center: { flex: 1, display: "flex", flexDirection: "column", minWidth: 0 },
  chatArea: { flex: 1, padding: 14, overflow: "auto", fontSize: 13, lineHeight: 1.5 },
  message: { marginBottom: 6, whiteSpace: "pre-wrap", overflowWrap: "anywhere" },
  status: { minHeight: 38, padding: 10, background: "#1a1a1a", fontFamily: "monospace", fontSize: 11, overflow: "auto" },
  inputBar: { display: "flex", padding: 8, gap: 8, background: "#2d2d2d", borderTop: "1px solid #3c3c3c" },
  input: { flex: 1, padding: "8px 12px", background: "#3c3c3c", border: "1px solid #555", color: "#ccc", borderRadius: 4, fontSize: 13 },
  sendBtn: { padding: "8px 18px", background: "#0078d4", color: "#fff", border: "none", borderRadius: 4, cursor: "pointer", fontSize: 13, fontWeight: 600 },
};

export default App;
