"""Memory safety for the DGX Spark's unified memory.

On this machine CPU RAM and GPU memory are one pool, CUDA only sees *MemFree* (page cache is not counted as
free for GPU allocations), and running the pool dry freezes the whole box instead of invoking the OOM killer.
Every heavy script in this project therefore calls `protect()` first, which:

  1. converts reclaimable page cache into genuinely free memory (anonymous "balloon" allocation, then release),
  2. caps this process's CUDA allocator so PyTorch raises a normal OOM error instead of starving the system,
  3. starts a watchdog thread that hard-exits this process if system headroom drops below a floor.
"""

from __future__ import annotations

import os
import sys
import threading
import time

GB = 1024 ** 3


def meminfo() -> dict:
    out = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) * 1024
    return out


def free_gb() -> float:
    return meminfo()["MemFree"] / GB


def available_gb() -> float:
    return meminfo()["MemAvailable"] / GB


def reclaim_page_cache(target_free_gb: float = 40.0, keep_available_gb: float = 14.0, step_gb: float = 1.0) -> float:
    """Turn page cache into free memory without root: touch anonymous memory until the kernel has evicted
    enough clean cache, then release it.  Never lets MemAvailable fall below `keep_available_gb`."""
    import numpy as np

    blocks = []
    held = 0.0
    while True:
        mi = meminfo()
        free = mi["MemFree"] / GB
        avail = mi["MemAvailable"] / GB
        if free + held >= target_free_gb or avail - step_gb < keep_available_gb:
            break
        blocks.append(np.ones(int(step_gb * GB), dtype=np.uint8))
        held += step_gb
    del blocks
    time.sleep(0.5)
    return free_gb()


def max_zone_temp_c() -> float:
    import glob
    hottest = -1.0
    for z in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(z) as fh:
                hottest = max(hottest, int(fh.read().strip()) / 1000.0)
        except (OSError, ValueError):
            pass
    return hottest


_PACE = {"paused_s": 0.0, "n": 0}


def thermal_pace(pause_c: float = 70.0, resume_c: float = 60.0,
                 zone: str = "/sys/class/thermal/thermal_zone5/temp") -> None:
    """Cooperative thermostat for our own GPU loops: call between work chunks (after a CUDA synchronize).
    If the GPU zone has reached `pause_c`, sleep here until it is back down to `resume_c`.

    An external SIGSTOP thermostat cannot interrupt GPU kernels that are already queued (a few seconds of
    queued 3-D convolutions took this machine from 70 C to 85 C), so heavy loops must pace themselves."""

    def read() -> float:
        try:
            with open(zone) as fh:
                return int(fh.read().strip()) / 1000.0
        except (OSError, ValueError):
            return -1.0

    if read() < pause_c:
        return
    t0 = time.time()
    while True:
        time.sleep(0.25)
        t = read()
        waited = time.time() - t0
        if t <= resume_c or (waited > 90.0 and t <= resume_c + 6.0) or waited > 600.0:
            break
    _PACE["paused_s"] += time.time() - t0
    _PACE["n"] += 1


def start_watchdog(min_available_gb: float = 9.0, log_path: str | None = None,
                   interval_s: float = 0.2, max_temp_c: float | None = None) -> threading.Thread:
    """Hard-exit this process if system-wide MemAvailable drops below `min_available_gb`."""

    def loop():
        last_log = 0.0
        peak_used = 0.0
        while True:
            mi = meminfo()
            avail = mi["MemAvailable"] / GB
            free = mi["MemFree"] / GB
            now = time.time()
            cuda_res = cuda_alloc = 0.0
            try:
                import torch
                if torch.cuda.is_available() and torch.cuda.is_initialized():
                    cuda_res = torch.cuda.memory_reserved() / GB
                    cuda_alloc = torch.cuda.memory_allocated() / GB
            except Exception:
                pass
            peak_used = max(peak_used, cuda_res)
            if log_path and now - last_log > 5.0:
                last_log = now
                with open(log_path, "a") as fh:
                    fh.write(f"{time.strftime('%H:%M:%S')} free={free:.1f} avail={avail:.1f} "
                             f"cuda_reserved={cuda_res:.1f} cuda_alloc={cuda_alloc:.1f}\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            if max_temp_c is not None:
                hot = max_zone_temp_c()
                if hot >= max_temp_c:
                    msg = f"\n[mem_guard] THERMAL ABORT pid {os.getpid()}: hottest zone {hot:.1f} C >= {max_temp_c:.0f} C\n"
                    try:
                        sys.stderr.write(msg)
                        sys.stderr.flush()
                        if log_path:
                            with open(log_path, "a") as fh:
                                fh.write(msg)
                                fh.flush()
                                os.fsync(fh.fileno())
                    finally:
                        os._exit(98)
            if avail < min_available_gb:
                msg = (f"\n[mem_guard] ABORTING pid {os.getpid()}: MemAvailable={avail:.1f} GB, MemFree={free:.1f} GB, "
                       f"cuda_reserved={cuda_res:.1f} GB (peak {peak_used:.1f}). Exiting to protect the system.\n")
                try:
                    sys.stderr.write(msg)
                    sys.stderr.flush()
                    if log_path:
                        with open(log_path, "a") as fh:
                            fh.write(msg)
                finally:
                    os._exit(99)
            time.sleep(interval_s)

    t = threading.Thread(target=loop, name="mem_guard", daemon=True)
    t.start()
    return t


def start_external_watchdog(min_available_gb: float = 9.0, max_temp_c: float | None = None,
                            log_path: str | None = None):
    """Same limits as `start_watchdog`, enforced from a SEPARATE process.

    The in-process thread cannot run while a C++ extension holds the GIL (cubvh distance queries starved it
    for 100 s), so jobs that spend long stretches inside such calls must also be watched from outside."""
    import subprocess
    cmd = [sys.executable, os.path.abspath(__file__), "--watch", str(os.getpid()),
           "--min-available-gb", str(min_available_gb)]
    if max_temp_c is not None:
        cmd += ["--max-temp-c", str(max_temp_c)]
    if log_path:
        cmd += ["--log", log_path]
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True)


