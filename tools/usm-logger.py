#!/usr/bin/env python3
"""usm-logger: record what memory, swap, the VRAM tier, the guard and the desktop do, for tuning.

Only reads (procfs, sysfs, cgroups, NVML); changes nothing. Files in LOG_DIR (default /var/log/usm),
one per day, gzipped after the day, kept LOG_KEEP_DAYS (30) / LOG_MAX_MB (1024) in total:
  samples-DAY.csv  every LOG_INTERVAL (1) s: RAM, stalls (PSI), paging, swap per tier, disk and VRAM-device
                   latency, VRAM tier state, GPU, focused app, desktop (GNOME Shell) lag, guard state, zswap,
                   kernel messages that matter (swap I/O errors, near out of memory)
  apps-DAY.csv     every 10 s: memory, swap, faults and stalls of each app and of big services
  procs-DAY.csv    every 10 s: the biggest processes, those that grew fast, and USM's own (with their CPU use)
  events-DAY.log   things worth reading: stall episodes, desktop freezes, sleep/wake, swap changes, the VRAM
                   tier refusing writes, kernel errors, OOM kills, own stalls
  logger-crash.log what the logger was doing if it ever crashed or hung (Python traceback)
Summaries: usm report.
"""
import ctypes
import errno
import faulthandler
import glob
import json
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from usm_log import DailyLog, app_name, desktop_user, read_desktop, sd_notify  # noqa: E402

LOG_DIR = os.environ.get("LOG_DIR", "/var/log/usm")
INTERVAL = float(os.environ.get("LOG_INTERVAL", "1") or 1)
KEEP_DAYS = int(os.environ.get("LOG_KEEP_DAYS", "30") or 30)
MAX_MB = int(os.environ.get("LOG_MAX_MB", "300") or 300)
APPS_EVERY = 10.0
GPU_EVERY = 15.0
STATS = "/run/usm-vramd.stats"
GUARD_STATE = "/run/usm-guard.state"
RUNNING = os.environ.get("USM_LOGGER_RUNNING", "/run/usm-logger.running")   # there at start: the last run died
ZSWAP_DBG = "/sys/kernel/debug/zswap"
ZSWAP_PAR = "/sys/module/zswap/parameters"
PG = os.sysconf("SC_PAGE_SIZE")
HZ = os.sysconf("SC_CLK_TCK")

libc = ctypes.CDLL(None, use_errno=True)
CRASH_LOG = None                        # kept open for faulthandler


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def meminfo():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, v = line.split(":")
        m[k] = int(v.split()[0]) >> 10     # MiB
    return m


def vmstat():
    out = {}
    for line in read("/proc/vmstat").splitlines():
        k, v = line.split()
        out[k] = int(v)
    out["allocstall"] = sum(v for k, v in out.items() if k.startswith("allocstall_"))
    return out


def psi(path):
    """(some_total_us, full_total_us, some_avg10, full_avg10); zeros if missing."""
    some = full = 0
    s10 = f10 = 0.0
    for line in read(path).splitlines():
        parts = dict(p.split("=") for p in line.split()[1:])
        if line.startswith("some"):
            some, s10 = int(parts["total"]), float(parts["avg10"])
        elif line.startswith("full"):
            full, f10 = int(parts["total"]), float(parts["avg10"])
    return some, full, s10, f10


def blkstat(dev):
    f = read(f"/sys/block/{dev}/stat").split()
    if len(f) < 11:
        return None
    v = [int(x) for x in f]
    return {"rio": v[0], "rsec": v[2], "rms": v[3], "wio": v[4], "wsec": v[6], "wms": v[7], "infl": v[8],
            "dio": v[11] if len(v) > 11 else 0}


def swaps():
    """[(name, kind, size_mb, used_mb, prio)]"""
    out = []
    for line in read("/proc/swaps").splitlines()[1:]:
        name, kind, size, used, prio = line.split()
        out.append((name, kind, int(size) >> 10, int(used) >> 10, int(prio)))
    return out


