import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { mkdtemp, rm } from 'node:fs/promises';
import { resolve } from 'node:path';
import { Firewall, JigError } from '@jig-firewall/sdk';

const action = { tool: 'draft', resource: 'posts/first', args: 'Hello 世界' };
const grant = { role: 'editor', tool: 'draft', resource: 'posts/first', access: 'review' };
const code = expected => error => error instanceof JigError && error.code === expected;
function config(overrides = {}) {
  return {
    roles: ['editor', 'guest'],
    tools: { draft: {
      validate: async ({ args }) => typeof args === 'string' && !!args.trim(),
      execute: async ({ args }) => args,
    } },
    grants: [grant],
    ...overrides,
  };
}

async function setup(t, options = {}) {
  const seen = [];
  const settings = config(options);
  const tool = settings.tools.draft;
  const { validate, execute } = tool;
  tool.validate = async a => { seen.push('validate'); return validate(a); };
  tool.execute = async a => { seen.push('execute'); return execute(a); };
  const host = await Firewall.open(settings);
  t.after(() => host.close());
  return { host, agent: host.bind('editor'), seen, settings };
}

test('real host revalidates the original action and dispatches once', async t => {
  const { host, agent, seen, settings } = await setup(t);
  assert.deepEqual(Object.keys(agent).sort(), ['cancel', 'requestReview', 'submit']);
  assert.ok(Object.isFrozen(agent));
  assert.throws(() => host.bind('owner'), code('unknown_role'));
  settings.roles.push('owner');
  assert.throws(() => host.bind('owner'), code('unknown_role'));
  settings.tools.draft.execute = () => 'unexpected';
  const input = { ...action };
  const request = agent.submit('first', input);
  input.args = 'tampered';
  const { status, ticket } = await request;
  assert.equal(status, 'pending');
  assert.equal(await host.status('editor', 'first'), 'pending');
  const review = await host.review(ticket);
  assert.deepEqual(review, { action, role: 'editor', requestId: 'first', revision: 1, ticket });
  assert.deepEqual(await host.pending(), [review]);
  assert.deepEqual(seen, ['validate']);
  const [a, b] = await Promise.allSettled([host.approve(ticket), host.approve(ticket)]);
  assert.deepEqual(a.value, { status: 'executed', output: action.args });
  assert.ok(code('not_pending')(b.reason));
  assert.deepEqual(seen, ['validate', 'validate', 'execute']);
  assert.deepEqual(await host.pending(), []);
  assert.equal(await host.status('editor', 'first'), 'executed');
  await assert.rejects(agent.submit('first', action), code('duplicate_request'));
});

test('exact grants, forced review, scoped cancel, rejection and revocation', async t => {
  const { host, agent, seen } = await setup(t, { grants: [{ ...grant, access: 'allow' }] });
  await assert.rejects(host.bind('guest').submit('x', action), code('denied'));
  await assert.rejects(agent.submit('x', { ...action, resource: 'posts/first/child' }), code('denied'));
  await assert.rejects(agent.submit('x', { ...action, role: 'owner' }), code('invalid_arguments'));
  const a = await agent.requestReview('x', action);
  await assert.rejects(host.bind('guest').cancel('x'), code('no_such_request'));
  assert.deepEqual(await agent.cancel('x'), { status: 'cancelled' });
  await assert.rejects(host.approve(a.ticket), code('not_pending'));
  const b = await agent.requestReview('y', action);
  assert.deepEqual(await host.reject(b.ticket), { status: 'rejected' });
  assert.equal(await host.status('editor', 'y'), 'rejected');
  const c = await agent.requestReview('z', action);
  await host.replacePolicy([]);
  assert.equal(await host.status('editor', 'z'), 'revoked');
  await assert.rejects(host.approve(c.ticket), code('not_pending'));
  await assert.rejects(agent.submit('extra', action), code('denied'));
  assert.deepEqual(seen, ['validate', 'validate', 'validate']);
});

test('concurrent duplicate submissions execute once, full ledger stays closed', async t => {
  const { agent, seen } = await setup(t, { grants: [{ ...grant, access: 'allow' }], capacity: 1 });
  const results = await Promise.allSettled(Array.from({ length: 12 }, () => agent.submit('race', action)));
  assert.equal(results.filter(r => r.status === 'fulfilled').length, 1);
  assert.equal(results.filter(r => code('duplicate_request')(r.reason)).length, 11);
  await assert.rejects(agent.submit('other', action), code('capacity_exceeded'));
  assert.deepEqual(seen, ['validate', 'execute']);
});