def _watch_main(argv) -> None:
    import argparse
    import signal
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", type=int, required=True)
    ap.add_argument("--min-available-gb", type=float, default=9.0)
    ap.add_argument("--max-temp-c", type=float, default=None)
    ap.add_argument("--log", default=None)
    a = ap.parse_args(argv)

    def note(msg, loud=False):
        if loud or not a.log:
            sys.stderr.write(msg)
            sys.stderr.flush()
        if a.log:
            with open(a.log, "a") as fh:
                fh.write(msg)
                fh.flush()
                os.fsync(fh.fileno())

    last_log = 0.0
    while True:
        try:
            os.kill(a.watch, 0)
        except OSError:
            return  # the job is gone
        mi = meminfo()
        avail, free = mi["MemAvailable"] / GB, mi["MemFree"] / GB
        hot = max_zone_temp_c()
        now = time.time()
        if a.log and now - last_log > 5.0:
            last_log = now
            note(f"{time.strftime('%H:%M:%S')} [ext] free={free:.1f} avail={avail:.1f} hottest={hot:.1f}C\n")
        reason = None
        if avail < a.min_available_gb:
            reason = f"MemAvailable={avail:.1f} GB < {a.min_available_gb:.0f} GB"
        elif a.max_temp_c is not None and hot >= a.max_temp_c:
            reason = f"hottest zone {hot:.1f} C >= {a.max_temp_c:.0f} C"
        if reason:
            note(f"\n[mem_guard/ext] KILLING pid {a.watch}: {reason}\n", loud=True)
            try:
                os.kill(a.watch, signal.SIGKILL)
                os.kill(a.watch, signal.SIGCONT)
            except OSError:
                pass
            return
        time.sleep(0.2)


def protect(cuda_cap_gb: float | None = 30.0, min_available_gb: float = 9.0, target_free_gb: float | None = None,
            log_path: str | None = None, need_gb: float | None = None, prereserve_gb: float | None = None,
            max_temp_c: float | None = None, external: bool = False) -> None:
    """Call once at the top of any heavy job."""
    avail = available_gb()
    need = need_gb if need_gb is not None else (cuda_cap_gb or 0.0) + 6.0
    if avail < need + min_available_gb:
        raise SystemExit(f"[mem_guard] Refusing to start: need ~{need:.0f} GB + {min_available_gb:.0f} GB reserve, "
                         f"but only {avail:.1f} GB is available on this machine right now.")
    if target_free_gb is None:
        target_free_gb = need + 4.0
    before = free_gb()
    after = reclaim_page_cache(target_free_gb=target_free_gb, keep_available_gb=min_available_gb + 5.0)
    print(f"[mem_guard] MemFree {before:.1f} -> {after:.1f} GB (MemAvailable {available_gb():.1f} GB)", flush=True)
    if cuda_cap_gb:
        import torch
        total = torch.cuda.get_device_properties(0).total_memory / GB
        torch.cuda.set_per_process_memory_fraction(min(1.0, cuda_cap_gb / total), 0)
        print(f"[mem_guard] CUDA allocator capped at {cuda_cap_gb:.0f} GB of {total:.0f} GB", flush=True)
        if prereserve_gb:
            # Grab the whole pool now, while memory is genuinely free, and hand it to PyTorch's caching
            # allocator.  Later allocations are served from this pool instead of asking the driver for
            # pages at a moment when MemFree may be ~0 (which is what froze the machine).
            block = torch.empty(int(min(prereserve_gb, cuda_cap_gb - 0.5) * GB), dtype=torch.uint8, device="cuda")
            del block
            print(f"[mem_guard] pre-reserved {torch.cuda.memory_reserved() / GB:.1f} GB CUDA pool; "
                  f"MemAvailable now {available_gb():.1f} GB", flush=True)
    start_watchdog(min_available_gb=min_available_gb, log_path=log_path, max_temp_c=max_temp_c)
    if external:
        start_external_watchdog(min_available_gb=min_available_gb, max_temp_c=max_temp_c, log_path=log_path)


def drop_file_cache(path) -> None:
    """Evict a file we just finished reading from the page cache (no root needed for our own clean pages)."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except OSError:
        pass



if __name__ == "__main__":
    _watch_main(sys.argv[1:])