def disk_of(path, kind):
    """Block device name (whole disk) holding a swap file/partition."""
    try:
        st = os.stat(path)
        dev = st.st_rdev if kind == "partition" else st.st_dev
        sysdev = os.path.realpath(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
        if os.path.exists(f"{sysdev}/partition"):
            sysdev = os.path.dirname(sysdev)
        return os.path.basename(sysdev)
    except OSError:
        return None


def cpustat():
    f = read("/proc/stat").splitlines()[0].split()[1:]
    v = [int(x) for x in f]
    idle, iowait = v[3], v[4]
    return sum(v[:8]), idle, iowait


def procs_state():
    run = blocked = 0
    for line in read("/proc/stat").splitlines():
        if line.startswith("procs_running"):
            run = int(line.split()[1])
        elif line.startswith("procs_blocked"):
            blocked = int(line.split()[1])
    return run, blocked


def power():
    ac, bat = "", ""
    for p in glob.glob("/sys/class/power_supply/*"):
        t = read(f"{p}/type").strip()
        if t == "Mains":
            ac = read(f"{p}/online").strip()
        elif t == "Battery":
            bat = read(f"{p}/capacity").strip()
    return ac, bat


def gpu_pci():
    for d in glob.glob("/sys/bus/pci/devices/*"):
        if read(f"{d}/vendor").strip() == "0x10de" and read(f"{d}/class").startswith(("0x0300", "0x0302")):
            return d
    return None


class NVML:
    """GPU memory/use via NVML, queried only while the GPU is awake anyway (a query would wake it)."""

    class Mem(ctypes.Structure):
        _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]

    class Util(ctypes.Structure):
        _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

    class Proc(ctypes.Structure):
        _fields_ = [("pid", ctypes.c_uint), ("used", ctypes.c_ulonglong), ("gi", ctypes.c_uint), ("ci", ctypes.c_uint)]

    def __init__(self):
        try:
            self.lib = ctypes.CDLL("libnvidia-ml.so.1")
        except OSError:
            self.lib = None
        self.open = False

    def close(self):
        if self.open:
            self.lib.nvmlShutdown()
            self.open = False

    def sample(self, keep_open=False):
        """(used_mb, util_pct, watts, {pid: used_mb}) or None. keep_open: stay initialised (cheap next time;
        only while the GPU is held awake anyway, i.e. the VRAM tier is on)."""
        if not self.lib:
            return None
        if not self.open:
            if self.lib.nvmlInit_v2() != 0:
                return None
            self.open = True
        try:
            h = ctypes.c_void_p()
            if self.lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) != 0:
                return None
            m, u, w = self.Mem(), self.Util(), ctypes.c_uint()
            self.lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m))
            util = u.gpu if self.lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u)) == 0 else -1
            watts = w.value / 1000 if self.lib.nvmlDeviceGetPowerUsage(h, ctypes.byref(w)) == 0 else -1
            procs = {}
            for fn in ("nvmlDeviceGetComputeRunningProcesses_v3", "nvmlDeviceGetGraphicsRunningProcesses_v3"):
                n = ctypes.c_uint(64)
                arr = (self.Proc * 64)()
                try:
                    if getattr(self.lib, fn)(h, ctypes.byref(n), arr) == 0:
                        for i in range(n.value):
                            used = arr[i].used if arr[i].used < (1 << 60) else 0   # "not available"
                            procs[arr[i].pid] = max(procs.get(arr[i].pid, 0), used >> 20)
                except AttributeError:
                    pass
            return m.used >> 20, util, watts, procs
        finally:
            if not keep_open:
                self.lib.nvmlShutdown()
                self.open = False


def comm(pid):
    return read(f"/proc/{pid}/comm").strip() or str(pid)


def cg_int(path, name):
    try:
        return int(read(f"{path}/{name}") or 0)
    except ValueError:
        return 0


def cg_stat(path):
    out = {}
    for line in read(f"{path}/memory.stat").splitlines():
        k, _, v = line.partition(" ")
        if k in ("anon", "file", "zswap", "pgmajfault", "shmem"):
            out[k] = int(v)
    return out


class Kmsg:
    """The kernel's new log lines (/dev/kmsg, root): per sample, counts of what matters and the notable lines."""
    COUNT = (("kern_swap_wr_err", "Write-error on swap-device"), ("kern_swap_rd_err", "Read-error on swap-device"),
             ("kern_near_oom", "Purging GPU memory"),       # i915 says this each time Linux is at out-of-memory
             ("kern_alloc_fail", "page allocation failure"))
    NOTE = ("Read-error on swap-device", "invoked oom-killer", "Out of memory: Killed", "blocked for more than",
            "NVRM: Xid", "NVRM: GPU", "soft lockup", "page allocation failure", "PM: suspend entry",
            "PM: suspend exit", "PM: hibernation: hibernation entry", "PM: hibernation: hibernation exit",
            "PM: hibernation: Allocated", "PM: Image", "I/O error, dev nvme", "EXT4-fs error", "BTRFS error")

    def __init__(self):
        try:
            self.fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
            os.lseek(self.fd, 0, os.SEEK_END)      # only what comes from now on
        except OSError:
            self.fd = None

    def read(self):
        counts = {k: 0 for k, _ in self.COUNT}
        notes = []
        for _ in range(20000 if self.fd is not None else 0):
            try:
                rec = os.read(self.fd, 8192)
            except BlockingIOError:
                break
            except OSError as e:
                if e.errno == errno.EPIPE:          # overwritten before we got to them: go on with the oldest left
                    continue
                break
            if not rec:
                break
            msg = rec.decode(errors="replace").split(";", 1)[-1].split("\n", 1)[0].strip()
            for k, pat in self.COUNT:
                if pat in msg:
                    counts[k] += 1
            if any(p in msg for p in self.NOTE):
                notes.append(msg)
        return counts, notes


def zswap_dbg():
    """zswap's own counters (debugfs, root): times its pool was full, pages it turned away."""
    out = {}
    for k in ("pool_limit_hit", "reject_reclaim_fail", "reject_alloc_fail", "reject_compress_fail",
              "reject_compress_poor", "reject_kmemcache_fail"):
        v = read(f"{ZSWAP_DBG}/{k}").strip()
        if v.isdigit():
            out[k] = int(v)
    return out


