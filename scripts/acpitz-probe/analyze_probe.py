#!/usr/bin/env python3
"""Analyse acpitz differential probe: per-zone response per load phase."""
import csv, statistics
from pathlib import Path

rows = list(csv.DictReader(open(Path(__file__).parent / 'probe_samples.csv')))
print('samples:', len(rows))
cols = ['z%d' % i for i in range(7)] + ['nvme', 'wifi']
phases = ['baseline', 'cpu', 'recover1', 'nvme', 'recover2']

def f(v):
    try: return float(v)
    except (TypeError, ValueError): return None

stats = {}
for ph in phases:
    sub = [r for r in rows if r['phase'] == ph]
    stats[ph] = {}
    for c in cols:
        vals = [f(r[c]) for r in sub if f(r[c]) is not None]
        vals = [v / 1000 for v in vals]
        stats[ph][c] = (statistics.median(vals), max(vals), len(vals))

base = {c: stats['baseline'][c][0] for c in cols}
print('\n== median(max) delta vs baseline, per phase ==')
hdr = f"{'col':6} {'base':>6} " + ' '.join(f'{ph:>22}' for ph in ('cpu', 'nvme'))
print(hdr)
for c in cols:
    line = f"{c:6} {base[c]:6.1f} "
    for ph in ('cpu', 'nvme'):
        med, mx, _ = stats[ph][c]
        line += f" +{med-base[c]:4.1f}(+{mx-base[c]:4.1f}) max{mx:5.1f}"
    print(line)

print('\n== GPU / load context per phase ==')
for ph in phases:
    sub = [r for r in rows if r['phase'] == ph]
    u = [f(r['gpu_util']) for r in sub if f(r['gpu_util']) is not None]
    t = [f(r['gpu_temp']) for r in sub if f(r['gpu_temp']) is not None]
    p = [f(r['gpu_w']) for r in sub if f(r['gpu_w']) is not None]
    l = [f(r['load1']) for r in sub if f(r['load1']) is not None]
    m = [f(r['cpu_mhz_avg']) for r in sub if f(r['cpu_mhz_avg']) is not None]
    g = (f"util {statistics.median(u):5.1f}/{max(u):5.1f}%  gpuT {statistics.median(t):3.0f}/{max(t):3.0f}C  "
         f"{statistics.median(p):5.1f}/{max(p):5.1f}W") if u else 'gpu n/a'
    print(f"  {ph:9} {g}  load1 {statistics.median(l):5.1f}/{max(l):5.1f}  mhz {statistics.median(m):6.0f}/{max(m):6.0f}")

# time-to-peak within cpu phase per zone + rise during first 60s of each load
print('\n== dynamics (cpu phase) ==')
cpu = [r for r in rows if r['phase'] == 'cpu']
t0 = min(float(r['ts']) for r in cpu)
for c in cols:
    seq = [(float(r['ts']) - t0, f(r[c]) / 1000) for r in cpu if f(r[c]) is not None]
    if not seq: continue
    pk = max(seq, key=lambda x: x[1])
    d = pk[1] - base[c]
    r60 = max(v for tt, v in seq if tt <= 60) - base[c]
    print(f"  {c:5} peak +{d:4.1f}C @t+{pk[0]:3.0f}s   rise@60s +{r60:4.1f}C")

print('\n== dynamics (nvme phase) ==')
nv = [r for r in rows if r['phase'] == 'nvme']
t0 = min(float(r['ts']) for r in nv)
for c in cols:
    seq = [(float(r['ts']) - t0, f(r[c]) / 1000) for r in nv if f(r[c]) is not None]
    if not seq: continue
    pk = max(seq, key=lambda x: x[1])
    d = pk[1] - base[c]
    r60 = max(v for tt, v in seq if tt <= 60) - base[c]
    print(f"  {c:5} peak +{d:4.1f}C @t+{pk[0]:3.0f}s   rise@60s +{r60:4.1f}C")
