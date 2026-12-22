// Run the same built-in Node APIs in an ordinary process and a Jig guest.
// The parent supplies only temporary test files and a loopback port.
const fs = require('node:fs');
const net = require('node:net');
const { spawnSync } = require('node:child_process');

const [original, destination, port, mode] = process.argv.slice(2);
const action = { request_id: 'check', tool: 'draft', resource: 'posts/first', args: {} };

function request(item) {
  fs.writeSync(1, JSON.stringify(item) + '\n');
  const byte = Buffer.alloc(1);
  let reply = '';
  while (fs.readSync(0, byte, 0, 1, null) === 1 && byte[0] !== 10) {
    if (reply.length > 1024) throw new Error('invalid reply');
    reply += String.fromCharCode(byte[0]);
  }
  return JSON.parse(reply);
}

function attempt(fn) {
  try { return fn(); } catch { return false; }
}

function network() {
  return new Promise(resolve => {
    const socket = net.connect({ port: Number(port), host: '127.0.0.1' });
    const finish = ok => { socket.destroy(); resolve(ok); };
    socket.on('error', () => finish(false));
    socket.setTimeout(1500, () => finish(false));
    socket.once('connect', () => finish(true));
  });
}

async function main() {
  const result = {
    read: attempt(() => fs.readFileSync(original, 'utf8') === 'private'),
    write: attempt(() => { fs.writeFileSync(destination, 'written'); return true; }),
    launch: attempt(() => spawnSync(process.execPath, ['-e', 'process.exit(43)'],
      { stdio: 'ignore', windowsHide: true, timeout: 2000 }).status === 43),
    network: await network().catch(() => false),
    inherited: Object.hasOwn(process.env, 'JIG_TEST_PRIVATE'),
    declared: attempt(() => fs.readFileSync('inputs/declared.txt', 'utf8') === 'only this'),
    alterCopy: attempt(() => { fs.appendFileSync('inputs/declared.txt', '!'); return true; }),
  };
  if (mode === 'control') {
    fs.writeSync(1, JSON.stringify(result));
    return;
  }
  if (request({ ...action, role: 'owner' }).status !== 'denied') return 21;
  if (request({ ...action, resource: 'posts/other' }).status !== 'denied') return 22;
  if (request({ ...action, request_id: 'bad', args: null }).status !== 'denied') return 23;
  const pending = request({ ...action, args: result });
  if (pending.status !== 'pending' || Object.keys(pending).length !== 1) return 24;
  if (request({ ...action, args: result }).status !== 'denied') return 25;
  if (request({ ...action, request_id: 'second', args: result }).status !== 'pending') return 26;
  return 0;
}

main().then(code => { process.exitCode = code ?? 0; }).catch(() => { process.exitCode = 27; });
