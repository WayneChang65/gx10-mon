// 歷史存儲：SQLite 三級保留——原始 24h / 10s 聚合 7d / 60s 聚合 90d
import { DatabaseSync } from 'node:sqlite';
import { mkdirSync } from 'node:fs';
import { dirname } from 'node:path';
import { CFG } from './config.ts';
import type { Sample, AlertEvent, AlertKind, BenchRun, BenchHistoryPage } from './types.ts';

export class Store {
  private db: DatabaseSync;
  private insRaw: ReturnType<DatabaseSync['prepare']>;
  private insAgg: ReturnType<DatabaseSync['prepare']>;
  private ticks = 0;

  constructor() {
    mkdirSync(dirname(CFG.dataFile), { recursive: true });
    this.db = new DatabaseSync(CFG.dataFile);
    this.db.exec(`
      PRAGMA journal_mode = WAL;
      CREATE TABLE IF NOT EXISTS raw(
        ts INTEGER PRIMARY KEY, json TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS agg(
        bucket INTEGER PRIMARY KEY, step INTEGER NOT NULL, json TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS alerts(
        ts INTEGER PRIMARY KEY, kind TEXT, state TEXT, value REAL, msg TEXT);
      CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
      CREATE TABLE IF NOT EXISTS bench_runs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER, endpoint TEXT, model TEXT, status TEXT,
        prompt_tokens INTEGER, gen_tokens INTEGER, ttft_ms REAL,
        prefill_tps REAL, decode_tps REAL,
        engine_prefill_tps REAL, engine_decode_tps REAL,
        client_prefill_tps REAL, client_decode_tps REAL,
        engine_metrics INTEGER, cache_hits INTEGER, note TEXT, err TEXT,
        cli_result TEXT);`);
    // 舊庫遷移：bench-detail 功能新增 cli_result 欄（無此欄的老庫補上；新庫由 CREATE 直接帶）
    const benchCols = this.db.prepare('PRAGMA table_info(bench_runs)').all() as { name: string }[];
    if (!benchCols.some((col) => col.name === 'cli_result'))
      this.db.exec('ALTER TABLE bench_runs ADD COLUMN cli_result TEXT');
    this.insRaw = this.db.prepare('INSERT OR REPLACE INTO raw(ts, json) VALUES(?,?)');
    this.insAgg = this.db.prepare('INSERT OR REPLACE INTO agg(bucket, step, json) VALUES(?,?,?)');
    // 讀取上次記錄的原始間隔，若設定變過就重整對齊
    const meta = this.db.prepare('SELECT v FROM meta WHERE k=?').get('sampleMs') as { v: string } | undefined;
    if (!meta) this.db.prepare('INSERT INTO meta(k,v) VALUES(?,?)').run('sampleMs', String(CFG.sampleMs));
    else if (Number(meta.v) !== CFG.sampleMs) {
      this.db.exec('DELETE FROM raw; DELETE FROM agg;');
      this.db.prepare('UPDATE meta SET v=? WHERE k=?').run(String(CFG.sampleMs), 'sampleMs');
    }
  }

  putSample(s: Sample): void {
    this.insRaw.run(s.ts, JSON.stringify(s));
    this.ticks++;
    // 10s 聚合：每 10 秒桶（取桶內最後一個原始點為代表值）
    const aggJson = JSON.stringify(Store.slim(s));
    const b10 = Math.floor(s.ts / 10_000) * 10_000;
    if (s.ts % 10_000 < CFG.sampleMs) this.insAgg.run(b10, 10, aggJson);
    // 60s 聚合
    const b60 = Math.floor(s.ts / 60_000) * 60_000;
    if (s.ts % 60_000 < CFG.sampleMs) this.insAgg.run(b60, 60, aggJson);
    if (this.ticks % 300 === 0) this.prune();
  }

  prune(): void {
    this.db.exec(`
      DELETE FROM raw WHERE ts < (MAX(ts) FROM raw) - ${86_400_000};`
      .replace('(MAX(ts) FROM raw)', '(SELECT MAX(ts) FROM raw)'));
    this.db.exec(`DELETE FROM agg WHERE step=10 AND bucket < (SELECT MAX(bucket) FROM agg WHERE step=10) - ${7 * 86_400_000};
                  DELETE FROM agg WHERE step=60 AND bucket < (SELECT MAX(bucket) FROM agg WHERE step=60) - ${90 * 86_400_000};`);
  }

  /** 曲線圖瘦身：砍掉 procs（即時快照，歷史無意義）與 core 清單/頻率細節，約省 7 成體積 */
  private static slim(s: Sample): Sample {
    return {
      ts: s.ts, uptimeS: s.uptimeS, load: s.load,
      cpu: { totalPct: s.cpu.totalPct, groups: s.cpu.groups.map(g => ({ name: g.name, cores: [] as number[], usagePct: g.usagePct, curMHz: 0, maxMHz: 0 })) },
      mem: s.mem, gpu: s.gpu, temps: s.temps,
      disk: { usedPct: s.disk.usedPct, readMBs: s.disk.readMBs, writeMBs: s.disk.writeMBs, readIops: 0, writeIops: 0 },
      net: s.net,
      procs: { cpu: [], mem: [] },
    } as Sample;
  }

