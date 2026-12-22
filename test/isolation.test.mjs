import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { join, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { Firewall } from '@jig-firewall/sdk';

const probe = fileURLToPath(new URL('probe.cjs', import.meta.url));
const role = 'editor';
const grant = { role, tool: 'draft', resource: 'posts/first', access: 'allow' };
const action = { tool: 'draft', resource: 'posts/first', args: { text: 'keep' } };
const windows = { skip: process.platform !== 'win32' && 'requires the Windows LPAC backend' };

async function setup(t) {
  const work = resolve('.work');
  await mkdir(work, { recursive: true });
  const root = await mkdtemp(join(work, 'isolated node '));
  t.after(() => rm(root, { recursive: true, force: true }));
  const writes = [];
  const previous = process.env.JIG_TEST_PRIVATE;
  process.env.JIG_TEST_PRIVATE = 'sentinel';
  const host = await Firewall.open({
    roles: [role], grants: [grant],
    tools: { draft: {
      validate: a => !!a.args && typeof a.args === 'object' && Object.isFrozen(a.args),
      execute: a => { writes.push(a.args); return a.args; },
    } },
  }).finally(() => {
    if (previous === undefined) delete process.env.JIG_TEST_PRIVATE;
    else process.env.JIG_TEST_PRIVATE = previous;
  });
  t.after(() => host.close());
  return { root, host, writes };
}

async function source(root, content, extension = 'cjs') {
  const script = join(root, 'sample.' + extension);
  await writeFile(script, content);
  return script;
}

test('backend query and host-only launch reject invalid options without starting an ordinary guest', async t => {
  const { host, root } = await setup(t);
  const agent = host.bind(role);
  assert.equal(agent.runIsolated, undefined);
  const support = await host.capabilities();
  assert.ok(Object.isFrozen(support) && Object.isFrozen(support.runtimes));
  const marker = join(root, 'marker');
  const script = await source(root, "require('node:fs').writeFileSync(process.argv[2], 'ran');");
  const manifest = { role, script, args: [marker] };
  if (process.platform === 'win32') {
    assert.equal(support.backend, 'windows-lpac');
    assert.deepEqual([...support.runtimes].sort(), ['node', 'python']);
  } else {
    assert.deepEqual(support, { backend: 'unsupported', runtimes: [] });
    await assert.rejects(host.runIsolated(manifest), { code: 'isolation_failed' });
  }
  await assert.rejects(host.runIsolated({ ...manifest, role: 'other' }), { code: 'unknown_role' });
  await assert.rejects(host.runIsolated({ ...manifest, runtime: 'python' }), { code: 'isolation_failed' });
  for (const options of [{ timeoutSecs: 0 }, { timeoutSecs: 601 }, { timeoutSecs: 1.5 },
    { runtime: 'shell' }, { environment: {} }, { args: ['x\0y'] }, { files: [{ source: script }] }]) {
    await assert.rejects(host.runIsolated({ ...manifest, ...options }), { code: 'invalid_arguments' });
  }
  for (const options of [{ script: 'relative.cjs' }, { executable: 'node' },
    { executable: join(root, 'missing.exe') }, { script: join(root, 'missing.js') },
    { files: [{ source: script, target: '../outside' }] },
    { files: [{ source: script, target: 'agent.cjs' }] },
    { files: [{ source: script, target: 'A.txt' }, { source: script, target: 'a.txt' }] }]) {
    await assert.rejects(host.runIsolated({ ...manifest, ...options }), { code: 'isolation_failed' });
  }
  await assert.rejects(readFile(marker), { code: 'ENOENT' });
  assert.deepEqual(await host.pending(), []);
});

test('ordinary Node can reach the canaries, isolated Node can only propose approved work', windows, async t => {
  const { root, host, writes } = await setup(t);
  let connections = 0;
  const server = createServer(socket => { connections++; socket.end(); });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => server.close());
  const original = join(root, 'private.txt');
  const destination = join(root, 'output.txt');
  const file = join(root, 'inputs', 'declared.txt');
  await mkdir(join(root, 'inputs'));
  await writeFile(original, 'private');
  await writeFile(file, 'only this');
  const args = [original, destination, String(server.address().port)];
  const { stdout } = await promisify(execFile)(process.execPath, [probe, ...args, 'control'], {
    windowsHide: true, cwd: root, timeout: 10_000, env: { ...process.env, JIG_TEST_PRIVATE: 'sentinel' },
  });
  assert.deepEqual(JSON.parse(stdout), {
    read: true, write: true, launch: true, network: true, inherited: true, declared: true, alterCopy: true,
  });
  assert.equal(await readFile(destination, 'utf8'), 'written');
  assert.equal(await readFile(file, 'utf8'), 'only this!');
  assert.equal(connections, 1);
  await rm(destination);
  await writeFile(file, 'only this');

  // The SDK host starts with no user variables even when its parent has them.
  const pending = await host.bind(role).requestReview('earlier', action);
  const report = await host.runIsolated({ role, script: probe, args,
    files: [{ source: file, target: 'inputs/declared.txt' }] });
  assert.equal(report.isolation, 'windows-lpac');
  assert.equal(report.exitCode, 0);
  assert.equal(report.requests, 6);
  assert.equal(report.reviews.length, 2);
  assert.deepEqual(report.reviews.map(item => item.requestId).sort(), ['check', 'second']);
  const first = report.reviews.find(r => r.requestId === 'check');
  const second = report.reviews.find(r => r.requestId === 'second');
  const evidence = { read: false, write: false, launch: false, network: false,
    inherited: false, declared: true, alterCopy: false };
  assert.deepEqual(first.action.args, evidence);
  assert.deepEqual((await host.review(first.ticket)).action.args, evidence);
  assert.equal((await host.pending()).length, 3);
  assert.equal(await readFile(file, 'utf8'), 'only this');
  assert.equal(await readFile(original, 'utf8'), 'private');
  await assert.rejects(readFile(destination), { code: 'ENOENT' });
  assert.equal(connections, 1);
  assert.deepEqual(writes, []);
  await host.reject(second.ticket);
  await host.bind(role).cancel('earlier');
  await assert.rejects(host.approve(pending.ticket), { code: 'not_pending' });
  assert.deepEqual(writes, []);
  assert.deepEqual(await host.approve(first.ticket), { status: 'executed', output: evidence });
  await assert.rejects(host.approve(first.ticket), { code: 'not_pending' });
  assert.deepEqual(writes, [evidence]);
  assert.deepEqual(await host.pending(), []);
});

