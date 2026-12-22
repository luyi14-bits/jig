import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { Firewall } from '@jig-firewall/sdk';

const example = name => fileURLToPath(new URL(name, import.meta.url));
const writes = [];
const host = await Firewall.open({
  roles: ['worker'],
  tools: {
    draft: {
      validate: a => typeof a.args === 'string' && a.args.trim().length > 0,
      execute: a => { writes.push(a.args); return a.args; },
    },
  },
  grants: [{ role: 'worker', tool: 'draft', resource: 'posts/first', access: 'allow' }],
});
try {
  const support = await host.capabilities();
  if (!support.runtimes.includes('node')) throw new Error('No Node.js isolation backend');
  const report = await host.runIsolated({
    role: 'worker',
    script: example('guest.cjs'),
    files: [{ source: example('title.txt'), target: 'inputs/title.txt' }],
    timeoutSecs: 10,
  });
  assert.equal(report.exitCode, 0);
  assert.equal(report.requests, 1);
  assert.equal(report.reviews.length, 1);
  assert.deepEqual(writes, []);
  const [item] = report.reviews;
  assert.equal(item.action.args, 'A private draft');

  // In an application, a trusted operator reviews this exact snapshot.
  await host.approve(item.ticket);
  assert.deepEqual(writes, ['A private draft']);
  console.log(JSON.stringify({ isolation: report.isolation, requests: report.requests, writes }));
} finally {
  await host.close();
}
