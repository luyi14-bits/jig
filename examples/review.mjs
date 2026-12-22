import assert from 'node:assert/strict';
import { Firewall } from '@jig-firewall/sdk';

const writes = [];
const host = await Firewall.open({
  roles: ['editor'],
  tools: {
    draft: {
      validate: ({ args }) => typeof args === 'string' && args.trim().length > 0,
      async execute({ args }) {
        writes.push(args);
        return args;
      },
    },
  },
  grants: [{ role: 'editor', tool: 'draft', resource: 'posts/first', access: 'review' }],
});

try {
  const agent = host.bind('editor');
  const request = await agent.submit('demo-1', { tool: 'draft', resource: 'posts/first', args: 'Hello' });
  assert.equal(request.status, 'pending');
  assert.deepEqual(writes, []);

  // In a real application the operator makes this decision in a trusted UI.
  const item = await host.review(request.ticket);
  assert.equal(item.action.args, 'Hello');
  const approved = await host.approve(item.ticket);
  assert.deepEqual(approved, { status: 'executed', output: 'Hello' });
  assert.deepEqual(writes, ['Hello']);
  console.log(JSON.stringify({ status: approved.status, writes }));
} finally {
  await host.close();
}
