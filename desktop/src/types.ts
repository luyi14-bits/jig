// SPDX-License-Identifier: LicenseRef-MITNC-1.0
export type Role = { name: string; description: string; tools: string[] };
export type Action = { role: string; tool: string; args: Record<string, string> };
export type Pending = Action & { id: string; session_id?: string; destination?: string | null };
export type Outcome = { status: string; id: string; reason: string; output: unknown };
export type Check = { ticket: number | null; outcome: Outcome };
export type Audit = { id: string; role: string; tool: string; status: string; reason: string; timestamp: number };
export type Run = { status: string; session_id: string; summary: string; output: string;
  completed_steps: string[]; takeover: boolean; pending_id: string | null; pending_step: string | null; review_id: string | null };
export type Snapshot = { version: string; workspace: string; roles: Role[]; pending: Pending[];
  workflows: { run: Run; action: Pending | null; review_prompt?: string; review_role?: string }[]; audit: Audit[];
  live: boolean; model: string; endpoint: string };

export const steps = { "pm-analysis": "需求分析", "spec-breakdown": "规格拆解", coding: "编码实现", acceptance: "验收" };
export const roleNames: Record<string, string> = {
  "pm-mentor": "产品经理", "spec-pipeline": "规格工程师", "coding-ethics": "编码工程师",
  "devops": "运维工程师", "security-academy": "安全审查", "project-secretary": "项目秘书",
  "code-review": "代码审查", "test-driven-development": "测试工程师", "loop-sop": "流程调度",
  "trinity-mentors": "技术顾问", "acceptance-testing": "验收工程师",
};
export function roleLabel(name: string) {
  return roleNames[name.replace(/^Luyi14-/, "")] || name;
}
export function stepLabel(step: string | null) {
  return step ? steps[step as keyof typeof steps] || step : "待处理节点";
}
export const states: Record<string, string> = {
  allowed: "允许执行", pending: "等待审批", denied: "已拦截", executed: "已执行",
  rejected: "已拒绝", failed: "执行失败", completed: "已完成", mock: "离线演示",
  approved: "已批准", authorized: "通过检查", running: "运行中",
};

const reasons: Record<string, string> = {
  "Permitted by current policy": "当前策略允许执行此动作。",
  "Operator approval required": "此动作需要人工批准。",
  "Role or tool not permitted by policy": "当前策略不允许该角色使用此工具。",
  "Approval required before execution": "请求已提交，等待人工批准。",
  "Rejected by operator": "审批人拒绝了此请求。",
  "Authorization rejected": "审批人已拒绝，工作流已停止。",
  "Operator confirmed exact request": "审批人已确认该请求。",
  "Pre-execution checks passed": "已通过执行前检查。",
  "Local action completed": "本地动作已完成。",
  "Approval expired": "审批已过期，请重新检查。",
  "Policy or destination has changed": "策略或目标已发生变化，请重新检查。",
  "Write is create-only and cannot replace an existing path": "写入只能创建新文件，当前路径已存在。",
  "Use a relative workspace path without hidden, sensitive or parent components": "请使用工作区相对路径，避开隐藏文件、敏感目录和上级目录。",
  "Read requires a regular file up to 256 KiB": "只能读取不超过 256 KiB 的普通文件。",
  "Expected UTF-8 text": "只能读取 UTF-8 文本。",
  "Link or invalid directory in tool path": "路径包含链接或无效目录。",
  "Path is not accessible": "路径不存在或无法访问。",
  "Workflow completed": "工作流已完成。",
  "[Mock] Offline demonstration completed": "离线演示已结束，未调用模型或工具。",
  "Approval required before this stage": "此步骤需要人工批准",
  "Human handover required after model failure": "模型调用失败，请人工接管",
  "Tool approval required": "此步骤调用工具需要人工批准",
  "Resume interrupted workflow": "恢复中断的工作流",
};
export function explain(reason: string) {
  const [message, step] = reason.split(": ");
  if (!Object.prototype.hasOwnProperty.call(reasons, message)) return reason;
  return reasons[message] + (step ? " · " + stepLabel(step) : "");
}
