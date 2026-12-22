# Jig TypeScript SDK 0.11.0

Jig checks an agent's tool call before its handler can run. The trusted Node.js
application owns the tool registry and the operator controls. A private Rust
process owns grants, request reservations, review tickets and execution state.
The package ships ESM and TypeScript declarations with no runtime npm dependencies.

## Set up

Use Node.js 20 or newer. Build the matching Rust host from the
[main branch](https://github.com/luyi14-bits/jig/tree/main) with
`cargo build --release -p jig-sdk-host`. Set `JIG_SDK_HOST` to the absolute
path of the resulting `jig-sdk-host` or `jig-sdk-host.exe` in the trusted
application environment, or pass `hostPath` to `Firewall.open`. Pin and protect
the executable and its directory. The SDK never downloads a binary.

From a checkout of the [TypeScript branch](https://github.com/luyi14-bits/jig/tree/sdk/typescript)
with the host path set, run

```sh
npm ci
npm test
npm pack
node examples/review.mjs
node examples/mcp.mjs
```

Install that tarball in your application with
`npm install /path/to/jig-firewall-sdk-0.11.0.tgz`. Use ESM imports.

## Require an operator decision

```ts
import { Firewall } from '@jig-firewall/sdk';

const host = await Firewall.open({
  roles: ['editor'],
  tools: {
    draft: {
      validate: ({ args }) => typeof args === 'string' && args.trim().length > 0,
      execute: async ({ args }) => args,
    },
  },
  grants: [{ role: 'editor', tool: 'draft', resource: 'posts/first', access: 'review' }],
});

try {
  const agent = host.bind('editor');
  const result = await agent.submit('req-1', {
    tool: 'draft', resource: 'posts/first', args: 'First draft',
  });
  if (result.status === 'pending') {
    const item = await host.review(result.ticket);
    // Present the full immutable item to the operator. This demo rejects it.
    await host.reject(item.ticket);
  }
} finally {
  await host.close();
}
```

[The runnable example](examples/review.mjs) checks for zero writes before
approval and exactly one after approval. In production, keep the host open
while waiting for the operator's decision.

| Interface | Behavior |
| --- | --- |
| `host.bind(role)` | Returns a frozen role-bound agent with only `submit`, `requestReview` and `cancel`. |
| `agent.submit(id, action)` | Resolves to `{status: 'executed', output}` or `{status: 'pending', ticket}`. Missing grants deny the action. |
| `agent.requestReview(id, action)` | Requires review even on an `allow` grant. It cannot grant a denied action. |
| `agent.cancel(id)` | Cancels a review still pending when Rust receives the call. FIFO ordering prevents cancellation from interrupting validation or execution already in progress. |
| `host.pending()`, `host.review(ticket)` | Return immutable snapshots with role, request ID, revision, ticket and action. |
| `host.approve(ticket)`, `host.reject(ticket)` | Consume a pending ticket. Approval revalidates the exact original action. |
| `host.replacePolicy(grants)` | Replaces all grants atomically and revokes outstanding reviews. |
| `host.status(role, id)` | Reads the current state in this host session. |
| `host.close()` | Drains prior operations and closes the child. Call in `finally`. |

## Route MCP tool calls

Run [the MCP example](examples/mcp.mjs) with `node examples/mcp.mjs`.
It uses a local client to check that no call reaches the tool before approval
and exactly one call reaches the fixed post after approval.

Register each public name with one fixed internal tool and resource. A route
uses the same policy, validation and review path as a direct submission.
This adapter accepts decoded `tools/call` requests and returns a Jig outcome.
The application owns transport, request IDs, operator interaction and JSON-RPC
response formatting.

```ts
import { Firewall } from '@jig-firewall/sdk';

const host = await Firewall.open({
  roles: ['editor'],
  tools: {
    compose: {
      validate: ({ args }) => !!args && typeof args === 'object' && 'text' in args
        && Object.keys(args).length === 1 && typeof args.text === 'string',
      execute: ({ args }) => args,
    },
  },
  grants: [{ role: 'editor', tool: 'compose', resource: 'posts/first', access: 'allow' }],
});

try {
  const adapter = host.mcp('editor', { draft: { tool: 'compose', resource: 'posts/first' } });
  const result = await adapter.call('req-2', {
    jsonrpc: '2.0', id: 7, method: 'tools/call',
    params: { name: 'draft', arguments: { text: 'First draft' } },
  });
  console.log(result);
} finally {
  await host.close();
}
```

The compact `{method, params}` form also works. Only `name` and optional object
`arguments` are accepted in `params`. Unknown names and extra fields fail
closed. The application must validate the argument schema and prevent arguments
from redirecting a tool to another resource.

## Trust boundary and failures

- Give a caller only its bound agent or MCP adapter. The host, privileged
  callbacks, executable path and private pipes must remain under trusted control.
  Arbitrary code in the same Node.js process can call OS APIs directly.
  Run untrusted executables in a separate, restricted process with OS isolation.
- Use pure validators. Handlers receive frozen JSON snapshots and can return
  JSON or promises. Use `null` for an empty result. Avoid side effects until
  `execute`. Limit execution to the exact authorized resource. Same-host calls
  from inside a callback fail with `reentrant_call`.
- Names start with an ASCII letter or digit and contain up to 64 ASCII letters,
  digits, underscores, dots or hyphens. Resources are slash-separated names
  up to 256 bytes. Arguments have a 256 KiB Rust limit. Each client frame,
  including callback results, must fit in 1 MiB. The client rejects non-finite
  numbers, unsafe integers, getters, sparse arrays, non-JSON objects, unpaired
  surrogates, keys `__proto__`, `constructor` and `prototype`, and nesting
  deeper than 100 levels.
- Request IDs are unique per role. The default ledger holds 4,096 claims.
  Set `capacity` to change the limit. Set `receiptDir` to an existing absolute
  private directory for durable ID reservations across sessions. Claims persist
  until operator cleanup. Pending actions are held in memory and expire after
  one hour. Restarting cannot restore them.
- Catch `JigError` and inspect `error.code`. Examples include `denied`,
  `duplicate_request`, `not_pending`, `invalid_arguments` and `tool_failed`.
  A malformed reply, disconnect or transport timeout permanently closes the
  session with `protocol_error` or `unavailable`. The per-response `timeoutMs`
  defaults to 30 seconds and excludes host callback time. Put suitable deadlines
  on your handlers. No automatic retry or local fallback occurs. If a handler
  ran before communication failed, reconcile the side effect before retrying.

## License

[MITNC-1.0](LICENSE) applies. SPDX identifier `LicenseRef-MITNC-1.0`.
