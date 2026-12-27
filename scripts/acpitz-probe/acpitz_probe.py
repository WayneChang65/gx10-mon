#!/usr/bin/env python3
"""acpitz differential-load probe for gx10 (DGX Spark).

Purpose: the 7 acpitz thermal zones are firmware-labelled LNXTHERM:00..06 with
no location info. By applying *targeted, gentle* loads one subsystem at a time
and logging every sensor at 1 Hz, we can rank which zones respond to which
subsystem (CPU / NVMe / GPU-natural / WiFi) and label the dashboard cards.

Safety rules honoured:
  - stdlib only, nothing installed, no system config touched
  - CPU load runs at nice 19 (never starves the LLM backend)
  - NO active GPU load (backend owns the GPU); GPU busy spells are observed
    passively and used for correlation instead
  - NVMe write uses O_DIRECT into this temp dir only; file removed at exit
"""
import csv
import json
import multiprocessing
import os
import statistics
import subprocess
import threading
import time
from pathlib import Path

OUT = Path(__file__).parent
CSV_PATH = OUT / 'probe_samples.csv'
LOG_PATH = OUT / 'probe_events.jsonl'
NVME_FILE = OUT / 'nvme_probe.bin'

ZONES = sorted(Path('/sys/class/thermal').glob('thermal_zone*/temp'))
NVME_HW = Path('/sys/class/hwmon/hwmon1/temp1_input')   # name=nvme
WIFI_HW = Path('/sys/class/hwmon/hwmon2/temp1_input')  # name=mt7925_phy0
CPUFREQ = [Path(f'/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq') for i in range(20)]

def read_milli(p: Path):
    try:
        return int(p.read_text().strip())
    except Exception:
        return None

def gpu_sample():
    try:
        out = subprocess.run(
            ['nvidia-smi', '--query-gpu=utilization.gpu,temperature.gpu,power.draw',
             '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=5).stdout.strip()
        util, temp, power = [x.strip() for x in out.split(',')]
        return float(util), float(temp), float(power)
    except Exception:
        return None, None, None

STOP = threading.Event()
last_gpu = {'util': None, 'temp': None, 'power': None, 't': 0.0}

def sampler():
    with open(CSV_PATH, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['ts', 'phase'] + [f'z{i}' for i in range(len(ZONES))]
                   + ['nvme', 'wifi', 'gpu_util', 'gpu_temp', 'gpu_w', 'load1', 'cpu_mhz_avg'])
        while not STOP.is_set():
            row = [time.time(), phase_now[0]]
            row += [read_milli(z) for z in ZONES]
            row += [read_milli(NVME_HW), read_milli(WIFI_HW)]
            now = time.time()
            if now - last_gpu['t'] >= 2:
                u, t, p = gpu_sample()
                last_gpu.update(util=u, temp=t, power=p, t=now)
            row += [last_gpu['util'], last_gpu['temp'], last_gpu['power']]
            try:
                row.append(float(open('/proc/loadavg').read().split()[0]))
            except Exception:
                row.append(None)
            mhz = [read_milli(c) for c in CPUFREQ]
            mhz = [m for m in mhz if m]
            row.append(sum(mhz) / len(mhz) if mhz else None)
            w.writerow(row)
            f.flush()
            time.sleep(1.0)

def cpu_burn(stop_flag):
    os.nice(19)
    x = 0.0
    while not stop_flag.is_set():
        x += 1.000001

def event(msg, **kw):
    with open(LOG_PATH, 'a') as f:
        f.write(json.dumps({'ts': time.time(), 'msg': msg, **kw}) + '\n')

phase_now = ['init']

def run_phase(name, seconds, worker=None):
    phase_now[0] = name
    event('phase_start', phase=name, seconds=seconds)
    stop_flag = None
    procs = []
    if worker == 'cpu':
        stop_flag = multiprocessing.Event()
        procs = [multiprocessing.Process(target=cpu_burn, args=(stop_flag,)) for _ in range(20)]
        for p in procs:
            p.start()
    elif worker == 'nvme':
        # O_DIRECT write 1 GiB; buffered only in-kernel, real device traffic
        subprocess.Popen(['dd', 'if=/dev/zero', f'of={NVME_FILE}',
                          'bs=1M', 'count=1024', 'oflag=direct', 'status=none'])
    time.sleep(seconds)
    if stop_flag:
        stop_flag.set()
    for p in procs:
        p.join(timeout=10)
        if p.is_alive():
            p.kill()
    event('phase_end', phase=name)

def main():
    t0 = time.time()
    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    try:
        run_phase('baseline', 150)
        run_phase('cpu', 180, worker='cpu')
        run_phase('recover1', 150)
        run_phase('nvme', 120, worker='nvme')
        run_phase('recover2', 150)
    finally:
        STOP.set()
        time.sleep(1.5)
        if NVME_FILE.exists():
            NVME_FILE.unlink()
        event('done', total_s=round(time.time() - t0, 1))
        print(f'DONE {time.time()-t0:.0f}s -> {CSV_PATH}')

if __name__ == '__main__':
    main()
