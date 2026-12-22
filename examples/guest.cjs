// This file runs inside the sandbox, without any Jig package or host credentials.
const { readFileSync, readSync, writeSync } = require('node:fs');
const args = readFileSync('inputs/title.txt', 'utf8').trim();
const proposal = { request_id: 'guest-1', tool: 'draft', resource: 'posts/first', args };
writeSync(1, JSON.stringify(proposal) + '\n');
const byte = Buffer.alloc(1);
let line = '';
while (readSync(0, byte, 0, 1, null) === 1 && byte[0] !== 10) {
  if (line.length >= 1024) throw new Error('invalid host reply');
  line += String.fromCharCode(byte[0]);
}
const reply = JSON.parse(line);
if (reply.status !== 'pending' || Object.keys(reply).length !== 1) process.exitCode = 1;
