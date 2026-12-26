import assert from 'node:assert/strict';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { BenchRunner } from '../src/bench.ts';

const cliResult = () => ({
  config: {},
  rounds: [{
    measured: true, status: 'ok', prompt_tokens: 101, completion_tokens: 16,
    prefix_cache_hit_delta: null,
    notes: ['engine prefill speed unavailable: missing or invalid counters'],
  }],
  summary: {
    ttft_s: { mean: 0.25 }, client_prefill_tps: { mean: 404 },
    client_decode_tps: { mean: 80 }, engine_prefill_tps: { mean: null },
    engine_decode_tps: { mean: null }, thinking_actual: 'reported-fields',
  },
});

test('BenchRunner delegates measurement to CLI and preserves null engine speeds', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'gx10-mon-cli-'));
  process.env.DATA_FILE = join(dir, 'test.db');
  process.env.BENCH_CLI_URL = 'http://cli.test';
  const { Store } = await import('../src/db.ts');
  const runner = new BenchRunner(new Store());
  t.after(() => { delete process.env.DATA_FILE; delete process.env.BENCH_CLI_URL; });

  const originalFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  let requestBody: Record<string, unknown> | undefined;
  globalThis.fetch = async (_url, init) => {
    requestBody = JSON.parse(String(init?.body));
    return new Response(JSON.stringify(cliResult()), {
      status: 200, headers: { 'content-type': 'application/json' },
    });
  };

  const run = await runner.run({
    endpoint: 'http://127.0.0.1:8888', model: 'NemoChonk-Nano',
    maxTokens: 16, promptWords: 50, rounds: 1, warmup: 0, seed: 42,
  });
  assert.equal(run.status, 'ok');
  assert.equal(run.ttftMs, 250);
  assert.equal(run.clientPrefillTps, 404);
  assert.equal(run.clientDecodeTps, 80);
  assert.equal(run.enginePrefillTps, null);
  assert.equal(run.engineDecodeTps, null);
  assert.equal(run.prefillTps, 404);
  assert.equal(run.decodeTps, 80);
  assert.equal(requestBody?.rounds, 1);
  assert.equal(requestBody?.warmup, 0);
  assert.equal(requestBody?.seed, 42);
  assert.ok(run.cliResult);
});

test('BenchRunner reports CLI failures without inventing metrics', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'gx10-mon-cli-error-'));
  process.env.DATA_FILE = join(dir, 'test.db');
  process.env.BENCH_CLI_URL = 'http://cli.test';
  const { Store } = await import('../src/db.ts');
  const runner = new BenchRunner(new Store());
  t.after(() => { delete process.env.DATA_FILE; delete process.env.BENCH_CLI_URL; });
  const originalFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  globalThis.fetch = async () => new Response(JSON.stringify({ error: 'model unavailable' }), { status: 502 });
  await assert.rejects(
    runner.run({ endpoint: 'http://127.0.0.1:8888', model: 'missing' }),
    /model unavailable/,
  );
});
