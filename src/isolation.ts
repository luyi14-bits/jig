import { isAbsolute } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { check, exact, record, snapshot } from './json.js';
import type { Action, Grant, IsolationCapabilities, IsolationOptions, IsolationReport, Review } from './types.js';

function protocol(ok: unknown): asserts ok {
  check(ok, 'protocol_error');
}

function path(value: unknown): asserts value is string {
  check(typeof value === 'string' && isAbsolute(value) && !value.includes('\0'), 'isolation_failed');
}

export function capabilities(backend: unknown, runtimes: unknown): IsolationCapabilities {
  protocol(Array.isArray(runtimes));
  if (backend === 'unsupported') protocol(runtimes.length === 0);
  else protocol(backend === 'windows-lpac' && runtimes.length === 2 &&
    runtimes.includes('node') && runtimes.includes('python'));
  return Object.freeze({ backend, runtimes: Object.freeze(runtimes) });
}

export function launchOptions(input: IsolationOptions) {
  const options = snapshot(input);
  check(record(options) && Object.keys(options).every(k =>
    ['role', 'runtime', 'script', 'executable', 'files', 'args', 'timeoutSecs'].includes(k)));
  const { role, runtime = 'node', script, files = [], args = [], timeoutSecs = 10 } = options;
  const executable = runtime === 'node' && options.executable === undefined ? process.execPath : options.executable;
  check(typeof role === 'string' && (runtime === 'node' || runtime === 'python'));
  path(executable);
  path(script);
  check(Array.isArray(args) && args.every(s => typeof s === 'string' && !s.includes('\0')));
  check(Array.isArray(files));
  for (const file of files) {
    check(exact(file, 'source', 'target') && typeof file.target === 'string');
    path(file.source);
  }
  check(Number.isInteger(timeoutSecs) && timeoutSecs >= 1 && timeoutSecs <= 600);
  return { op: 'isolate', role, runtime, script, executable, args, files, timeout_secs: timeoutSecs };
}

// The guest can only propose actions. A final report may reference each
// positively validated snapshot at most once, regardless of review ordering.
export class IsolatedRun {
  readonly #accepted: Action[] = [];
  #callbacks = 0;
  readonly minTimeout: number;

  constructor(private readonly role: string, private readonly revision: number,
    private readonly grants: readonly Grant[], timeoutSecs: number) {
    this.minTimeout = (timeoutSecs + 30) * 1000;
  }

  async validate(value: unknown, validate: (action: Action) => Promise<boolean>): Promise<boolean> {
    protocol(++this.#callbacks <= 128 && exact(value, 'tool', 'resource', 'args') &&
      typeof value.tool === 'string' && typeof value.resource === 'string' &&
      this.grants.some(g => g.role === this.role && g.tool === value.tool && g.resource === value.resource));
    let action: Action;
    try {
      action = snapshot({ tool: value.tool, resource: value.resource, args: value.args }) as Action;
    } catch {
      // A guest may supply JSON outside the SDK's safe input subset.
      return false;
    }
    if (!await validate(action)) return false;
    this.#accepted.push(action);
    return true;
  }

  finish(frame: Record<string, unknown>, existing: Map<string, Review>): IsolationReport {
    const { isolation, exit_code: exitCode, requests, reviews } = frame;
    protocol(isolation === 'windows-lpac' && typeof exitCode === 'number' && Number.isInteger(exitCode) &&
      exitCode >= 0 && exitCode <= 0xffffffff && typeof requests === 'number' && Number.isInteger(requests) &&
      requests >= this.#callbacks && requests <= 128 && Array.isArray(reviews) && reviews.length <= this.#accepted.length);
    const batch = new Map<string, Review>();
    const ids = new Set([...existing.values()].filter(r => r.role === this.role).map(r => r.requestId));
    for (const row of reviews) {
      protocol(exact(row, 'role', 'request_id', 'ticket', 'revision', 'action'));
      const { role, ticket, revision, request_id: requestId } = row;
      protocol(role === this.role && revision === this.revision && typeof ticket === 'string' &&
        ticket.length > 0 && !batch.has(ticket) && !existing.has(ticket) &&
        typeof requestId === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(requestId) && !ids.has(requestId));
      const index = this.#accepted.findIndex(a => isDeepStrictEqual(a, row.action));
      protocol(index >= 0);
      const [action] = this.#accepted.splice(index, 1);
      protocol(action);
      ids.add(requestId);
      batch.set(ticket, Object.freeze({ role, requestId, ticket, revision, action }));
    }
    for (const [ticket, review] of batch) existing.set(ticket, review);
    return Object.freeze({ isolation, exitCode, requests, reviews: Object.freeze([...batch.values()]) });
  }
}
