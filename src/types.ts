export type Json = null | boolean | string | number | readonly Json[] | { readonly [key: string]: Json };

export interface Action {
  readonly tool: string;
  readonly resource: string;
  readonly args: Json;
}

export interface Tool {
  /** Pure validation. Jig may repeat this on approval. */
  validate(action: Action): boolean | Promise<boolean>;
  /** Perform the authorized action only. Exceptions are reported as tool_failed. */
  execute(action: Action): Json | Promise<Json>;
}

export interface Grant {
  readonly role: string;
  readonly tool: string;
  readonly resource: string;
  readonly access: 'allow' | 'review';
}

export interface Options {
  roles: readonly string[];
  tools: Readonly<Record<string, Tool>>;
  grants: readonly Grant[];
  /** Absolute path. Defaults to the trusted JIG_SDK_HOST environment variable. */
  hostPath?: string;
  /** Existing private directory for durable request ID reservations. */
  receiptDir?: string;
  capacity?: number;
  /** Deadline for each Rust response, excluding time in user callbacks. */
  timeoutMs?: number;
}

export interface Review {
  readonly ticket: string;
  readonly role: string;
  readonly requestId: string;
  readonly revision: number;
  readonly action: Action;
}

export type Runtime = 'node' | 'python';

export interface IsolationCapabilities {
  readonly backend: 'windows-lpac' | 'unsupported';
  readonly runtimes: readonly Runtime[];
}

export interface IsolatedFile {
  /** Absolute host path to an explicitly selected file. */
  readonly source: string;
  /** Relative destination under the guest working directory, using / separators. */
  readonly target: string;
}

interface ScriptOptions {
  readonly role: string;
  /** Absolute path to the guest program. */
  readonly script: string;
  /** Script arguments only. Do not pass secrets. */
  readonly args?: readonly string[];
  readonly files?: readonly IsolatedFile[];
  /** Wall-clock runtime, 1–600 seconds. Defaults to 10. */
  readonly timeoutSecs?: number;
}

export type IsolationOptions = ScriptOptions & (
  | { readonly runtime?: 'node'; readonly executable?: string }
  | { readonly runtime: 'python'; readonly executable: string }
);

export interface IsolationReport {
  readonly isolation: 'windows-lpac';
  readonly exitCode: number;
  /** Includes malformed and denied guest requests. */
  readonly requests: number;
  /** Only newly queued proposals. Even allow grants require operator approval. */
  readonly reviews: readonly Review[];
}

export type Executed = { status: 'executed'; output: Json };
export type Pending = { status: 'pending'; ticket: string };
export type Outcome = Pending | Executed;
export type State = 'validating' | 'pending' | 'executing' | 'executed' | 'rejected'
  | 'cancelled' | 'revoked' | 'expired' | 'failed';

export interface Agent {
  submit(requestId: string, action: Action): Promise<Outcome>;
  requestReview(requestId: string, action: Action): Promise<Pending>;
  cancel(requestId: string): Promise<{ status: 'cancelled' }>;
}

export type Routes = Readonly<Record<string, Pick<Action, 'tool' | 'resource'>>>;
export interface McpAdapter {
  /** Accept an already decoded tools/call request. The host supplies its own request ID. */
  call(requestId: string, request: unknown): Promise<Outcome>;
}

export class JigError extends Error {
  constructor(readonly code: string) {
    super(code);
    this.name = 'JigError';
  }
}
