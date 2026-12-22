import { AsyncLocalStorage } from 'node:async_hooks';
import { isDeepStrictEqual } from 'node:util';
import { check, exact, record, snapshot } from './json.js';
import { IsolatedRun, capabilities, launchOptions } from './isolation.js';
import type { IsolationCapabilities, IsolationOptions, IsolationReport } from './types.js';
import { Wire, encode } from './wire.js';
import { JigError, type Action, type Agent, type Executed, type Grant, type Json, type McpAdapter,
  type Options, type Outcome, type Pending, type Review, type Routes, type State, type Tool } from './types.js';
export * from './types.js';

const states = new Set<State>(['validating', 'pending', 'executing', 'executed', 'rejected',
  'cancelled', 'revoked', 'expired', 'failed']);
const wireErrors = new Set(['invalid_name', 'invalid_resource', 'invalid_capacity', 'duplicate_grant',
  'duplicate_role', 'duplicate_tool', 'unknown_role', 'unknown_tool', 'denied', 'invalid_arguments',
  'too_large', 'duplicate_request', 'capacity_exceeded', 'no_such_request', 'not_pending',
  'policy_changed', 'cancelled', 'expired', 'tool_failed', 'storage_unavailable', 'unavailable',
  'isolation_failed']);

function protocol(condition: unknown): asserts condition {
  check(condition, 'protocol_error');
}

function grantsCopy(input: readonly Grant[]): readonly Grant[] {
  const grants = snapshot(input);
  check(Array.isArray(grants) && grants.every(g => exact(g, 'role', 'resource', 'tool', 'access')
    && typeof g.role === 'string' && typeof g.resource === 'string' && typeof g.tool === 'string'
    && (g.access === 'allow' || g.access === 'review')));
  return grants;
}

function text(value: unknown): asserts value is string {
  check(typeof value === 'string' && !/[\uD800-\uDFFF]/u.test(value));
}

type Frame = Record<string, unknown>;
type Dispatch = { action: Action; review: boolean };
type Result<T> = (frame: Frame) => T;

function result(frame: Frame, status: string, ...fields: string[]): void {
  protocol(frame.status === status && exact(frame, 'v', 'seq', 'event', 'status', ...fields));
}

/** Trusted control plane. Pass only a bound Agent or McpAdapter to a caller. */
export class Firewall {
  readonly #wire: Wire;
  readonly #roles: Set<string>;
  readonly #tools = new Map<string, Tool>();
  readonly #reviews = new Map<string, Review>();
  readonly #inCallback = new AsyncLocalStorage<boolean>();
  #grants: readonly Grant[];
  #revision = 1;
  #seq = 0;
  #tail = Promise.resolve();
  #closing?: Promise<void>;
  #dead = false;

  private constructor(options: Options, roles: readonly string[], grants: readonly Grant[]) {
    this.#roles = new Set(roles);
    this.#grants = grants;
    check(record(options.tools));
    for (const [name, tool] of Object.entries(options.tools)) {
      check(tool && typeof tool.validate === 'function' && typeof tool.execute === 'function');
      text(name);
      this.#tools.set(name, { validate: tool.validate.bind(tool), execute: tool.execute.bind(tool) });
    }
    this.#wire = new Wire(options.hostPath ?? process.env.JIG_SDK_HOST, options.timeoutMs ?? 30_000);
  }

