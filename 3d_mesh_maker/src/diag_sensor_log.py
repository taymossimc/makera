"""Crash-diagnosis instrumentation: 1 Hz sensor log + kernel-message mirror, both fsync'ed line by line so the
last second before a hard power-off / freeze survives on disk.

  python src/diag_sensor_log.py sensors --out logs/diag/sensors.csv --abort-c 85 --kill-pattern refine_ultrashape
  python src/diag_sensor_log.py kmsg    --out logs/diag/kernel.log

`sensors` also acts as an external safety: if any SoC thermal zone or the GPU reaches --abort-c (or the GPU's
margin-to-limit drops to --min-margin-c), it SIGKILLs every process matching --kill-pattern and keeps logging
the cool-down.
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import signal
import subprocess
import sys
import time

NV_FIELDS = ("temperature.gpu,temperature.gpu.tlimit,power.draw,power.draw.instant,utilization.gpu,"
             "clocks_event_reasons.hw_slowdown,clocks_event_reasons.hw_thermal_slowdown,"
             "clocks_event_reasons.hw_power_brake_slowdown,clocks_event_reasons.sw_thermal_slowdown,"
             "clocks_event_reasons.sw_power_cap")
ZONE_NAMES = ["TSOC", "TS0E", "TS0P", "TS1E", "TS1P", "TGPU", "TUNC"]


def read_zones() -> list[float]:
    out = []
    for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*"), key=lambda p: int(re.findall(r"\d+$", p)[0])):
        try:
            with open(os.path.join(z, "temp")) as fh:
                out.append(int(fh.read().strip()) / 1000.0)
        except OSError:
            out.append(float("nan"))
    return out


def meminfo_gb() -> tuple[float, float]:
    free = avail = 0.0
    with open("/proc/meminfo") as fh:
        for line in fh:
            if line.startswith("MemFree:"):
                free = int(line.split()[1]) / 1048576
            elif line.startswith("MemAvailable:"):
                avail = int(line.split()[1]) / 1048576
    return free, avail


def job_progress(path: str | None) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - 600))
            tail = fh.read().decode("utf-8", "ignore")
        m = re.findall(r"(\d+)/(\d+) \[", tail)
        if m:
            return f"{m[-1][0]}/{m[-1][1]}"
        if "refined ->" in tail:
            return "done"
    except OSError:
        pass
    return ""


def pids_matching(pattern: str) -> list[int]:
    me = os.getpid()
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == me:
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                argv = fh.read().split(b"\0")
        except OSError:
            continue
        # only real python jobs: never the shells, timeouts or greps that merely mention the script name
        if not argv or b"python" not in os.path.basename(argv[0]):
            continue
        cmd = b" ".join(argv).decode("utf-8", "ignore")
        if "diag_sensor_log" in cmd or "mem_guard.py" in cmd:
            continue
        if any(p and p in cmd for p in pattern.split("|")):
            out.append(int(d))
    return out


class Thermostat:
    """Holds a job's temperature down by SIGSTOP/SIGCONT.  Fast loop (5 Hz) on the TGPU zone, slow inputs
    (GPU margin-to-limit, mean of the slow 'heatsink' zones) are fed in by the 1 Hz sensor loop."""

    def __init__(self, a):
        import threading
        self.a = a
        self.paused = False
        self.margin = 99.0
        self.slow = 0.0
        self.t_change = time.time()
        self.run_s = 0.0
        self.pause_s = 0.0
        self.n_pauses = 0
        self.lock = threading.Lock()
        self.dead = False
        self.signal_all(signal.SIGCONT)  # never inherit a job left stopped by a previous recorder
        threading.Thread(target=self.loop, daemon=True).start()

    def tgpu(self) -> float:
        try:
            with open("/sys/class/thermal/thermal_zone5/temp") as fh:
                return int(fh.read().strip()) / 1000.0
        except (OSError, ValueError):
            return float("nan")

    def signal_all(self, sig) -> list[int]:
        pids = pids_matching(self.a.kill_pattern)
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        return pids

    def loop(self):
        a = self.a
        last = time.time()
        while not self.dead:
            now = time.time()
            dt, last = now - last, now
            if self.paused:
                self.pause_s += dt
            else:
                self.run_s += dt
            t = self.tgpu()
            with self.lock:
                hot = (t >= a.pause_c) or (self.margin <= a.pause_margin_c) or (self.slow >= a.pause_slow_c)
                cool = (t <= a.resume_c) and (self.margin >= a.resume_margin_c) and (self.slow <= a.resume_slow_c)
                if not self.paused and hot:
                    if self.signal_all(signal.SIGSTOP):
                        self.paused = True
                        self.n_pauses += 1
                        self.t_change = now
                elif self.paused and cool and now - self.t_change >= a.min_pause_s:
                    self.signal_all(signal.SIGCONT)
                    self.paused = False
                    self.t_change = now
            time.sleep(0.2)

    def release(self):
        self.dead = True
        self.signal_all(signal.SIGCONT)


def run_sensors(a):
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    thermo = Thermostat(a) if a.thermostat else None
    fh = open(a.out, "a", buffering=1)
    header = ("time,epoch," + ",".join(ZONE_NAMES) + ",gpu_C,gpu_margin_C,gpu_W,gpu_W_inst,gpu_util,"
              "hw_slow,hw_therm_slow,hw_pwr_brake,sw_therm_slow,sw_pwr_cap,mem_free_GB,mem_avail_GB,load1,"
              "job_step,state,duty,event\n")
    if os.path.getsize(a.out) == 0:
        fh.write(header)
    proc = subprocess.Popen(["nvidia-smi", f"--query-gpu={NV_FIELDS}", "--format=csv,noheader,nounits", "-l", "1"],
                            stdout=subprocess.PIPE, text=True, bufsize=1)
    aborted = False
    low_margin_run = 0
    try:
        for line in proc.stdout:
            parts = [p.strip() for p in line.strip().split(",")]
            if len(parts) < 10:
                continue
            zones = read_zones()
            free, avail = meminfo_gb()
            try:
                gpu_c = float(parts[0])
                margin = float(parts[1])
            except ValueError:
                gpu_c, margin = float("nan"), float("nan")
            flags = ["1" if p.lower() == "active" else "0" for p in parts[5:10]]
            event = ""
            hottest = max([z for z in zones if z == z] + [gpu_c if gpu_c == gpu_c else -1])
            state, duty = "", ""
            if thermo is not None:
                slow = [zones[i] for i in (1, 3, 6) if i < len(zones) and zones[i] == zones[i]]  # TS0E, TS1E, TUNC
                with thermo.lock:
                    if margin == margin:
                        thermo.margin = margin
                    thermo.slow = sum(slow) / max(1, len(slow))
                state = "PAUSE" if thermo.paused else "RUN"
                tot = thermo.run_s + thermo.pause_s
                duty = f"{100.0 * thermo.run_s / tot:.0f}" if tot > 0 else ""
            # the margin sensor is a fast, spiky hot-spot reading: require it to stay low for 3 samples
            low_margin_run = low_margin_run + 1 if (margin == margin and margin <= a.min_margin_c) else 0
            if not aborted and (hottest >= a.abort_c or low_margin_run >= 3):
                victims = pids_matching(a.kill_pattern) if a.kill_pattern else []
                for pid in victims:
                    try:
                        os.kill(pid, signal.SIGKILL)
                        os.kill(pid, signal.SIGCONT)
                    except OSError:
                        pass
                event = f"THERMAL_ABORT hottest={hottest:.1f}C margin={margin:.0f}C killed={victims}"
                aborted = True
            with open("/proc/loadavg") as lf:
                load1 = lf.read().split()[0]
            row = [time.strftime("%H:%M:%S"), f"{time.time():.1f}"] + [f"{z:.1f}" for z in zones] + \
                  [f"{gpu_c:.0f}", f"{margin:.0f}", parts[2], parts[3], parts[4]] + flags + \
                  [f"{free:.1f}", f"{avail:.1f}", load1, job_progress(a.job_log), state, duty, event]
            fh.write(",".join(row) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        proc.terminate()
        if thermo is not None:
            thermo.release()


def run_kmsg(a):
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    fh = open(a.out, "a", buffering=1)
    proc = subprocess.Popen(["journalctl", "-k", "-f", "-n", "0", "-o", "short-precise", "--no-pager"],
                            stdout=subprocess.PIPE, text=True, bufsize=1)
    try:
        for line in proc.stdout:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        proc.terminate()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    s = sub.add_parser("sensors")
    s.add_argument("--out", required=True)
    s.add_argument("--abort-c", type=float, default=85.0)
    s.add_argument("--min-margin-c", type=float, default=8.0)
    s.add_argument("--kill-pattern", default="")
    s.add_argument("--job-log", default=None)
    s.add_argument("--thermostat", action="store_true", help="hold temperature down with SIGSTOP/SIGCONT")
    s.add_argument("--pause-c", type=float, default=72.0, help="pause when TGPU zone >= this")
    s.add_argument("--resume-c", type=float, default=60.0)
    s.add_argument("--pause-margin-c", type=float, default=20.0, help="pause when GPU margin-to-limit <= this")
    s.add_argument("--resume-margin-c", type=float, default=36.0)
    s.add_argument("--pause-slow-c", type=float, default=68.0, help="pause when mean of slow zones >= this")
    s.add_argument("--resume-slow-c", type=float, default=64.0)
    s.add_argument("--min-pause-s", type=float, default=2.0)
    k = sub.add_parser("kmsg")
    k.add_argument("--out", required=True)
    args = ap.parse_args()
    if args.mode == "sensors":
        run_sensors(args)
    else:
        run_kmsg(args)
