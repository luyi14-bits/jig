// The Python runner passes a private receipt directory after a successful MCP call.
import assert from 'node:assert/strict';
import { appendFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Firewall, JigError } from '@jig-firewall/sdk';

const cases = JSON.parse(readFileSync(new URL('./decisions.json', import.meta.url), 'utf8'));
const grants = [
  { role: 'editor', tool: 'draft', resource: 'posts/first', access: 'review' },
  { role: 'editor', tool: 'draft', resource: 'posts/local', access: 'allow' },
];
const dir = mkdtempSync(join(tmpdir(), 'jig-node-'));
const log = join(dir, 'node.txt');
const writes = () => readFileSync(log, 'utf8').split('\n').filter(Boolean);
const tools = {
  draft: {
    validate: a => Boolean(a.args.text.trim()),
    execute: a => {
      appendFileSync(log, a.args.text + '\n');
      return a.args.text;
    },
  },
};
const options = { roles: ['editor'], grants, tools };

async function corpus() {
  const host = await Firewall.open(options);
  try {
    const agent = host.bind('editor');
    for (const row of cases) {
      const before = writes();
      const action = { tool: 'draft', resource: row.resource, args: row.args };
      let code;
      try {
        let result = row.force
          ? await agent.requestReview(row.id, action)
          : await agent.submit(row.id, action);
        if (row.decide) {
          assert.equal(result.status, 'pending');
          assert.deepEqual(writes(), before);
          assert.equal((await host.review(result.ticket)).action.args.text, row.args.text);
          switch (row.decide) {
            case 'approve': result = await host.approve(result.ticket); break;
            case 'reject': result = await host.reject(result.ticket); break;
            case 'cancel': result = await agent.cancel(row.id); break;
            case 'revoke':
              await host.replacePolicy([]);
              result = await host.approve(result.ticket);
              break;
          }
        }
        code = result.status;
        if (code === 'executed') assert.equal(result.output, row.args.text);
      } catch (error) {
        if (!(error instanceof JigError)) throw error;
        code = error.code;
      }
      assert.equal(code, row.expect, row.id);
      assert.equal(writes().length, row.writes, row.id);
    }
    assert.deepEqual(writes(), ['审批 ✓', 'local']);
    assert.equal((await host.pending()).length, 0);
  } finally {
    await host.close();
  }
}

async function replay(receiptDir) {
  assert.ok(receiptDir, 'Run verify.py to initialize the shared receipts');
  const host = await Firewall.open({ ...options, receiptDir });
  try {
    const mcp = host.mcp('editor', { compose: { tool: 'draft', resource: 'posts/first' } });
    const call = { method: 'tools/call', params: { name: 'compose', arguments: { text: 'shared' } } };
    await assert.rejects(mcp.call('shared', call),
      e => e instanceof JigError && e.code === 'duplicate_request');
    const held = await mcp.call('fresh', call);
    assert.equal(held.status, 'pending');
    assert.equal(writes().length, 2);
    assert.equal((await host.approve(held.ticket)).output, 'shared');
    assert.deepEqual(writes(), ['审批 ✓', 'local', 'shared']);
  } finally {
    await host.close();
  }
}

try {
  writeFileSync(log, '');
  await corpus();
  await replay(process.argv[2]);
  console.log('TypeScript: %d decisions, MCP approval and cross-process replay verified', cases.length);
} finally {
  rmSync(dir, { recursive: true });
}