  static async open(options: Options): Promise<Firewall> {
    const roles = snapshot(options.roles);
    check(Array.isArray(roles) && roles.every(role => typeof role === 'string'));
    const grants = grantsCopy(options.grants);
    const { receiptDir, capacity } = options;
    if (receiptDir !== undefined) text(receiptDir);
    if (capacity !== undefined) check(Number.isSafeInteger(capacity) && capacity > 0, 'invalid_capacity');
    const host = new Firewall(options, roles, grants);
    try {
      await host.#request({ op: 'init', roles, tools: [...host.#tools.keys()], grants,
        receipt_dir: receiptDir, capacity }, frame => {
        result(frame, 'ready', 'version');
        protocol(frame.version === '0.12.0');
      });
      return host;
    } catch (error) {
      host.#wire.stop();
      throw error;
    }
  }

  // FIFO includes the entire validate/execute exchange. A callback awaiting
  // another operation on this same host would otherwise deadlock the queue.
  #enqueue<T>(task: () => Promise<T>): Promise<T> {
    if (this.#inCallback.getStore()) return Promise.reject(new JigError('reentrant_call'));
    if (this.#closing || this.#dead) return Promise.reject(new JigError('unavailable'));
    const promise = this.#tail.then(async () => {
      check(!this.#dead, 'unavailable');
      try {
        return await task();
      } catch (error) {
        if (error instanceof JigError && !['protocol_error', 'unavailable'].includes(error.code)) throw error;
        this.#dead = true;
        this.#wire.stop();
        throw error instanceof JigError ? error : new JigError('protocol_error');
      }
    });
    this.#tail = promise.then(() => undefined, () => undefined);
    return promise;
  }

  async #request<T>(body: Frame, finish: Result<T>, dispatch?: Dispatch | IsolatedRun): Promise<T> {
    const header = { v: 1, seq: this.#seq + 1 };
    let line = encode({ ...header, ...body });
    this.#seq = header.seq;
    let validated: boolean | undefined;
    let executed: boolean | undefined;
    let output: Json = null;
    for (;;) {
      const frame = await this.#wire.send(line, dispatch instanceof IsolatedRun ? dispatch.minTimeout : undefined);
      protocol(frame.v === header.v && frame.seq === header.seq);
      if (frame.event === 'error') {
        protocol(exact(frame, 'v', 'seq', 'event', 'code') && typeof frame.code === 'string'
          && wireErrors.has(frame.code) && executed !== true);
        // A tool failure is possible only after a failed callback. A completed
        // operation must never look like a denial that can safely be retried.
        protocol((executed === false) === (frame.code === 'tool_failed'));
        throw new JigError(frame.code);
      }
      if (frame.event === 'result') {
        if (dispatch && !(dispatch instanceof IsolatedRun)) {
          protocol(validated === true);
          if (dispatch.review) protocol(executed === undefined && frame.status === 'pending');
          else protocol(executed === true && frame.status === 'executed' && isDeepStrictEqual(frame.output, output));
        }
        return finish(frame);
      }

      if (dispatch instanceof IsolatedRun) {
        protocol(frame.event === 'validate' && exact(frame, 'v', 'seq', 'event', 'action'));
        const ok = await dispatch.validate(frame.action, action => this.#validate(action));
        line = encode({ ...header, op: 'validated', ok });
        continue;
      }

      protocol(dispatch && exact(frame, 'v', 'seq', 'event', 'action')
        && isDeepStrictEqual(frame.action, dispatch.action));
      if (frame.event === 'validate') {
        protocol(validated === undefined);
        validated = await this.#validate(dispatch.action);
        line = encode({ ...header, op: 'validated', ok: validated });
      } else {
        protocol(frame.event === 'execute' && !dispatch.review && validated === true && executed === undefined);
        const tool = this.#tools.get(dispatch.action.tool);
        protocol(tool);
        // Never dispatch a buffered frame after an observed host exit.
        check(this.#wire.available, 'unavailable');
        try {
          output = snapshot(await this.#inCallback.run(true, () => tool.execute(dispatch.action)));
          line = encode({ ...header, op: 'completed', ok: true, output });
          executed = true;
        } catch {
          executed = false;
          line = encode({ ...header, op: 'completed', ok: false, output: null });
        }
      }
    }
  }

  async #validate(action: Action): Promise<boolean> {
    const tool = this.#tools.get(action.tool);
    protocol(tool);
    check(this.#wire.available, 'unavailable');
    try {
      return await this.#inCallback.run(true, () => tool.validate(action)) === true;
    } catch { return false; }
  }

  /** Compiled backend support. An individual launch may still be denied. */
  capabilities(): Promise<IsolationCapabilities> {
    return this.#enqueue(() => this.#request({ op: 'capabilities' }, frame => {
      result(frame, 'capabilities', 'backend', 'runtimes');
      return capabilities(frame.backend, frame.runtimes);
    }));
  }

  /** Submit a trusted launch manifest to Rust. No local process fallback. */
  async runIsolated(options: IsolationOptions): Promise<IsolationReport> {
    const body = launchOptions(options);
    check(this.#roles.has(body.role), 'unknown_role');
    return this.#enqueue(() => {
      const run = new IsolatedRun(body.role, this.#revision, this.#grants, body.timeout_secs);
      return this.#request(body, frame => {
        result(frame, 'isolated', 'isolation', 'exit_code', 'requests', 'reviews');
        return run.finish(frame, this.#reviews);
      }, run);
    });
  }

  bind(role: string): Agent {
    check(!this.#dead && !this.#closing && this.#wire.available, 'unavailable');
    check(this.#roles.has(role), 'unknown_role');
    return Object.freeze({
      submit: (id: string, action: Action) => this.#submit(role, id, action, false),
      requestReview: (id: string, action: Action) => this.#submit(role, id, action, true) as Promise<Pending>,
      cancel: async (id: string) => {
        text(id);
        return this.#enqueue(() => this.#request({ op: 'cancel', role, request_id: id }, frame => {
          result(frame, 'cancelled');
          for (const [key, item] of this.#reviews) {
            if (item.role === role && item.requestId === id) this.#reviews.delete(key);
          }
          return { status: 'cancelled' } as const;
        }));
      },
    });
  }

  async #submit(role: string, id: string, input: Action, force: boolean): Promise<Outcome> {
    text(id);
    const action = snapshot(input);
    check(exact(action, 'tool', 'resource', 'args') && typeof action.tool === 'string'
      && typeof action.resource === 'string');
    return this.#enqueue(() => {
      const grant = this.#grants.find(g => g.role === role && g.tool === action.tool && g.resource === action.resource);
      const dispatch = grant && { action, review: force || grant.access === 'review' };
      return this.#request<Outcome>({ op: 'submit', role, request_id: id, action, force_review: force }, frame => {
        protocol(dispatch);
        if (!dispatch.review) return this.#executed(frame);
        result(frame, 'pending', 'ticket');
        const { ticket } = frame;
        protocol(typeof ticket === 'string' && ticket.length > 0 && !this.#reviews.has(ticket));
        this.#reviews.set(ticket, Object.freeze({ role, requestId: id, ticket, action, revision: this.#revision }));
        return { status: 'pending', ticket };
      }, dispatch);
    });
  }

  #executed(frame: Frame): Executed {
    result(frame, 'executed', 'output');
    return { status: 'executed', output: frame.output as Json };
  }

  async approve(ticket: string): Promise<Executed> {
    text(ticket);
    return this.#enqueue(async () => {
      const stored = this.#reviews.get(ticket);
      // Approval consumes the original capability even if revalidation fails.
      this.#reviews.delete(ticket);
      return this.#request({ op: 'approve', ticket }, frame => {
        protocol(stored);
        return this.#executed(frame);
      }, stored && { action: stored.action, review: false });
    });
  }

  async reject(ticket: string): Promise<{ status: 'rejected' }> {
    text(ticket);
    return this.#enqueue(() => this.#request({ op: 'reject', ticket }, frame => {
      result(frame, 'rejected');
      protocol(this.#reviews.delete(ticket));
      return { status: 'rejected' } as const;
    }));
  }

  #review(value: unknown): Review {
    protocol(exact(value, 'ticket', 'role', 'revision', 'request_id', 'action') && typeof value.ticket === 'string');
    const stored = this.#reviews.get(value.ticket);
    protocol(stored && stored.role === value.role && stored.requestId === value.request_id
      && stored.revision === value.revision && isDeepStrictEqual(stored.action, value.action));
    return stored;
  }

  async review(ticket: string): Promise<Review> {
    text(ticket);
    return this.#enqueue(() => this.#request({ op: 'review', ticket }, frame => {
      result(frame, 'review', 'review');
      const review = this.#review(frame.review);
      protocol(review.ticket === ticket);
      return review;
    }));
  }

  pending(): Promise<Review[]> {
    return this.#enqueue(() => this.#request({ op: 'pending' }, frame => {
      result(frame, 'pending_list', 'reviews');
      protocol(Array.isArray(frame.reviews));
      const reviews = frame.reviews.map(item => this.#review(item));
      const live = new Set(reviews.map(item => item.ticket));
      protocol(live.size === reviews.length);
      for (const key of this.#reviews.keys()) if (!live.has(key)) this.#reviews.delete(key);
      return reviews;
    }));
  }

  async status(role: string, id: string): Promise<State> {
    text(role);
    text(id);
    return this.#enqueue(() => this.#request({ op: 'status', role, request_id: id }, frame => {
      result(frame, 'state', 'state');
      protocol(states.has(frame.state as State));
      return frame.state as State;
    }));
  }

  async replacePolicy(input: readonly Grant[]): Promise<void> {
    const grants = grantsCopy(input);
    return this.#enqueue(() => this.#request({ op: 'replace_policy', grants }, frame => {
      result(frame, 'updated');
      this.#grants = grants;
      this.#revision++;
      this.#reviews.clear();
    }));
  }

  mcp(role: string, routes: Routes): McpAdapter {
    const agent = this.bind(role);
    const mapping = snapshot(routes);
    check(record(mapping));
    const registered = new Map(Object.entries(mapping));
    for (const [name, route] of registered) {
      check(name.length > 0 && exact(route, 'tool', 'resource') && typeof route.resource === 'string');
      check(this.#tools.has(route.tool), 'unknown_tool');
    }
    return Object.freeze({
      async call(id: string, input: unknown) {
        const request = snapshot(input);
        check(exact(request, 'method', 'params') || (exact(request, 'jsonrpc', 'id', 'method', 'params')
          && request.jsonrpc === '2.0' && (typeof request.id === 'string' || Number.isSafeInteger(request.id))));
        const params = request.params;
        check(request.method === 'tools/call' && (exact(params, 'name') || exact(params, 'name', 'arguments'))
          && typeof params.name === 'string');
        const route = registered.get(params.name);
        check(route, 'unknown_tool');
        const args = Object.hasOwn(params, 'arguments') ? params.arguments : {};
        check(record(args));
        return agent.submit(id, { ...route, args: args as Json });
      },
    });
  }

  close(): Promise<void> {
    if (this.#inCallback.getStore()) return Promise.reject(new JigError('reentrant_call'));
    if (this.#dead) return Promise.resolve();
    this.#closing ??= this.#enqueue(() => this.#request({ op: 'close' }, frame => result(frame, 'closed')))
      .finally(() => { this.#wire.stop(); this.#reviews.clear(); });
    return this.#closing;
  }
}
