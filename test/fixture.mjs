// Deliberately broken private peer used only by the transport tests.
import { createInterface } from 'node:readline';

const scenario = process.argv[2];
const input = createInterface({ input: process.stdin });
let action;
for await (const line of input) {
  const { op, seq, action: submitted } = JSON.parse(line);
  const send = fields => process.stdout.write(JSON.stringify({ v: 1, seq, ...fields }) + '\n');
  if (op === 'init') {
    send({ event: 'result', status: 'ready', version: scenario === 'version' ? '0.10.0' : '0.11.0' });
  } else if (op === 'submit') {
    action = submitted;
    switch (scenario) {
      case 'stale': send({ event: 'validate', action, seq: seq - 1 }); break;
      case 'v': send({ v: 2, event: 'validate', action }); break;
      case 'early': send({ event: 'execute', action }); break;
      case 'unknown': send({ event: 'unknown', action }); break;
      case 'extra': send({ event: 'validate', action, role: 'editor' }); break;
      case 'duplicate':
        process.stdout.write('{"v":2,"\\u0076":1,"seq":2,"event":"validate","action":' + JSON.stringify(action) + '}\n');
        break;
      case 'utf8': process.stdout.write(Buffer.from([0xff, 10])); break;
      case 'oversize': process.stdout.write(' '.repeat(16 * 1024 * 1024 + 1)); break;
      case 'timeout': break;
      case 'disconnect': process.exit(0); break;
      case 'noCallback': send({ event: 'error', code: 'tool_failed' }); break;
      case 'fakeResult': send({ event: 'result', status: 'executed', output: true }); break;
      default: send({ event: 'validate', action });
    }
  } else if (op === 'validated') {
    if (scenario === 'altered') action.args = 'changed';
    send({ event: scenario === 'doubleValidate' ? 'validate' : 'execute', action });
  } else if (op === 'completed') {
    if (scenario === 'lateDenied' || scenario === 'wrongFailure') {
      send({ event: 'error', code: 'denied' });
    } else {
      send({ event: 'execute', action });
    }
  }
}
