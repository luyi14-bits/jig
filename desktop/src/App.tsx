// SPDX-License-Identifier: LicenseRef-MITNC-1.0
import { useCallback, useEffect, useRef, useState } from "react";
import { Channel, invoke } from "@tauri-apps/api/core";
import { Icon, Mark } from "./Icons";
import { explain, roleLabel, stepLabel, states, steps, type Action, type Audit, type Check,
  type Outcome, type Pending, type Run, type Snapshot } from "./types";
import "./app.css";

const pages = {
  inspect: ["执行前检查", "shield", "在代理调用工具之前，检查角色权限和请求参数。"],
  inbox: ["待审批", "inbox", "核对原始动作。批准后将执行该动作，拒绝则停止。"],
  flow: ["工作流", "flow", "按步骤运行任务，指定需要人工确认的节点。"],
  audit: ["审计记录", "book", "查看防火墙最近记录的 100 个事件。"],
  roles: ["角色权限", "roles", "查看原生引擎提供的角色与工具。每次请求仍需经过策略检查。"],
  settings: ["模型连接", "settings", "默认使用离线模式。连接模型后，工作流可能产生费用。"],
} as const;
type Page = keyof typeof pages;
const tools = {
  List: ["列目录", "list"], Read: ["读取", "file"], Write: ["写入", "edit"], Bash: ["命令", "terminal"],
} as const;
type Tool = keyof typeof tools;
function Status({ value }: { value: string }) {
  return <span className={"status " + value}>{states[value] || value}</span>;
}
function Data({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === "") return null;
  return <pre>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</pre>;
}
// Make invisible direction controls visible in data presented for authorization.
function reviewText(value: string) {
  return value.replace(/[\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g,
    char => "\\u" + char.charCodeAt(0).toString(16).padStart(4, "0"));
}
function Operation({ item, workspace }: { item: Pending; workspace: string }) {
  const target = item.destination || item.args.path;
  return <div className="operation">
    <dl>
      <dt>发起角色</dt><dd>{roleLabel(item.role)} · <code>{item.role}</code></dd>
      <dt>工具</dt><dd><code>{item.tool}</code></dd>
      {!item.destination && <><dt>工作区</dt><dd><code>{workspace}</code></dd></>}
      <dt>目标</dt><dd><code>{target ? reviewText(target) : "无法确认"}</code></dd>
      <dt>审批编号</dt><dd><code>{item.id}</code></dd>
    </dl>
    <h3>原始参数</h3>
    <pre dir="ltr">{reviewText(JSON.stringify(item.args, null, 2))}</pre>
  </div>;
}
function reviewable(item: Pending) {
  return !!(item.id && item.role && item.tool && (item.destination || item.args.path));
}
function EventTable({ rows }: { rows: Audit[] }) {
  if (!rows.length) return <p className="empty">暂无审计记录。提交动作后，可在这里追踪处理结果。</p>;
  return <div className="events"><table><thead><tr>
    <th>时间</th><th>角色</th><th>工具</th><th>结果</th><th>原因</th>
  </tr></thead><tbody>{rows.map((event, index) =>
    <tr key={event.id + "/" + index}>
      <td title={event.id}>{new Date(event.timestamp * 1000).toLocaleString("zh-CN", { hour12: false })}</td>
      <td>{roleLabel(event.role)}</td><td><code>{event.tool}</code></td>
      <td><Status value={event.status} /></td><td title={event.reason}>{explain(event.reason || "—")}</td>
    </tr>)}</tbody></table></div>;
}
function Decision({ value, preview = false }: { value: Outcome | Run; preview?: boolean }) {
  const message = "reason" in value ? value.reason : value.summary;
  return <div className="response" aria-live="polite">
    {preview && value.status === "pending" ? <span className="status pending">需审批</span> : <Status value={value.status} />}
    <p title={message}>{explain(message)}</p>
    {"session_id" in value && <small>任务 {value.session_id}</small>}
    <Data value={value.output} />
  </div>;
}

export default function App() {
  const [page, setPage] = useState<Page>("inspect");
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const lock = useRef(false);
  const [role, setRole] = useState("");
  const [tool, setTool] = useState<Tool>("List");
  const [target, setTarget] = useState(".");
  const [content, setContent] = useState("");
  const [check, setCheck] = useState<Check | null>(null);
  const [submitted, setSubmitted] = useState(false);
  const [review, setReview] = useState<Outcome | Run | null>(null);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [prompt, setPrompt] = useState("");
  const [gates, setGates] = useState<string[]>([]);
  const [progress, setProgress] = useState<string[]>([]);
  const [run, setRun] = useState<Run | null>(null);
  const [model, setModel] = useState("");
  const password = useRef<HTMLInputElement>(null);

  const reload = useCallback(async () => {
    const data = await invoke<Snapshot>("snapshot");
    setSnapshot(data);
    setModel(data.model);
    setRole(previous => data.roles.some(item => item.name === previous) ? previous :
      data.roles.find(item => item.name === "Luyi14-coding-ethics")?.name || data.roles[0]?.name || "");
  }, []);
  const perform = useCallback(async (label: string, work: () => Promise<void>) => {
    if (lock.current) return;
    lock.current = true;
    setBusy(label); setError("");
    try { await work(); }
    catch (e) { setError(String(e)); }
    finally { lock.current = false; setBusy(""); }
  }, []);
  useEffect(() => { void perform("正在读取本地策略…", reload); }, [perform, reload]);
  const pending = (snapshot?.pending.length ?? 0) + (snapshot?.workflows.length ?? 0);
  const current = snapshot?.roles.find(item => item.name === role);
  const navigate = (next: Page) => { setError(""); setPage(next); };
  const invalidate = () => { setCheck(null); setSubmitted(false); setError(""); };
  const action: Action = { role, tool, args: tool === "Bash" ? { command: target } :
    tool === "Write" ? { path: target, content } : { path: target } };
  const preview = () => perform("正在判定…", async () => {
    invalidate();
    const result = await invoke<Check>("inspect_action", { action });
    setCheck(result);
  });
  const execute = () => perform("正在提交动作…", async () => {
    if (!check?.ticket) return;
    const ticket = check.ticket;
    setCheck(null);
    const outcome = await invoke<Outcome>("execute_preview", { ticket });
    setCheck({ ticket: null, outcome }); setSubmitted(true);
    await reload();
  });
  const decide = (approve: boolean, id: string, flow?: Run) => perform("正在处理审批…", async () => {
    setReview(null);
    if (flow) {
      const result = await invoke<Run>("decide_flow", {
        session: id, reviewId: flow.review_id, approve,
        answer: approve && flow.takeover ? answers[id]?.trim() || null : null,
      });
      setReview(result); setRun(result); setProgress(result.completed_steps);
      setAnswers(old => ({ ...old, [id]: "" }));
    } else {
      const outcome = await invoke<Outcome>("decide_tool", { id, approve });
      setReview(outcome);
      if (check?.outcome.id === id) setCheck({ ticket: null, outcome });
    }
    await reload();
  });
  const workflow = () => perform("工作流运行中…", async () => {
    setRun(null); setProgress([]);
    const onStep = new Channel<string>();
    onStep.onmessage = step => setProgress(old => [...old, step]);
    const result = await invoke<Run>("run_workflow", { prompt, steps: gates, onStep });
    setRun(result); setProgress(result.completed_steps);
    await reload();
  });
  const configure = (live: boolean) => perform("正在更新连接…", async () => {
    const key = live ? password.current?.value.trim() : null;
    if (password.current) password.current.value = "";
    if (live && !key) throw new Error("请输入本次使用的密钥。");
    await invoke("configure_model", { key, model: live ? model : snapshot?.model });
    await reload();
  });
  const nav = (key: Page) => <button key={key} aria-current={page === key ? "page" : undefined}
    disabled={!!busy} onClick={() => navigate(key)}>
    <Icon name={pages[key][1]} />{pages[key][0]}{key === "inbox" && pending > 0 && <b>{pending}</b>}
  </button>;
  const decisionButtons = (id: string, flow?: Run, missing = false) => <div className="buttons">
    <button className="primary" disabled={!!busy || missing || (!!flow && !flow.review_id) || (!!flow?.takeover && !answers[id]?.trim())} onClick={() => decide(true, id, flow)}>
      <Icon name="tick" />{flow ? "批准并继续" : "批准并执行"}</button>
    <button className="danger" disabled={!!busy || (!!flow && !flow.review_id)} onClick={() => decide(false, id, flow)}>
      <Icon name="cross" />拒绝</button></div>;
  const title = pages[page];

  return <div className="shell">
    <aside>
      <div className="brand"><Mark /><div><b>Jig</b> Firewall</div></div>
      <div className="motto">Intercept before they act.</div>
      <nav>{(["inspect", "inbox", "flow", "audit", "roles"] as Page[]).map(nav)}</nav>
      <footer>
        {nav("settings")}
        <div className="connection"><span className={snapshot?.live ? "live" : ""} />
          {!snapshot ? "加载中" : snapshot.live ? snapshot.model : "离线模式"}</div>
        {snapshot && <small>Rust · {snapshot.version}</small>}
      </footer>
    </aside>
    <main>
      <header><div><h1>{title[0]}</h1><p>{title[2]}</p></div>
        <button disabled={!!busy} onClick={() => perform("正在更新…", reload)}>
          <Icon name="refresh" size={16} />刷新</button>
      </header>
      {busy && <div role="status" className="notice">{busy}</div>}
      {error && <div role="alert">{error}</div>}
      {snapshot && <>
        {page === "inspect" && <>
          <div className="columns">
            <form className="panel" onSubmit={e => { e.preventDefault(); void preview(); }}>
              <h2>请求内容</h2>
              <fieldset disabled={!!busy}>
                <label>发起角色
                  <select value={role} onChange={e => { setRole(e.target.value); invalidate(); }}>
                    {snapshot.roles.map(item => <option key={item.name} value={item.name}>
                      {roleLabel(item.name)} · {item.name}</option>)}
                  </select>
                </label>
                <div className="field">工具动作</div>
                <div className="choices">{(Object.keys(tools) as Tool[]).map(key => (
                  <button type="button" key={key} aria-pressed={tool === key} onClick={() => {
                    if (tool !== key) { setTool(key); setTarget(key === "List" ? "." : ""); setContent(""); invalidate(); }
                  }}>
                    <Icon name={tools[key][1]} size={16} />{tools[key][0]}
                  </button>
                ))}</div>
                <label>{tool === "Bash" ? "待检查的命令" : "工作区相对路径"}
                  <input value={target} maxLength={4096} required autoComplete="off" spellCheck={false}
                    onChange={e => { setTarget(e.target.value); invalidate(); }}
                    placeholder={tool === "Bash" ? "只检查策略，不启动终端" : "例如 notes.txt"} />
                </label>
                {tool === "Write" && <label>写入内容
                  <textarea value={content} maxLength={65536} rows={4} required
                    onChange={e => { setContent(e.target.value); invalidate(); }} />
                </label>}
                <button className="primary wide" disabled={!current || !target.trim() || (tool === "Write" && !content)}>
                  <Icon name="shield" />检查请求
                </button>
              </fieldset>
            </form>
            <section className="panel verdict">
              <h2>策略判定</h2>
              {check ? <>
                <Decision value={check.outcome} preview={!submitted} />
                {check.ticket !== null && <div className="decision-action">
                  <p>{check.outcome.status === "pending"
                    ? "本次检查没有执行动作。提交后，须经人工批准才会执行。"
                    : "本次检查没有执行动作。确认执行时，防火墙会再次核验。"}</p>
                  <button className="primary" disabled={!!busy} onClick={execute}>
                    {check.outcome.status === "pending" ? "提交审批" : "确认执行"}<Icon name="arrow" /></button>
                </div>}
                {submitted && check.outcome.status === "pending" &&
                  <button disabled={!!busy} onClick={() => navigate("inbox")}>查看待审批动作<Icon name="arrow" /></button>}
              </> : <div className="waiting">
                <svg aria-hidden="true" viewBox="0 0 200 108">
                  <g fill="none" stroke="currentColor" strokeWidth="1.5">
                    <path d="M7 54h60m65 0h60" strokeDasharray="4 5" />
                    <circle cx="24" cy="54" r="5" /><circle cx="176" cy="54" r="5" />
                    <path d="M55 48l6 6-6 6m87-12 6 6-6 6M100 9l37 14v28c0 22-19 39-37 48-18-9-37-26-37-48V23Z" />
                  </g>
                  <g fill="currentColor"><path d="M80 34h18v8H80zm22 0h18v8h-18zM80 46h9v8h-9zm13 0h27v8H93zM82 58h18v8H87zm22 0h14l-8 8h-6z" /></g>
                </svg>
                <h3>等待检查</h3>
                <p>检查后可查看判定原因，再决定是否执行或提交审批。</p>
              </div>}
            </section>
          </div>
          <div className="workspace"><Icon name="folder" size={16} />工作区<code>{snapshot.workspace}</code></div>
          <section className="panel history"><div className="row"><h2>最近事件</h2>
            <button className="text" onClick={() => navigate("audit")}>全部记录<Icon name="arrow" size={15} /></button></div>
            <EventTable rows={snapshot.audit.slice(0, 4)} /></section>
        </>}
        {page === "inbox" && <>
          {review && <section className="panel"><h2>处理结果</h2><Decision value={review} /></section>}
          {!pending && <section className="panel empty">当前没有待审批请求。</section>}
          <p>工作流只显示与当前模式和模型相符的待办。恢复在线任务前，请重新启用原模型。</p>
          {snapshot.pending.map(item => <section className="panel" key={item.id}>
            <h2>工具审批 · {item.tool}</h2>
            <Operation item={item} workspace={snapshot.workspace} />
            {decisionButtons(item.id, undefined, !reviewable(item))}
          </section>)}
          {snapshot.workflows.map(({ run: flow, action, review_prompt, review_role }) => <section className="panel" key={flow.session_id}>
            <h2>{flow.takeover ? "人工接管" : "工作流审批"} · {stepLabel(flow.pending_step)}</h2>
            <small>{flow.session_id}</small><p title={flow.summary}>{explain(flow.summary)}</p>
            <dl>
              {review_role && <><dt>阶段角色</dt><dd>{roleLabel(review_role)} · <code>{review_role}</code></dd></>}
              <dt>执行方式</dt><dd>{snapshot.live ? <code>{snapshot.model} · {snapshot.endpoint}</code> : "离线演示"}</dd>
            </dl>
            {review_prompt && <><h3>原始任务摘要</h3><Data value={reviewText(review_prompt)} /></>}
            {action && <Operation item={action} workspace={snapshot.workspace} />}
            {flow.pending_id && !action && <p role="alert">无法核对原始工具参数，已暂停批准。请刷新列表。</p>}
            {flow.takeover && <label>人工替代结果<textarea rows={3} maxLength={65536}
              value={answers[flow.session_id] ?? ""} disabled={!!busy}
              onChange={e => setAnswers({ ...answers, [flow.session_id]: e.target.value })} /></label>}
            {(!flow.review_id || !review_role) && <p role="alert">无法核对当前审批节点，请刷新列表。</p>}
            {decisionButtons(flow.session_id, flow, !review_role || (!!flow.pending_id && (!action || !reviewable(action))))}
          </section>)}
        </>}
        {page === "flow" && <div className="columns">
          <form className="panel" onSubmit={e => { e.preventDefault(); void workflow(); }}>
            <h2>{snapshot.live ? "运行模型工作流" : "离线演示"}</h2>
            <p>{snapshot.live ? "使用 " + snapshot.model + "，工具仍需通过防火墙。" : "离线运行流程和审批，不调用模型。可在模型连接中启用在线执行。"}</p>
            <fieldset disabled={!!busy}>
              <label>任务描述<textarea rows={6} maxLength={65536} required value={prompt}
                placeholder="描述任务、约束和需要交付的结果" onChange={e => setPrompt(e.target.value)} /></label>
              <div className="field">在这些步骤前暂停审批</div>
              <div className="gates">{Object.entries(steps).map(([key, label]) =>
                <label key={key}><input type="checkbox" checked={gates.includes(key)} onChange={e =>
                  setGates(e.target.checked ? [...gates, key] : gates.filter(s => s !== key))} />{label}</label>)}</div>
              <button className="primary wide" disabled={!prompt.trim()}>{snapshot.live ? "运行工作流" : "运行离线演示"}<Icon name="arrow" /></button>
            </fieldset>
          </form>
          <section className="panel"><h2>任务进度</h2>
            <ol>{Object.entries(steps).map(([key, label]) => <li key={key} className={progress.includes(key) ? "done" : ""}>
              <Icon name={progress.includes(key) ? "tick" : "clock"} size={16} />{label}</li>)}</ol>
            {run && <Decision value={run} />}
            {run?.status === "pending" && <button onClick={() => navigate("inbox")}>查看审批<Icon name="arrow" /></button>}
          </section>
        </div>}
        {page === "audit" && <section className="panel history"><EventTable rows={snapshot.audit} /></section>}
        {page === "roles" && <section className="panel roles">{snapshot.roles.map(item =>
          <article key={item.name}><div><h2>{roleLabel(item.name)}</h2><code>{item.name}</code></div>
            <div><p>{item.description}</p><small>可用工具 · {item.tools.join("、") || "无"}</small></div>
            <button disabled={!!busy} onClick={() => { setRole(item.name); invalidate(); navigate("inspect"); }}>检查动作</button>
          </article>)}</section>}
        {page === "settings" && <form className="panel narrow" onSubmit={e => { e.preventDefault(); void configure(true); }}>
          <h2>{snapshot.live ? "已启用在线模式" : "当前为离线模式"}</h2>
          <p>服务地址 <code>{snapshot.endpoint}</code></p>
          <fieldset disabled={!!busy}>
            <label>模型 ID<input value={model} required maxLength={128} onChange={e => setModel(e.target.value)} /></label>
            <label>API 密钥<input ref={password} required type="password" autoComplete="off" maxLength={4096}
              placeholder="只用于本次桌面会话" /></label>
            <p>密钥只保存在内存。切回离线模式或关闭程序即清除。启用后，运行或恢复工作流会向模型发送任务和相关工具结果。</p>
            <div className="buttons"><button className="primary">启用在线模式</button>
              {snapshot.live && <button type="button" onClick={() => configure(false)}>切回离线</button>}</div>
          </fieldset>
        </form>}
      </>}
    </main>
  </div>;
}
