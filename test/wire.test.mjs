import { strict as assert } from 'node:assert';
import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { Firewall } from '@jig-firewall/sdk';
import { Wire } from '../dist/wire.js';

const fixture = fileURLToPath(new URL('fixture.mjs', import.meta.url));
const action = { tool: 'draft', resource: 'posts/first', args: 'hello' };
function settings(execute, validate = () => true) {
  return {
    roles: ['editor'],
    tools: { draft: { validate, execute } },
    grants: [{ role: 'editor', tool: 'draft', resource: 'posts/first', access: 'allow' }],
  };
}

// The production API has no override for the executable's arguments or transport.
function observeSpawn(t, observe) {
  const original = childProcess.spawn;
  t.mock.method(childProcess, 'spawn', (...args) => observe(original, ...args));
  syncBuiltinESMExports();
  t.after(() => { t.mock.restoreAll(); syncBuiltinESMExports(); });
}

for (const scenario of ['version', 'stale', 'v', 'early', 'unknown', 'extra', 'duplicate', 'utf8', 'oversize',
  'timeout', 'disconnect', 'altered', 'doubleValidate', 'doubleExecute', 'fakeResult', 'forced', 'negative', 'noCallback', 'lateDenied', 'wrongFailure']) {
  test('protocol fail-closed / ' + scenario, async t => {
    let calls = 0;
    let starts = 0;
    observeSpawn(t, (spawn, file, args, options) => {
      starts++;
      assert.deepEqual(args, []);
      assert.equal(options.shell, false);
      assert.equal(options.windowsHide, true);
      assert.ok(!Object.hasOwn(options.env, 'PATH'));
      return spawn(file, [fixture, scenario], options);
    });
    const options = settings(() => {
      calls++;
      if (scenario === 'wrongFailure') throw new Error('failed');
      return 'done';
    }, () => scenario !== 'negative');
    options.hostPath = process.execPath;
    options.timeoutMs = scenario === 'timeout' ? 750 : 10_000;
    if (scenario === 'version') {
      await assert.rejects(Firewall.open(options), { code: 'protocol_error' });
      return;
    }
    const host = await Firewall.open(options);
    t.after(() => host.close());
    const agent = host.bind('editor');
    const request = scenario === 'forced' ? agent.requestReview('x', action) : agent.submit('x', action);
    const code = ['timeout', 'disconnect'].includes(scenario) ? 'unavailable' : 'protocol_error';
    await assert.rejects(request, { code });
    await assert.rejects(agent.submit('later', action), { code: 'unavailable' });
    assert.equal(calls, ['doubleExecute', 'lateDenied', 'wrongFailure'].includes(scenario) ? 1 : 0);
    assert.equal(starts, 1);
  });
}

for (const event of ['validate', 'execute']) {
  test('real host exits after sending a buffered ' + event + ' frame', async t => {
    let child;
    const seen = [];
    observeSpawn(t, (spawn, ...args) => (child = spawn(...args)));
    const send = Wire.prototype.send;
    // Hold a real reply until the exit is observable, before the SDK dispatches it.
    t.mock.method(Wire.prototype, 'send', async function (line) {
      const frame = await send.call(this, line);
      if (frame.event === event) {
        const exited = once(child, 'exit');
        child.kill();
        await exited;
      }
      return frame;
    });
    const host = await Firewall.open(settings(
      () => { seen.push('execute'); return null; },
      () => { seen.push('validate'); return true; },
    ));
    t.after(() => host.close());
    await assert.rejects(host.bind('editor').submit('buffered', action), { code: 'unavailable' });
    assert.deepEqual(seen, event === 'validate' ? [] : ['validate']);
  });
}

test('real Rust host disconnect during validation blocks dispatch and queued work', async t => {
  let child;
  let calls = 0;
  observeSpawn(t, (spawn, ...args) => (child = spawn(...args)));
  const host = await Firewall.open(settings(() => { calls++; return null; }, async () => {
    const exit = once(child, 'exit');
    child.kill();
    await exit;
    return true;
  }));
  t.after(() => host.close());
  const agent = host.bind('editor');
  const attempts = await Promise.allSettled([agent.submit('first', action), agent.submit('next', action)]);
  assert.deepEqual(attempts.map(r => r.reason?.code), ['unavailable', 'unavailable']);
  assert.equal(calls, 0);
});
