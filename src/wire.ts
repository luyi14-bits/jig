import { spawn, type ChildProcessByStdio } from 'node:child_process';
import { tmpdir } from 'node:os';
import { isAbsolute } from 'node:path';
import type { Readable, Writable } from 'node:stream';
import { JigError } from './types.js';
import { check, record } from './json.js';

type Frame = Record<string, unknown>;
const MAX_OUT = 1024 * 1024;
const MAX_IN = 16 * MAX_OUT;

export function encode(frame: object): string {
  const line = JSON.stringify(frame) + '\n';
  check(Buffer.byteLength(line) <= MAX_OUT, 'too_large');
  return line;
}

// JSON.parse validates syntax but keeps the last occurrence of a repeated key.
// Scan the validated text for object keys, including escaped spellings.
function decode(bytes: Buffer): Frame {
  const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
  const frame: unknown = JSON.parse(text);
  check(record(frame));
  const objects: Set<string>[] = [];
  for (let i = 0; i < text.length; i++) {
    if (text[i] === '{') objects.push(new Set());
    else if (text[i] === '}') objects.pop();
    else if (text[i] === '"') {
      const start = i++;
      while (text[i] !== '"') {
        if (text[i] === '\\') i++;
        i++;
      }
      let next = i + 1;
      while (/\s/.test(text[next] ?? '')) next++;
      if (text[next] === ':') {
        const keys = objects.at(-1);
        const key: string = JSON.parse(text.slice(start, i + 1));
        check(keys && !keys.has(key));
        keys.add(key);
      }
    }
  }
  return frame;
}

// A single outstanding read enforces the request/callback handshake. Extra
// frames, including responses pipelined before the client replies, are fatal.
export class Wire {
  #child: ChildProcessByStdio<Writable, Readable, null>;
  #error?: JigError;
  #reader?: { resolve: (value: Frame) => void; reject: (error: JigError) => void };
  #chunks: Buffer[] = [];
  #length = 0;

  constructor(path: string | undefined, private readonly timeout: number) {
    check(typeof path === 'string' && isAbsolute(path) && !path.includes('\0'), 'unavailable');
    check(Number.isInteger(timeout) && timeout > 0 && timeout <= 2_147_483_647);
    const env: NodeJS.ProcessEnv = {};
    if (process.platform === 'win32') {
      check(/^(?:[a-z]:[\\/]|\\\\)/i.test(path) && /\.exe$/i.test(path), 'unavailable');
      env.SystemRoot = process.env.SystemRoot;
      // The trusted host stages the image here. It builds a separate guest environment.
      env.TEMP = env.TMP = tmpdir();
    }
    try {
      this.#child = spawn(path, [], { windowsHide: true, shell: false, env, stdio: ['pipe', 'pipe', 'ignore'] });
    } catch {
      throw new JigError('unavailable');
    }
    const disconnected = () => this.stop();
    // "exit" can precede the last reply still buffered on stdout.
    this.#child.on('error', disconnected).on('close', disconnected);
    this.#child.stdin.on('error', disconnected);
    this.#child.stdout.on('error', disconnected).on('end', disconnected)
      .on('data', (chunk: Buffer) => this.#accept(chunk));
  }

  get available(): boolean {
    return !this.#error && this.#child.exitCode === null && this.#child.signalCode === null;
  }

  stop(code = 'unavailable'): void {
    if (this.#error) return;
    this.#error = new JigError(code);
    this.#reader?.reject(this.#error);
    this.#reader = undefined;
    this.#chunks = [];
    this.#child.stdin.destroy();
    this.#child.stdout.destroy();
    if (this.#child.exitCode === null && !this.#child.killed) this.#child.kill();
  }

  #accept(chunk: Buffer): void {
    const end = chunk.indexOf(10);
    this.#length += chunk.length;
    if (!this.#reader || this.#length > MAX_IN || (end !== -1 && end !== chunk.length - 1)) {
      return this.stop('protocol_error');
    }
    this.#chunks.push(chunk);
    if (end < 0) return;
    try {
      const frame = decode(Buffer.concat(this.#chunks));
      this.#chunks = [];
      this.#length = 0;
      this.#reader.resolve(frame);
      this.#reader = undefined;
    } catch {
      this.stop('protocol_error');
    }
  }

  async send(line: string, minTimeout = 0): Promise<Frame> {
    if (this.#error) throw this.#error;
    const timer = setTimeout(() => this.stop(), Math.max(this.timeout, minTimeout));
    try {
      return await new Promise<Frame>((resolve, reject) => {
        this.#reader = { resolve, reject };
        this.#child.stdin.write(line, 'utf8', error => { if (error) this.stop(); });
      });
    } finally {
      clearTimeout(timer);
    }
  }
}
