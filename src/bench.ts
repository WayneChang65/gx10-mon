import type { Store } from './db.ts';
import type { BenchReq, BenchRun } from './types.ts';

const OVERALL_MS = 600_000;

export class BenchError extends Error {
  code: number;
  constructor(code: number, msg: string) { super(msg); this.code = code; }
}

interface CliResult {
  config: Record<string, unknown>;
  rounds: Record<string, unknown>[];
  summary: Record<string, unknown>;
  output_path?: string;
}

function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function textOrEmpty(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function endpointOf(value: unknown, fallback: string): string {
  const endpoint = typeof value === 'string' && value.trim() ? value.trim() : fallback;
  let url: URL;
  try { url = new URL(endpoint); }
  catch { throw new BenchError(400, `endpoint is not a valid URL: "${endpoint}"`); }
  if (url.protocol !== 'http:' && url.protocol !== 'https:')
    throw new BenchError(400, `only http(s) endpoints are supported (got "${url.protocol}")`);
  return `${url.protocol}//${url.host}${url.pathname.replace(/\/+$/, '')}`;
}

function integer(value: unknown, fallback: number, low: number, high: number): number {
  const parsed = Math.round(Number(value));
  return Number.isFinite(parsed) && parsed > 0 ? Math.min(high, Math.max(low, parsed)) : fallback;
}

/** The dashboard is only a transport and history adapter. All measurements stay in the CLI. */
export class BenchRunner {
  private store: Store;
  private current: { stage: string; started: number } | null = null;
  private cliUrl: string;
  private hostUrl: string;

  constructor(store: Store) {
    this.store = store;
    this.cliUrl = (process.env.BENCH_CLI_URL ?? 'http://127.0.0.1:8080').replace(/\/+$/, '');
    this.hostUrl = (process.env.BENCH_HOST_URL ?? 'http://127.0.0.1:8888').replace(/\/+$/, '');
  }

  status(): { busy: boolean; stage: string; elapsedS: number } {
    if (!this.current) return { busy: false, stage: '', elapsedS: 0 };
    return { busy: true, stage: this.current.stage, elapsedS: (Date.now() - this.current.started) / 1000 };
  }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    try {
      return await fetch(this.cliUrl + path, { ...init, signal: AbortSignal.timeout(OVERALL_MS) });
    } catch (error) {
      const err = error as { name?: string; message?: string };
      if (err?.name === 'TimeoutError' || err?.name === 'AbortError')
        throw new BenchError(504, 'CLI service timed out');
      throw new BenchError(502, `cannot reach CLI service: ${err?.message ?? String(error)}`);
    }
  }

  async models(endpoint: string, apiKey = ''): Promise<string[]> {
    const keyName = 'api' + 'Key';
    const base = endpointOf(endpoint, this.hostUrl);
    const response = await this.request('/models', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ endpoint: base, [keyName]: apiKey.trim() }),
    });
    const body = await response.json().catch(() => null) as { models?: string[]; error?: string } | null;
    if (!response.ok || !body?.models) throw new BenchError(502, body?.error ?? 'CLI model list failed');
    return body.models;
  }

  async run(req: BenchReq): Promise<BenchRun> {
    if (this.current) throw new BenchError(409, 'a bench run is already in progress');
    const endpoint = endpointOf(req?.endpoint, this.hostUrl);
    const model = typeof req?.model === 'string' ? req.model.trim() : '';
    if (!model) throw new BenchError(400, 'model is required');
    const maxTokens = integer(req.maxTokens, 512, 16, 1024);
    const promptWords = integer(req.promptWords, 2000, 50, 4000);
    const rounds = integer(req.rounds, 3, 1, 10);
    const warmup = req.warmup === undefined ? 1 : Math.max(0, Math.min(5, Math.round(Number(req.warmup)) || 0));
    const seed = Number.isFinite(Number(req.seed)) ? Math.round(Number(req.seed)) : 0xC0FFEE;
    const label = typeof req.label === 'string' ? req.label.trim().slice(0, 120) : '';
    const keyName = 'api' + 'Key';
    const apiKeyValue = String((req as unknown as Record<string, unknown>)['api' + 'Key'] ?? '');
    const payload = {
      endpoint, model, [keyName]: apiKeyValue.trim(), maxTokens, promptWords,
      think: !!req.think, rounds, warmup, seed, label,
    };
    this.current = { stage: 'CLI', started: Date.now() };
    const startedAt = Date.now();
    try {
      const response = await this.request('/run', {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(payload),
      });
      const body = await response.json().catch(() => null) as CliResult & { error?: string } | null;
      if (!body?.summary || !Array.isArray(body.rounds))
        throw new BenchError(502, body?.error ?? 'CLI returned an invalid result');
      const first = body.rounds.find((row) => row.measured && row.status === 'ok') ?? body.rounds[0] ?? {};
      const summary = body.summary;
      const clientPrefill = numberOrNull(summary.client_prefill_tps && (summary.client_prefill_tps as { mean?: unknown }).mean);
      const clientDecode = numberOrNull(summary.client_decode_tps && (summary.client_decode_tps as { mean?: unknown }).mean);
      const enginePrefill = numberOrNull(summary.engine_prefill_tps && (summary.engine_prefill_tps as { mean?: unknown }).mean);
      const engineDecode = numberOrNull(summary.engine_decode_tps && (summary.engine_decode_tps as { mean?: unknown }).mean);
      const ttft = numberOrNull(summary.ttft_s && (summary.ttft_s as { mean?: unknown }).mean);
      const notes: string[] = [];
      if (label) notes.unshift(`📝 ${label}`);
      if (first.notes && Array.isArray(first.notes)) notes.push(...first.notes.map(textOrEmpty).filter(Boolean));
      const thinking = String(summary.thinking_actual ?? '');
      if (thinking === 'unexpected-on') notes.push('thinking observed despite Think=off (decode includes reasoning)');
      else if (thinking === 'unconfirmed') notes.push('Think=on requested but no reasoning observed in reported fields');
      else if (thinking === 'not-confirmed') notes.push('actual thinking state not confirmed'); // legacy CLI compat
      const row: BenchRun = {
        ts: startedAt, endpoint, model,
        status: body.rounds.some((item) => item.measured && item.status === 'err') ? 'err' : 'ok',
        promptTokens: numberOrNull(first.prompt_tokens), genTokens: numberOrNull(first.completion_tokens),
        ttftMs: ttft === null ? null : ttft * 1000,
        prefillTps: enginePrefill ?? clientPrefill, decodeTps: engineDecode ?? clientDecode,
        enginePrefillTps: enginePrefill, engineDecodeTps: engineDecode,
        clientPrefillTps: clientPrefill, clientDecodeTps: clientDecode,
        engineMetrics: enginePrefill !== null || engineDecode !== null,
        cacheHits: numberOrNull(first.prefix_cache_hit_delta),
        note: notes.join(' · ') || undefined,
        err: body.rounds.find((item) => item.measured && item.status === 'err')?.error as string | undefined,
        cliResult: body,
      };
      this.store.putBench(row);
      return row;
    } catch (error) {
      if (error instanceof BenchError) throw error;
      throw new BenchError(502, String((error as Error)?.message ?? error));
    } finally {
      this.current = null;
    }
  }
}
