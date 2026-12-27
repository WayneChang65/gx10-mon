# acpitz differential-load probe (gx10 / DGX Spark)

The seven `acpitz` thermal zones on the GB10 expose no firmware location
labels (all `LNXTHERM:00..06`) and NVIDIA never published the physical
mapping. These scripts identify each zone by **differential response**:
apply gentle targeted loads one subsystem at a time, log every sensor at
1 Hz, and rank which zones heat up under which subsystem.

## Run

```bash
python3 acpitz_probe.py      # ~12.5 min; writes probe_samples.csv + probe_events.jsonl
python3 analyze_probe.py     # per-phase deltas and rise dynamics per zone
python3 gpu_corr.py          # GPU-coupling via in-window A/B (busy vs idle samples)
```

No installation required (stdlib only), no system config touched.

## Safety design

- CPU load: 20 busy-loop processes at `nice 19` — never starves the LLM
  backend (which has absolute priority on this host).
- GPU: **never loaded actively** (the backend owns it). Natural GPU
  activity is recorded passively and correlated instead — the in-window
  busy-vs-idle comparison is drift-free and was the strongest evidence.
- NVMe: one 1 GiB `O_DIRECT` write into this directory only; the file is
  removed at exit.

## Findings (2026-12-27 run; statistical inference, not official)

| zone | inferred role | confidence |
|---|---|---|
| T0 | SoC overall (dual CPU+GPU coupling: +5.6 CPU / +14.5 GPU) | high |
| T1 | board edge (weak on both) | medium |
| T2 | CPU zone (strongest CPU rise +7.6) | high |
| T3 | board edge (weak on both) | medium |
| T4 | SoC/memory side (2nd strongest CPU +6.2) | medium-high |
| T5 | GPU power rail (GPU +14.5, zero CPU response) | high |
| T6 | GPU-side board temp (GPU +13.2, weak CPU) | medium |

Caveats: absolute deltas carry a whole-machine cooling drift if a natural
GPU spell overlaps the baseline — trust within-phase ranks and the
gpu_corr A/B table, not raw deltas. Re-run gpu_corr after heavy inference
sessions to strengthen the GPU-side conclusions.

The dashboard temperature card may label T0–T6 with these roles, marked
as *inferred*.
