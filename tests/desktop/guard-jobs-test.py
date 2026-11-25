#!/usr/bin/env python3
"""Programs in terminal tabs (GUARD_TERMINAL_PROGRAMS): a test terminal app (app-usmtest-term, excluded) with 3 tabs,
each a real interactive bash on its own pseudo-terminal, and a test app outside it. Fake clock, pressure and memory
growth; real cgroups, freezing and job control. Run as root with the usm-guard service OFF: guard-jobs-test.py UID
  tab0: `sleep` in the foreground (grows 100 MB/s; nothing typed for an hour)
  tab1: a program reading the keyboard (40 MB/s; typed into just now) that started `sleep` in a session of its own
        (80 MB/s): together they are tab1's work, the program can't pause (typed into), what it started can
  tab2: two background jobs (30 MB/s each); the shell waits at its prompt
  usmtest-pf: an ordinary app swapping in 5000 pages/s, not growing
Checks: the fastest grower in a tab is paused on its own, not the terminal, its shells or the app swapping in; the
program reading the keyboard of a tab typed into keeps running, the work it started pauses; a shell's two jobs
pause together and the shell stays usable; no shell sees a stopped job and the job keeps the keyboard; typing into
the tab of a paused program that reads it lets it run; a program whose window is in front is not paused; leftovers
(after a crash) are let go by the service's thaw and by a guard start; off = nothing in the terminal is paused."""
import argparse, importlib.util, os, pwd, shutil, subprocess, sys, tempfile, time

