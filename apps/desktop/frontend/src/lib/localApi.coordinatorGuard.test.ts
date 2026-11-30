/**
 * Recurrence guard: no coordinator call without the session bearer.
 */
import { describe, it, expect } from 'vitest';
import localApiSource from './localApi.ts?raw';

const OPT_OUT_MARKER = 'coordinator-bare-fetch-ok:';
const BARE_COORDINATOR_FETCH_RE =
  /(nativeFetch|timedFetch)\(\s*`\$\{coordinatorBase\(\)\}/;

describe('localApi coordinator call guard (static scan)', () => {
  it('every bare fetch to coordinatorBase() carries a documented opt-out', () => {
    const lines = localApiSource.split('\n');
    const violations: string[] = [];

    lines.forEach((line, i) => {
      if (!BARE_COORDINATOR_FETCH_RE.test(line)) return;
      const context = lines.slice(Math.max(0, i - 6), i + 1).join('\n');
      if (!context.includes(OPT_OUT_MARKER)) {
        violations.push(`localApi.ts:${i + 1}: ${line.trim()}`);
      }
    });

    expect(violations).toEqual([]);
  });
});
