import { JigError, type Json } from './types.js';

export function check(condition: unknown, code = 'invalid_arguments'): asserts condition {
  if (!condition) throw new JigError(code);
}

export function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function exact(value: unknown, ...keys: string[]): value is Record<string, unknown> {
  return record(value) && Object.keys(value).length === keys.length &&
    keys.every(key => Object.hasOwn(value, key));
}

// Snapshot JSON before queueing. JSON.stringify alone drops undefined, calls
// getters/toJSON, and silently converts some values (such as NaN) to null.
export function snapshot<T>(value: T): T {
  let budget = 1_048_576;
  function copy(input: unknown, depth: number): Json {
    check(depth <= 100);
    check(--budget >= 0, 'too_large');
    if (input === null || typeof input === 'boolean') return input;
    if (typeof input === 'string') {
      check(!/[\uD800-\uDFFF]/u.test(input));
      budget -= input.length;
      check(budget >= 0, 'too_large');
      return input;
    }
    if (typeof input === 'number') {
      check(Number.isFinite(input) && (!Number.isInteger(input) || Number.isSafeInteger(input)));
      return input === 0 ? 0 : input;
    }
    check(typeof input === 'object');
    const keys = Reflect.ownKeys(input);
    const array = Array.isArray(input);
    if (array) check(Object.getPrototypeOf(input) === Array.prototype && keys.length === input.length + 1 && keys.at(-1) === 'length');
    else check(Object.getPrototypeOf(input) === Object.prototype || Object.getPrototypeOf(input) === null);
    const pairs: [string, Json][] = [];
    for (const key of keys) {
      if (array && key === 'length') continue;
      check(typeof key === 'string' && (!array || key === String(pairs.length)));
      check(key !== '__proto__' && key !== 'prototype' && key !== 'constructor');
      const descriptor = Object.getOwnPropertyDescriptor(input, key);
      check(descriptor?.enumerable && 'value' in descriptor);
      check(!/[\uD800-\uDFFF]/u.test(key));
      budget -= key.length;
      pairs.push([key, copy(descriptor.value, depth + 1)]);
    }
    return Object.freeze(array ? pairs.map(([, v]) => v) : Object.fromEntries(pairs));
  }
  try {
    return copy(value, 0) as T;
  } catch (error) {
    if (error instanceof JigError) throw error;
    throw new JigError('invalid_arguments');
  }
}