test('only registered MCP tools/call routes can submit, target stays host-owned', async t => {
  const { host, seen } = await setup(t);
  const routes = { compose: { tool: 'draft', resource: 'posts/first' } };
  const mcp = host.mcp('editor', routes);
  routes.compose.resource = 'posts/other';
  const call = { method: 'tools/call', params: { name: 'compose', arguments: { text: 'ok' } } };
  await assert.rejects(mcp.call('bad', { ...call, method: 'tools/list' }), code('invalid_arguments'));
  await assert.rejects(mcp.call('bad', { ...call, params: { name: 'toString' } }), code('unknown_tool'));
  await assert.rejects(mcp.call('bad', { ...call, params: { ...call.params, role: 'owner' } }), code('invalid_arguments'));
  await assert.rejects(mcp.call('bad', call), code('invalid_arguments'));
  assert.deepEqual(seen, ['validate']);
  const { host: second, seen: seen2 } = await setup(t, { tools: { draft: {
    validate: ({ args }) => typeof args.text === 'string' && Object.keys(args).length === 1,
    execute: ({ args, resource }) => [args.text, resource],
  } } });
  const adapter = second.mcp('editor', { compose: { tool: 'draft', resource: 'posts/first' } });
  const { ticket } = await adapter.call('ok', { ...call, jsonrpc: '2.0', id: 42 });
  assert.deepEqual(seen2, ['validate']);
  assert.deepEqual(await second.approve(ticket), { status: 'executed', output: ['ok', 'posts/first'] });
});

test('cross-process receipts reserve the role and request id', async t => {
  const receiptDir = await mkdtemp(resolve('jig-receipts-'));
  t.after(() => rm(receiptDir, { recursive: true, force: true }));
  const options = { grants: [{ ...grant, access: 'allow' }], receiptDir };
  const first = await setup(t, options);
  await first.agent.submit('once', action);
  await first.host.close();
  const next = await setup(t, options);
  await assert.rejects(next.agent.submit('once', action), code('duplicate_request'));
  assert.deepEqual(next.seen, []);
});

test('invalid values, callback failures and recursive use cannot dispatch a second action', async t => {
  const { agent, host, seen } = await setup(t, { grants: [{ ...grant, access: 'allow' }], tools: {
    draft: {
      async validate({ args }) {
        if (args === 'invalid') throw Error('private validation detail');
        if (args === 'reenter') await assert.rejects(agent.submit('inner', action), code('reentrant_call'));
        return true;
      },
      async execute({ args }) {
        if (args === 'fail') throw Error('private tool detail');
        if (args === 'huge') return 'x'.repeat(1024 * 1024);
        await assert.rejects(host.close(), code('reentrant_call'));
        return args;
      },
    },
  } });
  for (const args of [undefined, Infinity, 2n, Number.MAX_SAFE_INTEGER + 1, [undefined], new Date(), { fn() {} },
    Object.create({ injected: true }), JSON.parse('{"__proto__":{"polluted":true}}'),
    { constructor: { prototype: { polluted: true } } }, { get value() { throw Error('unexpected read'); } }]) {
    await assert.rejects(agent.submit('local', { ...action, args }), code('invalid_arguments'));
  }
  await assert.rejects(agent.submit('large', { ...action, args: 'x'.repeat(300000) }), code('too_large'));
  await assert.rejects(agent.submit('invalid', { ...action, args: 'invalid' }), code('invalid_arguments'));
  await assert.rejects(agent.submit('fail', { ...action, args: 'fail' }), code('tool_failed'));
  await assert.rejects(agent.submit('huge', { ...action, args: 'huge' }), code('tool_failed'));
  assert.equal((await agent.submit('outer', { ...action, args: 'reenter' })).output, 'reenter');
  assert.equal(seen.filter(s => s === 'execute').length, 3);
  await host.close();
  assert.throws(() => host.bind('editor'), code('unavailable'));
  await assert.rejects(agent.submit('late', action), code('unavailable'));
});

test('a cancel queued during validation cannot interrupt an allowed execution', async t => {
  let entered, proceed;
  const validating = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { proceed = resolve; });
  const { agent, seen } = await setup(t, {
    grants: [{ ...grant, access: 'allow' }],
    tools: { draft: {
      validate: async () => { entered(); await gate; return true; },
      execute: () => 'done',
    } },
  });
  const submit = agent.submit('race', action);
  await validating;
  const cancel = agent.cancel('race');
  proceed();
  assert.deepEqual(await submit, { status: 'executed', output: 'done' });
  await assert.rejects(cancel, code('not_pending'));
  assert.deepEqual(seen, ['validate', 'execute']);
});

test('a missing or relative host cannot fall back to local execution', async () => {
  await assert.rejects(Firewall.open(config({ hostPath: resolve('no-such-host') })), code('unavailable'));
  await assert.rejects(Firewall.open(config({ hostPath: 'jig-sdk-host' })), code('unavailable'));
});