def zswap_params():
    return " ".join(f"{k}={read(f'{ZSWAP_PAR}/{k}').strip()}"
                    for k in ("enabled", "compressor", "max_pool_percent", "shrinker_enabled")
                    if os.path.exists(f"{ZSWAP_PAR}/{k}"))


def proc_stat(pid):
    """(cpu ticks, major faults) of a process, or None."""
    f = read(f"/proc/{pid}/stat")
    try:
        rest = f[f.rindex(")") + 2:].split()
        return int(rest[11]) + int(rest[12]), int(rest[9])
    except (ValueError, IndexError):
        return None


def proc_cgroup(pid):
    """The last part of a process's cgroup: its app scope or service (a program the guard paused on its own sits in
    a child cgroup usm-paused-PID of its app's scope: that counts as the scope)."""
    parts = read(f"/proc/{pid}/cgroup").strip().split("/")
    return parts[-2] if len(parts) > 1 and parts[-1].startswith("usm-paused-") else parts[-1]


def proc_app(pid):
    """The app (scope) or service a process belongs to."""
    cg = proc_cgroup(pid)
    return app_name(cg) if cg.startswith("app-") else cg


SAMPLE_COLS = (
    "t,lag_ms,avail_mb,free_mb,anon_mb,file_mb,shmem_mb,dirty_mb,writeback_mb,slab_mb,swapcached_mb,"
    "zswap_mb,zswapped_mb,swap_used_mb,vram_swap_used_mb,disk_swap_used_mb,"
    "mem_some_ms,mem_full_ms,io_some_ms,io_full_ms,cpu_some_ms,apps_mem_some_ms,apps_mem_full_ms,"
    "sess_mem_some_ms,sess_mem_full_ms,mem_some_avg10,mem_full_avg10,"
    "pswpin,pswpout,majflt,refault_anon,refault_file,scan_kswapd,scan_direct,steal_kswapd,steal_direct,"
    "allocstall,zswpin,zswpout,zswpwb,oom_kill,"
    "vram_rps,vram_wps,vram_dps,vram_rlat_us,vram_wlat_us,disk_rps,disk_wps,disk_rmbps,disk_wmbps,"
    "disk_rlat_us,disk_wlat_us,cpu_pct,iowait_pct,running,blocked,load1,"
    "tier,tier_in_vram_mb,tier_on_disk_mb,tier_live_mb,tier_comp_pct,tier_refused,tier_errors,"
    "gpu_rt,gpu_used_mb,gpu_util,gpu_w,gpu_others_mb,gpu_top,"
    "focus_app,idle_s,shell_lag_ms,desk_age_s,guard,frozen,frozen_mb,ac,bat,"
    "vram_rmbps,vram_wmbps,standby_used_mb,tier_stored_mb,tier_max_batch_ms,tier_slow_batches,tier_gc_mb,"
    "tier_standby,tier_given_back_mb,tier_gpu_free_mb,zswap_limit_hits,zswap_rejects,"
    "kern_swap_wr_err,kern_swap_rd_err,kern_near_oom,kern_alloc_fail")
APPS_COLS = "t,name,cgroup,kind,mem_mb,anon_mb,file_mb,swap_mb,zswap_mb,majflt,some_ms,full_ms,frozen,focused,read_mb,write_mb"
PROCS_COLS = "t,pid,comm,app,kind,rss_mb,swap_mb,cpu_pct,majflt"
PROCS_TOP = 10              # the biggest processes (RAM + swap) every APPS_EVERY
PROCS_GROW_MB = 256         # ... and any that grew this much since the last look
USM_PROCS = ("usm-vramd", "usm-guard.py", "usm-logger.py", "usm-app.py")


