#!/usr/bin/env python3
"""Correlate natural GPU activity with each zone (only baseline has GPU spells)."""
import csv, statistics
from pathlib import Path

rows = list(csv.DictReader(open(Path(__file__).parent / 'probe_samples.csv')))
cols = ['z%d' % i for i in range(7)]

def f(v):
    try: return float(v)
    except (TypeError, ValueError): return None

# Split baseline into GPU-busy (util>30) vs GPU-idle (util<5) windows; compare zone temps.
base = [r for r in rows if r['phase'] == 'baseline']
busy = [r for r in base if (f(r['gpu_util']) or 0) > 30]
idle = [r for r in base if (f(r['gpu_util']) or 0) < 5]
print(f'baseline GPU-busy samples: {len(busy)}  GPU-idle: {len(idle)}')
gt_b = [f(r['gpu_temp']) for r in busy if f(r['gpu_temp'])]
gt_i = [f(r['gpu_temp']) for r in idle if f(r['gpu_temp'])]
print(f'GPU temp busy {statistics.median(gt_b):.0f}C  idle {statistics.median(gt_i):.0f}C')
print('\nzone        gpu-busy   gpu-idle   delta  -> GPU-coupling')
for c in cols:
    b = [f(r[c])/1000 for r in busy if f(r[c])]
    i = [f(r[c])/1000 for r in idle if f(r[c])]
    if not b or not i:
        continue
    mb, mi = statistics.median(b), statistics.median(i)
    print(f'  {c:5}   {mb:7.1f}    {mi:7.1f}   {mb-mi:+5.1f}')