UID = int(sys.argv[1])
USER = pwd.getpwuid(UID).pw_name
LIB = os.environ.get("USM_LIB", "/usr/local/lib/usm")
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, LIB)
spec = importlib.util.spec_from_file_location("guard", f"{LIB}/usm-guard.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
ENV = [f"XDG_RUNTIME_DIR=/run/user/{UID}", f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{UID}/bus"]
MB = 1 << 20


def user(*cmd, **kw):
    return subprocess.run(["runuser", "-u", USER, "--", "env", *ENV, *cmd], capture_output=True, text=True, **kw)


def scope_start(unit, *cmd):
    user("systemctl", "--user", "stop", unit)
    return subprocess.Popen(["runuser", "-u", USER, "--", "env", *ENV, "systemd-run", "--user", "--scope",
                             "--slice=app.slice", f"--unit={unit}", *cmd],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


D = tempfile.mkdtemp(prefix="usm-jobs-")
os.chmod(D, 0o777)
with open(f"{D}/tui.py", "w") as f:       # reads the keyboard; its work runs in a session of its own
    f.write("import subprocess, sys\nsubprocess.Popen(['sleep', '3601'], start_new_session=True)\n"
            "while sys.stdin.buffer.readline():\n    pass\n")
scope_start("app-usmtest-term.scope", "python3", f"{HERE}/fake-term.py", D, "3")
scope_start("app-usmtest-pf.scope", "sleep", "600")
for _ in range(100):
    if os.path.exists(f"{D}/ready"):
        break
    time.sleep(0.1)
TERM = int(open(f"{D}/ready").read())


def typed(k, text):
    fd = os.open(f"{D}/tab{k}.in", os.O_WRONLY | os.O_NONBLOCK)
    os.write(fd, text.encode())
    os.close(fd)


def out(k):
    return open(f"{D}/tab{k}.out", "rb").read().decode(errors="replace")


def children(pid):
    kids = []
    for p in os.listdir("/proc"):
        if p.isdigit():
            st = g.proc_stat(int(p))
            if st and st[0] == pid:
                kids.append((int(p), st[6]))
    return kids


time.sleep(0.5)
typed(0, "sleep 3600\n")
typed(1, f"python3 {D}/tui.py\n")
typed(2, "sleep 3602 &\nsleep 3603 &\n")
time.sleep(1.5)
shells = sorted(p for p, c in children(TERM) if c == "bash")
assert len(shells) == 3, children(TERM)
tab_of = {}
for k, sh in enumerate(shells):           # which shell is which tab: by its terminal
    tab_of[g.proc_stat(sh)[2]] = sh
ttys = sorted(tab_of)
sh0, sh1, sh2 = (tab_of[t] for t in ttys)
pts = [g.tty_path(t) for t in ttys]
job0 = next(p for p, c in children(sh0) if c == "sleep")
tui = next(p for p, c in children(sh1) if c.startswith("python"))
side = next(p for p, c in children(tui) if c == "sleep")
bg2 = sorted(p for p, c in children(sh2) if c == "sleep")
assert len(bg2) == 2, children(sh2)
time.sleep(2)                            # tab1's program reads typed input 2 s after it started
now = time.time()
for k, p in enumerate(pts):              # tab1 typed into just now, the others an hour ago
    os.utime(p, (now if k == 1 else now - 3600, os.stat(p).st_mtime))

clock = [1000.0]
g.time.monotonic = lambda: clock[0]
fake = {job0: (1024 * MB, 100 * MB), tui: (300 * MB, 40 * MB), side: (500 * MB, 80 * MB),
        bg2[0]: (300 * MB, 30 * MB), bg2[1]: (300 * MB, 30 * MB)}
real_mem = g.proc_mem
g.proc_mem = lambda pid, fields=("RssAnon:", "VmSwap:"): (
    int(fake[pid][0] + fake[pid][1] * (clock[0] - 1000)) if pid in fake and fields == ("RssAnon:", "VmSwap:")
    else real_mem(pid, fields))
fake_focus = {"focus_pid": str(TERM), "lag_max_ms": "0", "age": 0.0}      # the terminal is in front
g.read_desktop = lambda uid: dict(fake_focus)
a = argparse.Namespace(desktop=True, exclude="usmtest-term", min_app_mb=256, protect_desktop="1G", high_ticks=0,
                       trigger=0, pause_max=20.0, cooldown=15.0, recent=300.0, apps=None, protect=[], mode="full",
                       apps_high="auto", swap_dir=D, log=f"{D}/guard.csv", log_dir=None, keep_days=1, max_mb=10)
G = g.Guard(a)
G.swap_busy = True
G.apply_protection = lambda: None
G.audio_pids = lambda: set()
G.disk_busy = lambda: False
orig = G.eligible
G.eligible = lambda app: ((lambda r: None if r == "small" and app.name == "usmtest-pf" else r)(orig(app))
                          if app.name.startswith("usmtest-") else "not-a-test-app")   # usmtest-pf: a big app
G.find_user()
P = {"apps": 0.0}
G.psi.sample = lambda: P["apps"]
G.io_psi.sample = lambda: 0.0
G.sess_psi.sample = lambda: 0.0
pf_flt = [5000.0]
real_activity = g.App.activity
g.App.activity = lambda self, now: (real_activity(self, now), setattr(self, "flt_rate", pf_flt[0])
                                    if self.name == "usmtest-pf" else None)
ev = []
G.log = lambda action, app="", detail="": ev.append((clock[0] - 1000, action, app, detail)) \
    if action in ("freeze", "thaw", "thaw-leftover", "overload-nothing-to-pause", "error") else None
st = {}
res = []
check = lambda name, cond, info="": res.append((name, bool(cond), info))
G.discover()
SCOPE = next(x.path for x in G.apps.values() if x.name == "usmtest-term")
never = {TERM, sh0, sh1, sh2, tui}
frozen_ever = set()


def cg(pid):
    return open(f"/proc/{pid}/cgroup").read().strip().split("::", 1)[-1]


def ticks(seconds):
    for _ in range(int(seconds / g.TICK)):
        G.tick_desktop(st)
        for j in G.jobs.values():
            frozen_ever.update(j.pids())
        if open(f"{SCOPE}/cgroup.freeze").read().strip() != "0":
            frozen_ever.add("SCOPE")
        clock[0] += g.TICK


def freezes():
    return [e for e in ev if e[1] == "freeze"]


P["apps"] = 0.5
ticks(3.5)
f = freezes()
check("first: the fastest grower, the program in tab0, on its own", f and f[0][2].endswith(f"sleep ({job0})"), f[:1])
j0 = next(iter(G.jobs.values()), None)
child = f"{SCOPE}/{g.JOB_CG}{job0}"
check("it sits in a frozen child cgroup of the terminal's scope", cg(job0).endswith(f"/{g.JOB_CG}{job0}")
      and "frozen 1" in open(f"{child}/cgroup.events").read(), cg(job0))
G.write_state()
import json
check("usm status / the panel show it as paused", f and f[0][2] in json.load(open(g.STATE_FILE))["frozen_apps"],
      open(g.STATE_FILE).read())
typed(2, "echo alive-1\n")
time.sleep(1)
check("meanwhile the other tabs work (tab2 runs a command)", "alive-1" in out(2), out(2)[-200:])
ticks(3)
f = freezes()
check("second: tab1's work in a session of its own, not the program reading the keyboard (typed into)",
      len(f) >= 2 and f[1][2].endswith(f"sleep ({side})"), f[1:2])
check("at most 2 paused", len(G.jobs) <= 2, list(G.jobs))
ticks(17)                                # tab0's pause ends at the 20 s limit
th = [e for e in ev if e[1] == "thaw" and e[2].endswith(f"({job0})")]
check("tab0's program runs again at the time limit", th and "time-limit" in th[0][3], th[:1])
time.sleep(0.5)
check("back in the terminal's scope, child cgroup gone", cg(job0) == cg(sh0) and not os.path.exists(child), cg(job0))
check("no shell saw a stopped job", "Stopped" not in out(0) + out(1) + out(2), [out(k)[-120:] for k in range(3)])
check("tab0's program still has the keyboard (foreground job)", open(f"{D}/tab0.fg").read() == str(g.proc_stat(job0)[1]),
      (open(f"{D}/tab0.fg").read(), g.proc_stat(job0)[1]))
ticks(8)
f = freezes()
f2 = [e for e in f if any(e[2].endswith(f"({p}) +1") for p in bg2)]
check("tab2's two background jobs pause together (one pause, 2 programs)", f2, [e[2] for e in f])
j2 = next((j for j in G.jobs.values() if set(j.pids()) == set(bg2)), None)
check("... and only those (the shell stays in the scope)", j2 and cg(sh2) == cg(sh0), j2 and j2.pids())
typed(2, "echo alive-2\n")
time.sleep(1)
ticks(1)
check("the shell of tab2 stays usable, and typing there does not end its jobs' pause",
      "alive-2" in out(2) and j2 and j2.root in G.jobs, out(2)[-120:])
P["apps"] = 0.0
ticks(4)
left_cgs = lambda: [x for x in os.listdir(SCOPE) if x.startswith(g.JOB_CG)]
check("all run again once the pressure settled, no child cgroup left", not G.jobs and not left_cgs(), left_cgs())
ticks(20)                                # cooldowns pass
n = len(ev)
P["apps"] = 0.5
ticks(3.5)
f = [e for e in ev[n:] if e[1] == "freeze"]
check("tab0's program paused again", f and f[0][2].endswith(f"({job0})"), f[:1])
typed(0, "x\n")                          # typed into its tab: it reads the keyboard there
time.sleep(0.3)
ticks(0.5)
th = [e for e in ev[n:] if e[1] == "thaw" and e[2].endswith(f"({job0})")]
check("typing into its tab lets it run at once", th and "typed-into" in th[0][3], th[:1])
P["apps"] = 0.0
ticks(30)
for x in list(G.jobs.values()):
    G.resume(x, "test", clock[0])
G.job_cooldown = {}
fake_focus["focus_pid"] = str(side)      # tab1's work has a window, in front
os.utime(pts[1], (time.time() - 3600, os.stat(pts[1]).st_mtime))
n = len(ev)
P["apps"] = 0.5
ticks(3.5)
f = [e for e in ev[n:] if e[1] == "freeze"]
check("a program whose window is in front is not paused (the next grower is)", f and not f[0][2].endswith(f"({side})")
      and not any(e[2].endswith(f"({side})") for e in f), [e[2] for e in f])
P["apps"] = 0.0
ticks(4)
fake_focus["focus_pid"] = str(TERM)
check("never paused: the terminal, its shells, the program reading tab1's keyboard (typed into)",
      not (frozen_ever & never) and "SCOPE" not in frozen_ever, sorted(map(str, frozen_ever & never)))
# Leftovers of a guard that crashed: the service's thaw, and a guard start.
left = f"{SCOPE}/{g.JOB_CG}424242"
os.makedirs(left, exist_ok=True)
open(f"{left}/cgroup.procs", "w").write(str(job0))
open(f"{left}/cgroup.freeze", "w").write("1")
subprocess.run([f"{LIB}/usm-guard-service", "thaw"])
check("leftover: the service's thaw lets it go", cg(job0) == cg(sh0) and not os.path.exists(left), cg(job0))
os.makedirs(left, exist_ok=True)
open(f"{left}/cgroup.procs", "w").write(str(job0))
open(f"{left}/cgroup.freeze", "w").write("1")
G.apps_root = None
G.find_user()
G.psi.sample = lambda: P["apps"]         # a guard start made new pressure readers
G.io_psi.sample = lambda: 0.0
G.sess_psi.sample = lambda: 0.0
check("leftover: a guard start lets it go", cg(job0) == cg(sh0) and not os.path.exists(left)
      and any(e[1] == "thaw-leftover" for e in ev), cg(job0))
G.discover()
G.jobs_on = False                        # GUARD_TERMINAL_PROGRAMS=off
G.job_cooldown = {}
ticks(20)
n = len(ev)
P["apps"] = 0.5
ticks(4)
f = [e for e in ev[n:] if e[1] == "freeze"]
check("off: nothing in the terminal paused, the app swapping in is", f and all("usmtest-pf" in e[2] for e in f), [e[2] for e in f])
P["apps"] = 0.0
ticks(4)
for x in G.apps.values():
    if x.frozen:
        x.set_frozen(0)
for x in list(G.jobs.values()):
    x.thaw()
for unit in ("app-usmtest-term.scope", "app-usmtest-pf.scope"):
    user("systemctl", "--user", "stop", unit)
shutil.rmtree(D, ignore_errors=True)
print("events:")
for e in ev:
    print(f"  {e[0]:6.1f}s {e[1]:26s} {e[2][:40]:40s} {e[3][:110]}")
print("RESULTS")
for name, okk, info in res:
    print(f"  {'PASS' if okk else 'FAIL'} {name} {info if not okk else ''}")
sys.exit(0 if all(r[1] for r in res) else 1)