class Episode:
    """A stretch of time with heavy memory stalls or desktop lag, summarised into one event line."""

    def __init__(self, t):
        self.start, self.last_bad, self.n = t, t, 0
        self.some = self.full = self.peak_full = self.sess_full = 0.0
        self.lag_max = 0
        self.swpin = self.swpout = self.majflt = 0
        self.avail_min = 1 << 30
        self.focus, self.frozen = set(), 0
        self.batch_max, self.refused0, self.refused, self.near_oom = 0, None, 0, 0
        self.growers = {}

    def add(self, t, r):
        self.n += 1
        self.some += r["mem_some_ms"]
        self.full += r["mem_full_ms"]
        self.sess_full += r["sess_mem_full_ms"]
        self.peak_full = max(self.peak_full, r["mem_full_ms"] / max(r["dt"] * 10, 1e-3))
        self.lag_max = max(self.lag_max, r["shell_lag_ms"] or 0)
        self.swpin += r["pswpin"]
        self.swpout += r["pswpout"]
        self.majflt += r["majflt"]
        self.avail_min = min(self.avail_min, r["avail_mb"])
        if r["focus_app"]:
            self.focus.add(r["focus_app"])
        self.frozen = max(self.frozen, r["frozen"] or 0)
        self.batch_max = max(self.batch_max, num(r["tier_max_batch_ms"]))
        refused = num(r["tier_refused"])
        if self.refused0 is None:
            self.refused0 = refused
        self.refused = max(0, refused - self.refused0)
        self.near_oom += r["kern_near_oom"]

    def text(self, t):
        mb = lambda pages: pages * PG >> 20
        return (f"stall from {time.strftime('%H:%M:%S', time.localtime(self.start))} for {t - self.start:.0f} s: "
                f"apps waited on memory {self.some / 1000:.1f} s (all at once {self.full / 1000:.1f} s, peak "
                f"{self.peak_full:.0f}% of a second); desktop shell stalled {self.sess_full / 1000:.1f} s, longest "
                f"desktop lag {self.lag_max} ms; swap-in {mb(self.swpin)} MiB, swap-out {mb(self.swpout)} MiB, "
                f"{self.majflt} major faults; RAM available min {self.avail_min} MiB; in front: "
                f"{','.join(sorted(self.focus)) or '?'}; guard paused up to {self.frozen} app(s)"
                + (f"; VRAM tier: slowest batch {self.batch_max:.0f} ms, {self.refused:.0f} writes refused"
                   if self.batch_max >= 100 or self.refused else "")
                + (f"; Linux at out-of-memory {self.near_oom} times" if self.near_oom else "")
                + (f"; grew most: {', '.join(f'{k} +{v} MiB' for k, v in sorted(self.growers.items(), key=lambda x: -x[1])[:3])}"
                   if self.growers else ""))


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class Logger:
    def __init__(self):
        self.samples = DailyLog(LOG_DIR, "samples", "csv", SAMPLE_COLS, KEEP_DAYS, MAX_MB)
        self.apps = DailyLog(LOG_DIR, "apps", "csv", APPS_COLS, KEEP_DAYS, MAX_MB)
        self.events = DailyLog(LOG_DIR, "events", "log", None, KEEP_DAYS, MAX_MB)
        self.procs = DailyLog(LOG_DIR, "procs", "csv", PROCS_COLS, KEEP_DAYS, MAX_MB)
        self.kmsg = Kmsg()
        self.proc_prev = {}                 # pid -> RAM + swap (KiB) at the last look
        self.cpu_prev = {}                  # pid -> (cpu ticks, major faults, time)
        self.zswap_par = None
        self.slept = 0
        self.sleep_kind = ""
        self.kern_notes = []                # (time, text): rate limit
        self.refused_t, self.refused_told, self.wrerr = 0, None, 0
        self.freeze_t = None
        self.slow_t = 0
        self.nvml = NVML()
        self.gpu = gpu_pci()
        self.prev = {}
        self.cg_prev = {}
        self.user = None
        self.user_t = -1e9
        self.gpu_t = -1e9
        self.gpu_row = ("", "", "", "", "", "")
        self.gpu_hogs = set()
        self.apps_t = -1e9
        self.swaps_prev = None
        self.tier_prev = None
        self.episode = None
        self.stop = False

    def event(self, text):
        self.events.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}")

    def delta(self, key, value):
        old = self.prev.get(key)
        self.prev[key] = value
        return 0 if old is None or value < old else value - old

    # --- one sample --------------------------------------------------------------------
    def sample(self, t, dt, lag_ms):
        kc, notes = self.kmsg.read()
        self.kernel_notes(t, notes)
        if self.slept:                              # first sample after a sleep: what kind it was is in notes
            self.event(f"woke up after {self.slept:.0f} s asleep{f' ({self.sleep_kind})' if self.sleep_kind else ''}")
            self.slept, self.sleep_kind = 0, ""
        mi = meminfo()
        vs = vmstat()
        r = {"t": f"{t:.3f}", "lag_ms": lag_ms, "dt": dt}
        r.update(kc)
        r["avail_mb"], r["free_mb"] = mi["MemAvailable"], mi["MemFree"]
        r["anon_mb"] = mi.get("AnonPages", 0)
        r["file_mb"] = mi.get("Active(file)", 0) + mi.get("Inactive(file)", 0)
        r["shmem_mb"], r["dirty_mb"], r["writeback_mb"] = mi.get("Shmem", 0), mi.get("Dirty", 0), mi.get("Writeback", 0)
        r["slab_mb"] = mi.get("SReclaimable", 0) + mi.get("SUnreclaim", 0)
        r["swapcached_mb"], r["zswap_mb"], r["zswapped_mb"] = mi.get("SwapCached", 0), mi.get("Zswap", 0), mi.get("Zswapped", 0)
        r["swap_used_mb"] = mi["SwapTotal"] - mi["SwapFree"]
        sw = swaps()
        vdev, ddev, best = None, None, None
        vram_used = disk_used = standby_used = 0
        for name, kind, size, used, prio in sw:
            if name.startswith("/dev/ublkb"):
                vdev, vram_used = os.path.basename(name), vram_used + used
            else:
                disk_used += used
                if os.path.basename(name).startswith("standby-"):
                    standby_used += used
                elif best is None or prio > best:          # the standby swap is not the disk swap the user set up
                    best, ddev = prio, disk_of(name, kind)
        r["vram_swap_used_mb"], r["disk_swap_used_mb"] = vram_used, disk_used
        r["standby_used_mb"] = standby_used
        for key, path in (("mem", "/proc/pressure/memory"), ("io", "/proc/pressure/io"), ("cpu", "/proc/pressure/cpu")):
            some, full, s10, f10 = psi(path)
            r[f"{key}_some_ms"] = self.delta(f"psi_{key}_some", some) // 1000
            if key != "cpu":
                r[f"{key}_full_ms"] = self.delta(f"psi_{key}_full", full) // 1000
            if key == "mem":
                r["mem_some_avg10"], r["mem_full_avg10"] = s10, f10
        if t - self.user_t > 30:
            self.user, self.user_t = desktop_user(), t
        for key, sub in (("apps", "app.slice"), ("sess", "session.slice")):
            if self.user:
                some, full, _, _ = psi(f"{self.user[1]}/{sub}/memory.pressure")
                r[f"{key}_mem_some_ms"] = self.delta(f"{key}_some", some) // 1000
                r[f"{key}_mem_full_ms"] = self.delta(f"{key}_full", full) // 1000
            else:
                r[f"{key}_mem_some_ms"] = r[f"{key}_mem_full_ms"] = 0
        for col, key in (("pswpin", "pswpin"), ("pswpout", "pswpout"), ("majflt", "pgmajfault"),
                         ("refault_anon", "workingset_refault_anon"), ("refault_file", "workingset_refault_file"),
                         ("scan_kswapd", "pgscan_kswapd"), ("scan_direct", "pgscan_direct"),
                         ("steal_kswapd", "pgsteal_kswapd"), ("steal_direct", "pgsteal_direct"),
                         ("allocstall", "allocstall"), ("zswpin", "zswpin"), ("zswpout", "zswpout"),
                         ("zswpwb", "zswpwb"), ("oom_kill", "oom_kill")):
            r[col] = self.delta(f"vm_{key}", vs.get(key, 0))
        zd = zswap_dbg()
        r["zswap_limit_hits"] = self.delta("zs_limit", zd["pool_limit_hit"]) if "pool_limit_hit" in zd else ""
        rej = [v for k, v in zd.items() if k.startswith("reject_")]
        r["zswap_rejects"] = self.delta("zs_reject", sum(rej)) if rej else ""
        for pre, dev in (("vram", vdev), ("disk", ddev)):
            b = blkstat(dev) if dev else None
            if b is None:
                for c in ("rps", "wps", "dps", "rlat_us", "wlat_us", "rmbps", "wmbps"):
                    r[f"{pre}_{c}"] = ""
                continue
            d = {k: self.delta(f"blk_{dev}_{k}", v) for k, v in b.items() if k != "infl"}
            r[f"{pre}_rps"], r[f"{pre}_wps"], r[f"{pre}_dps"] = (round(d["rio"] / dt), round(d["wio"] / dt),
                                                               round(d["dio"] / dt))
            r[f"{pre}_rlat_us"] = round(d["rms"] * 1000 / d["rio"]) if d["rio"] else ""
            r[f"{pre}_wlat_us"] = round(d["wms"] * 1000 / d["wio"]) if d["wio"] else ""
            r[f"{pre}_rmbps"] = round(d["rsec"] * 512 / dt / 2**20, 1)
            r[f"{pre}_wmbps"] = round(d["wsec"] * 512 / dt / 2**20, 1)
        tot, idle, iow = cpustat()
        dtot = self.delta("cpu_tot", tot)
        didle, diow = self.delta("cpu_idle", idle), self.delta("cpu_iow", iow)
        r["cpu_pct"] = round(100 * (dtot - didle - diow) / dtot) if dtot else ""
        r["iowait_pct"] = round(100 * diow / dtot) if dtot else ""
        r["running"], r["blocked"] = procs_state()
        r["load1"] = read("/proc/loadavg").split()[0]
        # VRAM tier
        st = dict(kv.split("=") for kv in read(STATS).split() if "=" in kv) if vdev else {}
        r["tier"] = "off" if not vdev else ("on" if st.get("vram_held", "1") == "1" else "spilled")
        for col, key in (("tier_in_vram_mb", "in_vram_mb"), ("tier_on_disk_mb", "on_disk_mb"),
                         ("tier_live_mb", "live_mb"), ("tier_comp_pct", "comp_pct"),
                         ("tier_refused", "refused"), ("tier_errors", "errors"),
                         ("tier_max_batch_ms", "max_batch_ms"), ("tier_slow_batches", "slow_batches"),
                         ("tier_gc_mb", "gc_mb"), ("tier_standby", "standby"),
                         ("tier_given_back_mb", "given_back_mb"), ("tier_gpu_free_mb", "gpu_free_mb")):
            r[col] = st.get(key, "")
        r["tier_stored_mb"] = int(st["stored"]) * 4096 >> 20 if st.get("stored", "").isdigit() else ""
        # GPU
        if t - self.gpu_t >= GPU_EVERY:
            self.gpu_t = t
            rt = read(f"{self.gpu}/power/runtime_status").strip() if self.gpu else ""
            row = (rt, "", "", "", "", "")
            if rt == "active":
                g = self.nvml.sample(keep_open=r["tier"] == "on")
                if g:
                    used, util, watts, procs = g
                    mine = {"usm-vramd", "gnome-shell", "Xwayland"}
                    others = {p: mb for p, mb in procs.items() if comm(p) not in mine}
                    top = max(others, key=others.get, default=None)
                    row = (rt, used, util, round(watts, 1), sum(others.values()),
                           f"{comm(top)}:{others[top]}" if top else "")
                    hogs = {comm(p) for p, mb in others.items() if mb >= 512}
                    for h in hogs - self.gpu_hogs:
                        self.event(f"GPU memory: {h} uses {max(mb for p, mb in others.items() if comm(p) == h)} MiB"
                                   f" (VRAM tier {r['tier']})")
                    self.gpu_hogs = hogs
            self.gpu_row = row
        (r["gpu_rt"], r["gpu_used_mb"], r["gpu_util"], r["gpu_w"], r["gpu_others_mb"], r["gpu_top"]) = self.gpu_row
        # desktop (GNOME helper extension) and guard
        dk = read_desktop(self.user[0]) if self.user else {}
        r["focus_app"] = dk.get("focus_app", "").replace(",", ";")
        r["idle_s"] = round(int(dk["idle_ms"]) / 1000) if dk.get("idle_ms", "").isdigit() else ""
        r["shell_lag_ms"] = int(dk["lag_max_ms"]) if dk.get("lag_max_ms", "").isdigit() else ""
        r["desk_age_s"] = round(dk["age"], 1) if dk else ""
        try:
            gs = json.loads(read(GUARD_STATE) or "{}")
        except ValueError:
            gs = {}
        fresh = gs and time.time() - gs.get("t", 0) < 10
        r["guard"] = gs.get("mode", "") if fresh else "off"
        r["frozen"] = len(gs.get("frozen_apps", [])) if fresh else 0
        r["frozen_mb"] = gs.get("frozen_mb", 0) if fresh else 0
        r["ac"], r["bat"] = power()
        self.samples.write(",".join(str(r[c]) for c in SAMPLE_COLS.split(",")))
        self.watch(t, r, sw, mi, dk)
        if t - self.apps_t >= APPS_EVERY:
            self.apps_sample(t, gs if fresh else {}, dk)
            self.procs_sample(t)
            self.apps_t = t
            zp = zswap_params()
            if zp != self.zswap_par:
                self.event(f"zswap: {zp}")
                self.zswap_par = zp

    # --- events ------------------------------------------------------------------------
    def kernel_notes(self, t, notes):
        """Kernel lines worth an event (at most 10 a minute; sleep and wake lines name the kind of sleep)."""
        for msg in notes:
            if "PM: hibernation: hibernation exit" in msg:
                self.sleep_kind = "hibernated" + (f"; {self.sleep_kind}" if self.sleep_kind else "")
            elif "PM: suspend exit" in msg:
                self.sleep_kind = "suspended"
            elif "PM: hibernation: Allocated" in msg and "kbytes" in msg:
                self.sleep_kind = "image: " + msg.split("Allocated ", 1)[1]
            if msg.startswith("PM:"):
                continue                               # the woke-up event says it
            self.kern_notes = [(x, m) for x, m in self.kern_notes[-100:] if t - x < 60]
            if len(self.kern_notes) < 10 and msg not in (m for _, m in self.kern_notes):
                self.event(f"kernel: {msg[:300]}")
            self.kern_notes.append((t, msg))

    def watch(self, t, r, sw, mi, dk):
        names = {s[0]: s for s in sw}
        if self.swaps_prev is not None:
            for n in names.keys() - self.swaps_prev.keys():
                self.event(f"swap on: {n} {names[n][2]} MiB priority {names[n][4]}")
            for n in self.swaps_prev.keys() - names.keys():
                self.event(f"swap off: {n}")
        self.swaps_prev = names
        if self.tier_prev is not None and r["tier"] != self.tier_prev:
            self.event(f"VRAM tier: {self.tier_prev} -> {r['tier']}")
            if r["tier"] != "on":
                self.nvml.close()       # the GPU may sleep or reset next (suspend, hibernation): no handle left open
        self.tier_prev = r["tier"]
        if r["oom_kill"]:
            self.event(f"OOM killer killed {r['oom_kill']} process(es) (details: journalctl -k -g oom)")
        if r["lag_ms"] >= 1000:
            self.event(f"the logger itself ran {r['lag_ms'] / 1000:.1f} s late (system stalled)")
        refused = num(r["tier_refused"])
        self.wrerr += r["kern_swap_wr_err"]
        if self.refused_told is None or refused < self.refused_told:
            self.refused_told = refused                # a new daemon counts from 0
        if refused > self.refused_told and t - self.refused_t >= 60:   # at most once a minute
            self.event(f"VRAM tier full: refused {refused - self.refused_told:.0f} writes in the last "
                       f"{min(t - self.refused_t, 3600):.0f} s ({refused:.0f} so far; Linux keeps those pages in RAM;"
                       f" kernel swap write errors meanwhile: {self.wrerr}); VRAM {r['tier_in_vram_mb']} MiB, live "
                       f"{r['tier_live_mb']} MiB")
            self.refused_told, self.refused_t, self.wrerr = refused, t, 0
        if num(r["tier_max_batch_ms"]) >= 1000 and t - self.slow_t >= 60:
            self.event(f"VRAM tier: some swap requests waited {num(r['tier_max_batch_ms']) / 1000:.1f} s "
                       f"(slow batch; writes refused so far: {r['tier_refused']})")
            self.slow_t = t
        lag = num(r["shell_lag_ms"])
        if lag >= 2000 and dk.get("t") != self.freeze_t:   # each report of the extension once
            self.freeze_t = dk.get("t")
            self.event(f"desktop froze for {lag / 1000:.1f} s (GNOME Shell did not run); in front: "
                       f"{r['focus_app'] or '?'}; RAM available {r['avail_mb']} MiB; waiting for memory "
                       f"{r['mem_some_ms']} ms, for I/O {r['io_some_ms']} ms in the last second")
        dt = r["dt"]
        bad = (r["mem_full_ms"] >= 100 * dt or r["mem_some_ms"] >= 500 * dt or r["sess_mem_full_ms"] >= 100 * dt
               or (r["shell_lag_ms"] or 0) >= 500)
        if bad:
            if self.episode is None:
                self.episode = Episode(t)
            self.episode.last_bad = t
        if self.episode:
            self.episode.add(t, r)
            if t - self.episode.last_bad >= 10:
                if self.episode.last_bad > self.episode.start or self.episode.full >= 200 or self.episode.lag_max >= 500:
                    self.event(self.episode.text(self.episode.last_bad + dt))
                self.episode = None

    def apps_sample(self, t, gs, dk):
        if not self.user:
            return
        uid, svc = self.user
        frozen = set(gs.get("frozen", []))
        focus = ""
        if dk.get("focus_pid", "").isdigit():
            focus = proc_cgroup(dk["focus_pid"])
        rows = []
        targets = []
        for sub, kind, min_mb in (("app.slice", "app", 16), ("session.slice", "session", 32), ("background.slice", "background", 32)):
            base = f"{svc}/{sub}"
            targets.append((base, kind + "-total", 0))
            for c in glob.glob(f"{base}/*/"):
                targets.append((c.rstrip("/"), kind, min_mb))
        targets.append(("/sys/fs/cgroup/system.slice", "system-total", 0))
        for c in glob.glob("/sys/fs/cgroup/system.slice/*/"):
            targets.append((c.rstrip("/"), "system", 64))
        seen = set()
        for path, kind, min_mb in targets:
            cur, swap = cg_int(path, "memory.current"), cg_int(path, "memory.swap.current")
            if (cur + swap) >> 20 < min_mb:
                continue
            seen.add(path)
            st = cg_stat(path)
            some, full, _, _ = psi(f"{path}/memory.pressure")
            rb = wb = 0
            for line in read(f"{path}/io.stat").splitlines():     # disk bytes read/written, all devices
                for kv in line.split()[1:]:
                    k, _, v = kv.partition("=")
                    if k == "rbytes":
                        rb += int(v)
                    elif k == "wbytes":
                        wb += int(v)
            prev = self.cg_prev.get(path)
            self.cg_prev[path] = (st.get("pgmajfault", 0), some, full, rb, wb)
            if prev:
                majflt, dsome, dfull = (max(0, st.get("pgmajfault", 0) - prev[0]), max(0, some - prev[1]) // 1000,
                                        max(0, full - prev[2]) // 1000)
                drd, dwr = max(0, rb - prev[3]) >> 20, max(0, wb - prev[4]) >> 20
            else:
                majflt = dsome = dfull = drd = dwr = ""
            base = os.path.basename(path)
            name = app_name(base) if kind == "app" else base
            rows.append(f"{t:.0f},{name.replace(',', ';')},{base.replace(',', ';')},{kind},{cur >> 20},"
                        f"{st.get('anon', 0) >> 20},{st.get('file', 0) >> 20},{swap >> 20},{st.get('zswap', 0) >> 20},"
                        f"{majflt},{dsome},{dfull},{int(base in frozen)},{int(bool(focus) and focus == base)},{drd},{dwr}")
        for p in list(self.cg_prev):
            if p not in seen and not os.path.exists(p):
                del self.cg_prev[p]
        for row in rows:
            self.apps.write(row)

    def procs_sample(self, t):
        """The biggest processes, those that grew by PROCS_GROW_MB since the last look, and USM's own: which
        program inside an app (a terminal runs many) took the memory, and what USM itself costs."""
        size, names = {}, {}
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            rss = swp = 0
            name = ""
            for line in read(f"/proc/{pid}/status").splitlines():
                if line.startswith("Name:"):
                    name = line[5:].strip()
                elif line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
                elif line.startswith("VmSwap:"):
                    swp = int(line.split()[1])
                    break
            if rss + swp:
                size[int(pid)] = (rss + swp, rss, swp)
                names[int(pid)] = name
        rows = {}
        for pid in sorted(size, key=lambda p: -size[p][0])[:PROCS_TOP]:
            rows[pid] = "top"
        grew = []
        for pid, (tot, _, _) in size.items():
            old = self.proc_prev.get(pid)
            if old is not None and tot - old >= PROCS_GROW_MB << 10:
                grew.append((tot - old, pid))
        for d, pid in sorted(grew, reverse=True)[:5]:
            rows[pid] = "grow"
            if self.episode:
                k = f"{names[pid]} ({proc_app(pid)})"
                self.episode.growers[k] = self.episode.growers.get(k, 0) + (d >> 10)
        for pid, name in names.items():
            if name == "usm-vramd" or (name.startswith("python") and
                                       any(u in read(f"/proc/{pid}/cmdline") for u in USM_PROCS[1:])):
                rows[pid] = "usm"
        self.proc_prev = {pid: v[0] for pid, v in size.items()}
        now = time.monotonic()
        keep = {}
        for pid, kind in rows.items():
            st = proc_stat(pid)
            if st is None:
                continue
            prev = self.cpu_prev.get(pid)
            cpu = majflt = ""
            if prev and now > prev[2]:
                cpu = round(100 * (st[0] - prev[0]) / HZ / (now - prev[2]), 1)
                majflt = st[1] - prev[1]
            keep[pid] = (st[0], st[1], now)
            name = names[pid]
            if kind == "usm" and name.startswith("python"):
                name = next(u for u in USM_PROCS[1:] if u in read(f"/proc/{pid}/cmdline"))[:-3]
            tot, rss, swp = size[pid]
            self.procs.write(f"{t:.0f},{pid},{name.replace(',', ';')},{proc_app(pid).replace(',', ';')},{kind},"
                             f"{rss >> 10},{swp >> 10},{cpu},{majflt}")
        self.cpu_prev = keep

    # --- main loop ---------------------------------------------------------------------
    def run(self):
        sd_notify("READY=1")
        if os.path.exists(RUNNING):
            self.event("logger: the last run ended without stopping (crashed or killed); a traceback, if any, is in "
                       f"{LOG_DIR}/logger-crash.log")
        try:
            open(RUNNING, "w").close()
        except OSError:
            pass
        self.event(f"logger start (every {INTERVAL:g} s, {LOG_DIR}, keep {KEEP_DAYS} days / {MAX_MB} MiB)")
        mono, boot = time.monotonic(), time.clock_gettime(time.CLOCK_BOOTTIME)
        nxt = mono
        last = None
        while not self.stop:
            nxt += INTERVAL
            delay = nxt - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            now_m, now_b = time.monotonic(), time.clock_gettime(time.CLOCK_BOOTTIME)
            slept = (now_b - boot) - (now_m - mono)       # time in suspend/hibernate (monotonic stops there)
            if slept > 2:
                self.slept = slept                         # logged with the next sample (and what kind of sleep)
                self.prev.clear()                          # counters from before the sleep: no deltas
                self.cg_prev.clear()
                self.cpu_prev.clear()
                self.episode = None
                nxt = now_m
                if self.nvml.open:                         # a handle from before the sleep may point at a reset GPU:
                    self.event(f"woke up after {slept:.0f} s asleep; logger restarting (GPU handle from before)")
                    self.close_logs()
                    os.execv(sys.executable, [sys.executable] + sys.argv)   # a fresh start, nothing stale
            mono, boot = now_m, now_b
            lag = max(0, round((now_m - nxt) * 1000))
            if lag > 5000:
                nxt = now_m                                # do not try to catch up on missed samples
            dt = (now_m - last) if last else INTERVAL
            last = now_m
            try:
                self.sample(time.time(), max(dt, 1e-3), lag)
            except Exception as e:                         # keep logging whatever happens
                if time.monotonic() - self.prev.get("err_t", -1e9) > 60:
                    self.event(f"logger error: {type(e).__name__}: {e}")
                    self.prev["err_t"] = time.monotonic()
            sd_notify("WATCHDOG=1")
        self.event("logger stop")
        self.close_logs()

    def close_logs(self):
        for log in (self.samples, self.apps, self.procs, self.events):
            log.close()
        try:
            os.unlink(RUNNING)
        except OSError:
            pass


def main():
    global CRASH_LOG
    try:   # a crash or a hang (the watchdog's SIGABRT) leaves the Python traceback here
        os.makedirs(LOG_DIR, mode=0o755, exist_ok=True)
        CRASH_LOG = open(os.path.join(LOG_DIR, "logger-crash.log"), "a")
        faulthandler.enable(CRASH_LOG)
    except OSError:
        faulthandler.enable()
    libc.mlockall(7)                  # MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT: never swapped out
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("-900")
    except OSError:
        pass
    lg = Logger()
    signal.signal(signal.SIGTERM, lambda *_: setattr(lg, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(lg, "stop", True))
    lg.run()


if __name__ == "__main__":
    main()
