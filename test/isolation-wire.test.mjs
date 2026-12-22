import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { Firewall } from '@jig-firewall/sdk';
import { Wire } from '../dist/wire.js';

// Exercise the state machine independently of the Windows launcher. These
// tests cannot establish OS isolation; the real process checks are separate.
const action = { tool: 'draft', resource: 'posts/first', args: { text: 'sample' } };
const validate = { event: 'validate', action };
const review = { request_id: 'one', role: 'editor', action, ticket: 't', revision: 1 };
const report = { event: 'result', status: 'isolated', isolation: 'windows-lpac',
  requests: 1, exit_code: 0, reviews: [review] };
const launch = { role: 'editor', script: process.execPath };

async function replay(t, frames, validator = () => true) {
  const writes = [];
  const wire = [];
  let active = true;
  t.mock.getter(Wire.prototype, 'available', () => active);
  t.mock.method(Wire.prototype, 'send', async (line, deadline) => {
    const request = JSON.parse(line);
    const { v, seq, op } = request;
    const reply = op === 'init' ? { event: 'result', status: 'ready', version: '0.12.0' }
      : op === 'close' ? { event: 'result', status: 'closed' } : frames.shift();
    wire.push({ request, deadline });
    return { v, seq, ...reply };
  });
  // A real, idle Rust peer keeps the lifetime handling of this test identical
  // to production. No child input is sent by the mocked exchange.
  const host = await Firewall.open({
    roles: ['editor'],
    tools: { draft: { validate: validator, execute: a => { writes.push(a); return true; } } },
    grants: [{ role: 'editor', tool: 'draft', resource: 'posts/first', access: 'allow' }],
  });
  t.after(() => host.close());
  return { host, writes, wire, disconnect() { active = false; } };
}

for (const [what, frames] of [
  ['execute before approval', [validate, { event: 'execute', action }]],
  ['unvalidated item', [report]],
  ['other resource', [{ ...validate, action: { ...action, resource: 'posts/other' } }]],
  ['stale revision', [validate, { ...report, reviews: [{ ...review, revision: 7 }] }]],
  ['role change', [validate, { ...report, reviews: [{ ...review, role: 'owner' }] }]],
  ['changed arguments', [validate, { ...report, reviews: [{ ...review, action: { ...action, args: {} } }] }]],
  ['invalid counter', [validate, { ...report, requests: 0 }]],
  ['invalid exit', [validate, { ...report, exit_code: -1 }]],
  ['wrong backend', [validate, { ...report, isolation: 'none' }]],
  ['duplicate ticket', [validate, validate, { ...report, requests: 2, reviews: [review, { ...review, request_id: 'two' }] }]],
  ['duplicate request', [validate, validate, { ...report, requests: 2, reviews: [review, { ...review, ticket: 'u' }] }]],
  ['replayed snapshot', [validate, { ...report, requests: 2, reviews: [review, { ...review, ticket: 'u', request_id: 'two' }] }]],
]) {
  test('isolated protocol rejects ' + what, async t => {
    const { host, writes } = await replay(t, [...frames]);
    await assert.rejects(host.runIsolated(launch), { code: 'protocol_error' });
    await assert.rejects(host.pending(), { code: 'unavailable' });
    assert.deepEqual(writes, []);
  });
}

test('rejected validator can never result in a review', async t => {
  const { host, writes, wire } = await replay(t, [validate, report], () => false);
  await assert.rejects(host.runIsolated(launch), { code: 'protocol_error' });
  assert.equal(wire[2].request.ok, false);
  assert.deepEqual(writes, []);
});

test('an observed host exit prevents invoking the isolated validator', async t => {
  let entered = false;
  const ctx = await replay(t, [validate, report], () => { entered = true; return true; });
  ctx.disconnect();
  await assert.rejects(ctx.host.runIsolated(launch), { code: 'unavailable' });
  assert.equal(entered, false);
});

test('snapshot launch options and validate every new item before registering the batch', async t => {
  const second = { ...action, args: { text: 'other' } };
  const reviews = [{ ...review, action: second, ticket: 'u', request_id: 'two' }, review];
  const { host, wire } = await replay(t, [validate, { ...validate, action: second },
    { ...report, reviews, requests: 2 }, { event: 'result', status: 'pending_list', reviews }], a => {
    assert.ok(Object.isFrozen(a) && Object.isFrozen(a.args));
    return true;
  });
  const args = ['--data'];
  const files = [{ source: process.execPath, target: 'inputs/data' }];
  const running = host.runIsolated({ ...launch, args, files, timeoutSecs: 600 });
  args[0] = 'changed';
  files[0].target = 'changed';
  const output = await running;
  assert.equal(output.reviews.length, 2);
  assert.ok(Object.isFrozen(output.reviews[1].action.args));
  assert.deepEqual(await host.pending(), output.reviews);
  assert.deepEqual(wire[1].request.args, ['--data']);
  assert.equal(wire[1].request.files[0].target, 'inputs/data');
  assert.equal(wire[1].request.runtime, 'node');
  assert.equal(wire[1].request.executable, process.execPath);
  assert.equal(wire[1].request.timeout_secs, 600);
  assert.ok(wire.slice(1, 4).every(item => item.deadline > 600_000));
  assert.ok(!wire[4].deadline);
});

test('capability response cannot announce an unrecognized backend or duplicate runtimes', async t => {
  const { host } = await replay(t, [
    { event: 'result', status: 'capabilities', backend: 'unsupported', runtimes: [] },
    { event: 'result', status: 'capabilities', backend: 'windows-lpac', runtimes: ['node', 'node'] },
  ]);
  assert.deepEqual(await host.capabilities(), { backend: 'unsupported', runtimes: [] });
  await assert.rejects(host.capabilities(), { code: 'protocol_error' });
});
