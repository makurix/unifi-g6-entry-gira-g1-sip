"""
Load figures of the Raspberry Pi for the dashboard, read straight from /proc
and /sys (no extra dependency). Inside the container /proc/stat, /proc/meminfo
and the thermal zone show the values of the whole Pi; the process list shows
only the bridge's own processes - exactly the split the dashboard needs.

CPU values need two samples; sample() returns the change since the last call.
"""
from __future__ import annotations

import glob
import os
import shutil
import threading
import time

CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_KB = os.sysconf("SC_PAGE_SIZE") // 1024
MIN_INTERVAL = 0.8            # s - several dashboards polling share one sample

# vcgencmd get_throttled bits (firmware): now / since boot
THROTTLE_NOW = {0: "under-voltage", 1: "frequency capped", 2: "throttled", 3: "temperature limit"}
THROTTLE_PAST = {16: "under-voltage", 17: "frequency capped", 18: "throttled",
                 19: "temperature limit"}

# limits for the warning colour in the dashboard
WARN_CPU, WARN_CORE, WARN_MEM, WARN_TEMP, WARN_DISK = 85.0, 90.0, 90.0, 80.0, 90.0


def _read(path: str) -> str:
    with open(path) as f:
        return f.read()


def _cpu_times() -> dict[str, tuple[int, int]]:
    """{'cpu': (busy, total), 'cpu0': ..., ...} in clock ticks."""
    out = {}
    for line in _read("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            break
        name, *vals = line.split()
        v = [int(x) for x in vals[:8]]              # user nice system idle iowait irq softirq steal
        idle = v[3] + v[4]
        out[name] = (sum(v) - idle, sum(v))
    return out


def _meminfo() -> dict[str, int]:
    info = {}
    for line in _read("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            info[key] = int(parts[0])               # kB
    return info


def _label(comm: str, cmdline: str) -> str | None:
    if comm == "ffmpeg":
        if "Loopback,1," in cmdline or "lavfi" in cmdline:
            return "Talkback (FFmpeg)"
        if "-progress" in cmdline:
            return "Camera stream (FFmpeg)"
        return None                                  # short-lived preview grab
    if comm == "baresip":
        return "Panel 2 (Baresip)" if "/g2" in cmdline else "Panel 1 (Baresip)"
    if comm in ("uvicorn", "python", "python3") and "uvicorn" in cmdline:
        return "Dashboard"
    return None


def _processes() -> dict[tuple[int, int], tuple[str, int, int]]:
    """{(pid, start time): (label, cpu_ticks, rss_kb)} for the bridge's media processes.
    The start time tells a restarted process apart from an old one with the same pid."""
    procs = {}
    for stat_path in glob.glob("/proc/[0-9]*/stat"):
        pid = int(stat_path.split("/")[2])
        try:
            stat = _read(stat_path)
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            cmdline = _read(f"/proc/{pid}/cmdline").replace("\0", " ")
            label = _label(comm, cmdline)
            if not label:
                continue
            fields = stat[stat.rindex(")") + 2:].split()
            ticks = int(fields[11]) + int(fields[12])           # utime + stime
            started = int(fields[19])                           # starttime
            rss_kb = int(_read(f"/proc/{pid}/statm").split()[1]) * PAGE_KB
            procs[(pid, started)] = (label, ticks, rss_kb)
        except (OSError, ValueError, IndexError):
            continue                                 # process ended while reading
    return procs


def _temperature() -> float | None:
    try:
        return round(int(_read("/sys/class/thermal/thermal_zone0/temp")) / 1000, 1)
    except (OSError, ValueError):
        return None


def _throttle_path() -> str | None:
    for pattern in ("/sys/devices/platform/soc*/*firmware/get_throttled",
                    "/sys/devices/platform/*firmware/get_throttled",
                    "/sys/devices/platform/soc*/*/*firmware/get_throttled"):
        hits = glob.glob(pattern)
        if hits:
            return hits[0]
    return None


def _undervoltage_alarm() -> bool:
    """raspberrypi-hwmon: 1 while the supply voltage is too low."""
    for path in glob.glob("/sys/class/hwmon/hwmon*/in0_lcrit_alarm"):
        try:
            if _read(path).strip() == "1":
                return True
        except OSError:
            pass
    return False


def decode_throttled(raw: str) -> dict | None:
    try:
        bits = int(raw.strip(), 16)
    except ValueError:
        return None
    return {"now": [t for b, t in THROTTLE_NOW.items() if bits >> b & 1],
            "past": [t for b, t in THROTTLE_PAST.items() if bits >> b & 1]}


class SysStats:
    def __init__(self, data_dir: str = "/data") -> None:
        self.data_dir = data_dir
        self._t = 0.0
        self._cpu: dict[str, tuple[int, int]] = {}
        self._procs: dict[tuple[int, int], tuple[str, int, int]] = {}
        self._last: dict | None = None
        self._throttle = _throttle_path()
        # the dashboard and the call-load watcher sample from different threads
        self._lock = threading.Lock()

    def sample(self) -> dict | None:
        """Current load, or None if /proc is not readable (non-Linux test host)."""
        with self._lock:
            return self._sample()

    def _sample(self) -> dict | None:
        now = time.monotonic()
        if self._last is not None and now - self._t < MIN_INTERVAL:
            return self._last
        try:
            cpu, mem, procs = _cpu_times(), _meminfo(), _processes()
        except (OSError, ValueError):
            return None
        dt = now - self._t

        def pct(name: str) -> float | None:
            old = self._cpu.get(name)
            if not old or cpu[name][1] <= old[1]:
                return None
            return round(100 * (cpu[name][0] - old[0]) / (cpu[name][1] - old[1]), 1)

        cores = [n for n in cpu if n != "cpu"]
        core_pcts = [p for p in (pct(n) for n in cores) if p is not None]
        proc_list = []
        for key, (label, ticks, rss_kb) in procs.items():
            old = self._procs.get(key)
            share = (round(max(0.0, 100 * (ticks - old[1]) / CLK_TCK / dt), 1)
                     if old and dt > 0 else None)
            proc_list.append({"name": label, "cpu": share, "rss_mb": round(rss_kb / 1024)})
        proc_list.sort(key=lambda p: p["name"])

        total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
        swap_used = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
        try:
            disk = shutil.disk_usage(self.data_dir)
            disk_pct, disk_free_gb = round(100 * disk.used / disk.total, 1), round(disk.free / 1e9, 1)
        except OSError:
            disk_pct = disk_free_gb = None
        throttled = None
        if self._throttle:
            try:
                throttled = decode_throttled(_read(self._throttle))
            except OSError:
                pass
        if _undervoltage_alarm():
            throttled = throttled or {"now": [], "past": []}
            if "under-voltage" not in throttled["now"]:
                throttled["now"].append("under-voltage")
        try:
            load1 = float(_read("/proc/loadavg").split()[0])
        except (OSError, ValueError):
            load1 = None

        stats = {
            "cpu": pct("cpu"),                                   # % of all cores
            "core_max": max(core_pcts) if core_pcts else None,   # busiest single core
            "cores": len(cores),
            "load1": load1,
            "mem_pct": round(100 * (total - avail) / total, 1) if total else None,
            "mem_used_mb": round((total - avail) / 1024),
            "mem_total_mb": round(total / 1024),
            "swap_used_mb": round(swap_used / 1024),
            "temp_c": _temperature(),
            "throttled": throttled,
            "disk_pct": disk_pct,
            "disk_free_gb": disk_free_gb,
            "procs": proc_list,
        }
        stats["warnings"] = warnings(stats)
        self._t, self._cpu, self._procs, self._last = now, cpu, procs, stats
        return stats


def warnings(s: dict) -> list[str]:
    """Plain-language bottleneck hints for the dashboard."""
    w = []
    if (s.get("cpu") or 0) >= WARN_CPU:
        w.append("CPU almost fully used")
    elif (s.get("core_max") or 0) >= WARN_CORE:
        w.append("one CPU core is at its limit")
    if (s.get("mem_pct") or 0) >= WARN_MEM:
        w.append("memory almost full")
    if (s.get("temp_c") or 0) >= WARN_TEMP:
        w.append("CPU very hot - the Pi slows itself down above 80-85 °C")
    if (s.get("disk_pct") or 0) >= WARN_DISK:
        w.append("storage almost full")
    for flag in (s.get("throttled") or {}).get("now", []):
        w.append(f"firmware reports: {flag}")
    return w
