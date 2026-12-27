import assert from 'node:assert/strict';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import type { BenchRun } from '../src/types.ts';

const dir = mkdtempSync(join(tmpdir(), 'gx10-mon-pagination-'));
process.env.DATA_FILE = join(dir, 'test.db');
const { Store } = await import('../src/db.ts');

const makeRun = (ts: number, model: string): BenchRun => ({
  ts,
  endpoint: 'http://model.test',
  model,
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
});

test('bench history returns the requested page with totals', (t) => {
  const store = new Store();
  t.after(() => store.clearBench());
  for (let i = 0; i < 26; i++) store.putBench(makeRun(1_000 + i, `model-${i}`));

  const first = store.benchHistory(1, 10);
  assert.equal(first.total, 26);
  assert.equal(first.totalPages, 3);
  assert.equal(first.page, 1);
  assert.equal(first.limit, 10);
  assert.equal(first.rows.length, 10);
  assert.deepEqual(first.rows.map(row => row.model), [
    'model-25', 'model-24', 'model-23', 'model-22', 'model-21',
    'model-20', 'model-19', 'model-18', 'model-17', 'model-16',
  ]);

  const second = store.benchHistory(2, 10);
  assert.equal(second.rows.length, 10);
  assert.equal(second.rows[0].model, 'model-15');
  assert.equal(second.rows[9].model, 'model-6');

  const third = store.benchHistory(3, 10);
  assert.equal(third.rows.length, 6);
  assert.equal(third.rows[0].model, 'model-5');
  assert.equal(third.rows[5].model, 'model-0');
});

test('bench history clamps an out-of-range page and handles empty history', (t) => {
  const store = new Store();
  t.after(() => store.clearBench());
  for (let i = 0; i < 12; i++) store.putBench(makeRun(2_000 + i, `model-${i}`));

  const clamped = store.benchHistory(99, 10);
  assert.equal(clamped.page, 2);
  assert.equal(clamped.rows.length, 2);
  assert.deepEqual(clamped.rows.map(row => row.model), ['model-1', 'model-0']);

  store.clearBench();
  const empty = store.benchHistory(1, 10);
  assert.deepEqual(empty, { rows: [], page: 1, limit: 10, total: 0, totalPages: 0 });
});

test('bench history keeps identical timestamps in stable id order across pages', (t) => {
  const store = new Store();
  t.after(() => store.clearBench());
  for (let i = 0; i < 12; i++) store.putBench(makeRun(3_000, `model-${i}`));

  const first = store.benchHistory(1, 10);
  const second = store.benchHistory(2, 10);
  assert.deepEqual(first.rows.map(row => row.model), [
    'model-11', 'model-10', 'model-9', 'model-8', 'model-7',
    'model-6', 'model-5', 'model-4', 'model-3', 'model-2',
  ]);
  assert.deepEqual(second.rows.map(row => row.model), ['model-1', 'model-0']);
});