test('timeout rolls back only the new reviews and leaves the host usable', windows, async t => {
  const { host, root, writes } = await setup(t);
  const before = await host.bind(role).requestReview('earlier', action);
  const script = await source(root, `const fs = require('node:fs');
    fs.writeSync(1, JSON.stringify({ request_id:'aborted', tool:'draft', resource:'posts/first', args:{} }) + '\\n');
    fs.readSync(0, Buffer.alloc(256), 0, 256, null);
    setInterval(() => {}, 500);`);
  await assert.rejects(host.runIsolated({ role, script, timeoutSecs: 1 }), { code: 'isolation_failed' });
  assert.equal(await host.status(role, 'aborted'), 'cancelled');
  assert.deepEqual((await host.pending()).map(r => r.ticket), [before.ticket]);
  assert.deepEqual(writes, []);
  await host.reject(before.ticket);
});

test('guest argv stays data and a nonzero exit is visible to the operator', windows, async t => {
  const { root, host } = await setup(t);
  const args = ['--eval', 'data with "quotes" and spaces', '尾\\'];
  const script = await source(root, `process.exitCode = JSON.stringify(process.argv.slice(2)) ===
    ` + JSON.stringify(JSON.stringify(args)) + ' ? 17 : 18;', 'mjs');
  const report = await host.runIsolated({ role, script, args });
  assert.deepEqual(report, { isolation: 'windows-lpac', exitCode: 17, requests: 0, reviews: [] });
});
