import assert from 'node:assert/strict';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import type { BenchRun } from '../src/types.ts';

const dir = mkdtempSync(join(tmpdir(), 'gx10-mon-bench-detail-'));
process.env.DATA_FILE = join(dir, 'test.db');
const { Store } = await import('../src/db.ts');

const makeRun = (ts: number, extra: Partial<BenchRun> = {}): BenchRun => ({
  ts,
  endpoint: 'http://model.test',
  model: 'test-model',
  status: 'ok',
  promptTokens: 100,
  genTokens: 16,
  ttftMs: 250,
  prefillTps: 400,
  decodeTps: 80,
  enginePrefillTps: null,
  engineDecodeTps: null,
  clientPrefillTps: 400,
  clientDecodeTps: 80,
  engineMetrics: false,
  cacheHits: 0,
  ...extra,
});

test('putBench persists cliResult and history rows expose id/hasCli', () => {
  const store = new Store();
  store.putBench(makeRun(1000, { cliResult: { rounds: [{ round: 1, status: 'ok' }], summary: { successes: 1 } } }));
  store.putBench(makeRun(2000)); // no cliResult -> legacy-style row
  const page = store.benchHistory(1, 10);
  assert.equal(page.total, 2);
  const [newest, oldest] = page.rows;
  assert.equal(oldest.hasCli, true, 'row stored with cliResult reports hasCli');
  assert.equal(newest.hasCli, false, 'row stored without cliResult reports hasCli=false');
  assert.ok(typeof oldest.id === 'number' && oldest.id > 0, 'history rows carry a positive id');
  assert.notEqual(oldest.id, newest.id, 'ids differ between rows');
});

test('benchDetail returns the parsed cliResult round-trip', () => {
  const store = new Store();
  const payload = {
    config: { model: 'm1', rounds: 3, seed: 12648430 },
    rounds: [{ round: 1, measured: true, status: 'ok', ttft_s: 0.42 }],
    summary: { successes: 3, failures: 0 },
  };
  store.putBench(makeRun(3000, { cliResult: payload }));
  const page = store.benchHistory(1, 10);
  const row = page.rows.find((r) => r.hasCli);
  assert.ok(row, 'row with cli present');
  const detail = store.benchDetail(row!.id!);
  assert.deepEqual(detail, payload, 'detail survives JSON round-trip untouched');
});

test('benchDetail: missing id, legacy row, and corrupt JSON all yield undefined', () => {
  const store = new Store();
  store.putBench(makeRun(4000)); // legacy: cli_result stays NULL
  const page = store.benchHistory(1, 10);
  const legacyId = page.rows[0].id!;
  assert.equal(store.benchDetail(999999), undefined, 'unknown id -> undefined');
  assert.equal(store.benchDetail(legacyId), undefined, 'legacy NULL -> undefined');
  // Corrupt the JSON on purpose to prove parse failures are contained.
  (store as unknown as { db: { prepare(q: string): { run(...a: unknown[]): void } } })
    .db.prepare('UPDATE bench_runs SET cli_result = ? WHERE id = ?').run('{not json', legacyId);
  assert.equal(store.benchDetail(legacyId), undefined, 'corrupt JSON -> undefined (no throw)');
});

test('benchDetail rejects nothing at the store layer; server guards id validity', () => {
  const store = new Store();
  // Negative/zero ids simply miss the table — must not throw.
  assert.equal(store.benchDetail(0), undefined);
  assert.equal(store.benchDetail(-5), undefined);
});
