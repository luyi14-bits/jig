import assert from 'node:assert/strict';
import { Firewall } from '@jig-firewall/sdk';

// Replace this local client with the trusted application's MCP client.
const calls = [];
const client = {
  async callTool(request) {
    calls.push(request);
    return { saved: true };
  },
};

const host = await Firewall.open({
  roles: ['editor'],
  tools: {
    draft: {
      validate({ args }) {
        return args !== null && typeof args === 'object' && !Array.isArray(args)
          && Object.keys(args).length === 1 && Object.hasOwn(args, 'text')
          && typeof args.text === 'string' && args.text.trim().length > 0;
      },
      execute({ args }) {
        // Both the upstream tool name and the post ID are chosen by the host.
        return client.callTool({ name: 'save_post', arguments: { id: 'first', text: args.text } });
      },
    },
  },
  grants: [{ role: 'editor', tool: 'draft', resource: 'posts/first', access: 'review' }],
});

try {
  const adapter = host.mcp('editor', { save: { tool: 'draft', resource: 'posts/first' } });
  const pending = await adapter.call('post-2', {
    method: 'tools/call',
    params: { name: 'save', arguments: { text: 'hi' } },
  });
  assert.equal(pending.status, 'pending');
  const review = await host.review(pending.ticket);
  assert.deepEqual(review.action, { tool: 'draft', resource: 'posts/first', args: { text: 'hi' } });
  assert.deepEqual(calls, []);

  // Demo operator decision. Keep this step outside the agent's control.
  const result = await host.approve(review.ticket);
  assert.deepEqual(result, { status: 'executed', output: { saved: true } });
  await assert.rejects(host.approve(review.ticket), { code: 'not_pending' });
  assert.deepEqual(calls, [{ name: 'save_post', arguments: { id: 'first', text: 'hi' } }]);
  console.log(JSON.stringify({ status: result.status, calls }));
} finally {
  await host.close();
}