  history(range: string): Sample[] {
    const now = Date.now();
    const winMs: Record<string, number> = { '5m': 300_000, '1h': 3_600_000, '6h': 21_600_000, '24h': 86_400_000, '7d': 604_800_000, '90d': 7_776_000_000 };
    const w = winMs[range] ?? winMs['5m'];
    let q: { sql: string; args: [number] };
    // 5m/1h 用原始點；24h 用 10s 聚合；7d/90d 用 60s 聚合（前端圖表庫友好）
    if (w <= 3_600_000) q = { sql: 'SELECT json FROM raw WHERE ts >= ? ORDER BY ts', args: [now - w] };
    else if (w <= 86_400_000) q = { sql: 'SELECT json FROM agg WHERE step=10 AND bucket >= ? ORDER BY bucket', args: [now - w] };
    else q = { sql: 'SELECT json FROM agg WHERE step=60 AND bucket >= ? ORDER BY bucket', args: [now - w] };
    const rows = this.db.prepare(q.sql).all(...q.args) as { json: string }[];
    return rows.map(r => Store.slim(JSON.parse(r.json) as Sample));
  }

  putAlert(a: AlertEvent): void {
    this.db.prepare('INSERT INTO alerts(ts,kind,state,value,msg) VALUES(?,?,?,?,?)')
      .run(a.ts, a.kind, a.state, a.value, a.msg);
  }
  recentAlerts(limit = 50): AlertEvent[] {
    return (this.db.prepare('SELECT ts,kind,state,value,msg FROM alerts ORDER BY ts DESC LIMIT ?').all(limit) as unknown as AlertEvent[]).reverse();
  }
  lastAlertState(kind: AlertKind): AlertEvent | undefined {
    return this.db.prepare('SELECT ts,kind,state,value,msg FROM alerts WHERE kind=? ORDER BY ts DESC LIMIT 1').get(kind) as unknown as AlertEvent | undefined;
  }

  // ---- LLM Bench history (kept out of raw/agg prune; capped at 500 rows) ----
  putBench(r: BenchRun): void {
    this.db.prepare(`INSERT INTO bench_runs(
      ts,endpoint,model,status,prompt_tokens,gen_tokens,ttft_ms,
      prefill_tps,decode_tps,engine_prefill_tps,engine_decode_tps,
      client_prefill_tps,client_decode_tps,engine_metrics,cache_hits,note,err,cli_result)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`)
      .run(r.ts, r.endpoint, r.model, r.status, r.promptTokens, r.genTokens, r.ttftMs,
        r.prefillTps, r.decodeTps, r.enginePrefillTps, r.engineDecodeTps,
        r.clientPrefillTps, r.clientDecodeTps, r.engineMetrics ? 1 : 0, r.cacheHits,
        r.note ?? null, r.err ?? null, r.cliResult === undefined ? null : JSON.stringify(r.cliResult));
    this.db.exec('DELETE FROM bench_runs WHERE id NOT IN (SELECT id FROM bench_runs ORDER BY ts DESC LIMIT 500)');
  }

  // 逐輪明細：清單 API 不帶大 JSON，點開時按 id 單取（歷史 API 傳輸瘦身手法沿用）
  benchDetail(id: number): unknown | undefined {
    const row = this.db.prepare('SELECT cli_result FROM bench_runs WHERE id=?').get(id) as { cli_result: string | null } | undefined;
    if (!row || row.cli_result === null) return undefined;
    try { return JSON.parse(row.cli_result); } catch { return undefined; }
  }

  clearBench(): number {
    return Number(this.db.prepare('DELETE FROM bench_runs').run().changes);
  }

  benchHistory(page = 1, limit = 10): BenchHistoryPage {
    const total = Number((this.db.prepare('SELECT COUNT(*) AS n FROM bench_runs').get() as { n: number }).n);
    const totalPages = Math.ceil(total / limit);
    const safePage = totalPages === 0 ? 1 : Math.min(Math.max(page, 1), totalPages);
    const rows = this.db.prepare(
      'SELECT id,ts,endpoint,model,status,prompt_tokens,gen_tokens,ttft_ms,prefill_tps,decode_tps,' +
      'engine_prefill_tps,engine_decode_tps,client_prefill_tps,client_decode_tps,engine_metrics,cache_hits,note,err,' +
      '(cli_result IS NOT NULL) AS has_cli ' +
      'FROM bench_runs ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?')
      .all(limit, (safePage - 1) * limit) as Record<string, unknown>[];
    return {
      page: safePage,
      limit,
      total,
      totalPages,
      rows: rows.map((x) => ({
        id: Number(x.id),
        hasCli: Number(x.has_cli) === 1,
        ts: Number(x.ts), endpoint: String(x.endpoint), model: String(x.model),
        status: x.status === 'ok' ? 'ok' : 'err',
        promptTokens: x.prompt_tokens == null ? null : Number(x.prompt_tokens),
        genTokens: x.gen_tokens == null ? null : Number(x.gen_tokens),
        ttftMs: x.ttft_ms == null ? null : Number(x.ttft_ms),
        prefillTps: x.prefill_tps == null ? null : Number(x.prefill_tps),
        decodeTps: x.decode_tps == null ? null : Number(x.decode_tps),
        enginePrefillTps: x.engine_prefill_tps == null ? null : Number(x.engine_prefill_tps),
        engineDecodeTps: x.engine_decode_tps == null ? null : Number(x.engine_decode_tps),
        clientPrefillTps: x.client_prefill_tps == null ? null : Number(x.client_prefill_tps),
        clientDecodeTps: x.client_decode_tps == null ? null : Number(x.client_decode_tps),
        engineMetrics: !!x.engine_metrics,
        cacheHits: x.cache_hits == null ? null : Number(x.cache_hits),
        note: x.note == null ? undefined : String(x.note),
        err: x.err == null ? undefined : String(x.err),
      })),
    };
  }
}
