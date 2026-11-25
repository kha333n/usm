# How USM works

USM = Unified Storage Memory: one memory space over RAM, zswap, the GPU's memory and the disk, with the fastest
place first and apps unchanged.

USM has three parts that work on their own and better together: the **VRAM swap tier**, the **guard** and the
**logger**. All of it is user space. The only kernel features used are ones every recent distribution kernel has:
ublk, swap, cgroup v2, PSI and zswap.

## The VRAM swap tier

```
 app touches a swapped-out page
        │ page fault
        ▼
 Linux swap ──▶ /dev/ublkb0 (kernel ublk driver) ──io_uring──▶ usm-vramd ──CUDA copy engine──▶ GPU memory
```

- **`usm-vramd`** (C, `vram/usm-vramd.c`) borrows VRAM through the NVIDIA driver's CUDA driver API. `libcuda.so.1`
  is loaded at run time, so no CUDA toolkit is needed. It creates a block device with the kernel's **ublk** driver
  and serves each read and write by moving data between RAM and VRAM with the GPU's copy engines. Requests that
  arrive together are copied as one batch.
- **Queues:** 4 by default. Each has its own thread, io_uring, pinned I/O buffers and CUDA stream, so page faults on
  different CPUs are served in parallel (~500 k faults/s).
- **Swap priority:** `usm-vramd-ctl on` makes the device the top-priority swap (200, above zram's 100). The kernel
  fills VRAM first; your disk swap stays below it as the next tier.
- **zswap in front:** while the tier is on, zswap's pool is set to 10% of RAM (`ZSWAP_POOL_WITH_TIER`). A page from
  zswap comes back in a few µs, one from VRAM in ~9–18 µs. A small zswap cache pays off, and the VRAM takes the rest
  so RAM stays free for the apps. Swap readahead is set to 8 pages (`PAGE_CLUSTER_WITH_TIER=3`), so an app coming
  back from swap returns about 3× faster. Both settings are restored when the tier goes off.

### Compression (`COMPRESS=3`)

Each page written is compressed with lz4 on the CPU, which takes about 1 µs:
- All-zero pages are only marked, not stored.
- Pages that barely compress are kept as they are.

The pages are appended to the queue's open 1 MiB segment in pinned RAM, and a full segment goes to VRAM in one copy.
A map in RAM (8 bytes per page) says where each page lives.

When pages are rewritten, or swap no longer needs them, they leave dead space. The kernel tells the daemon about
those pages through discard. A mover thread compacts mostly-dead segments (a third or more dead) in the background.
Once the VRAM is nearly full, it also takes segments that are only a little dead (1/16 or more): pages freed at
random leave a little dead space in every segment.

With `COMPRESS=3` the device is 3× the VRAM. If the VRAM fills up anyway (data that doesn't compress well), the
**standby swap** takes over (below). A write that still finds no room (a page already in the tier, rewritten or
written back by zswap) waits at most 10 ms for the compactor and is then refused: Linux keeps that page in RAM and
logs a swap write error. While one write waits, the rest of its batch waits too, reads included; so after a wait that
found nothing, writes are refused at once until room comes back.

### The standby swap (`STANDBY_MB`)

The daemon never waits for the disk while it serves swap. That matters because of how Linux behaves when memory
has run out:
- Writing a file needs a little kernel memory.
- When memory is gone, that memory only comes back once swap writes finish.
- If all of those writes are waiting for the daemon, and the daemon waits for the disk, nothing ever finishes and
  the whole machine hangs. Version 0.1.0-beta.1 could do exactly that: its compressed mode wrote the part that didn't
  fit in VRAM to a file itself.

So since 0.1.0-beta.2 there is a standby swap: an ordinary swap file in `SPILL_DIR` (by default as big as the VRAM
tier, at most 4 GiB). The daemon switches it on **above** its own device whenever the VRAM is nearly full, or data
is in the spill file (below). Linux then writes new pages to the disk with its own swap code, which is built to work
with no free memory, and the room left in VRAM takes rewrites of pages already there. If the standby fills up while
it is needed, the daemon adds another file of the same size, as long as the disk keeps 10% (at least 2 GiB) free.
Once the VRAM has room again and the standby's pages fit in RAM, the daemon switches it off (the pages move into RAM,
the added files are deleted) and new pages go to VRAM again.

If there is no standby swap (`STANDBY_MB=0`, or no disk space), a full VRAM refuses writes: Linux keeps those pages
in RAM. And switching off with RAM full is refused too.

### Switching off: swapoff or spill

`usm off` gives the VRAM back:
- **RAM has room:** the pages move into RAM (`swapoff`). The move is watched and interrupted if RAM gets low.
- **RAM is full:** the daemon **spills** instead. It copies its data chunk by chunk (1 MiB) straight from VRAM to a
  file on disk, never through RAM, and the device keeps serving the whole time. Then it frees the VRAM. The standby
  swap is on for all of this, so the kernel never depends on the daemon's disk I/O to free memory.

After a spill, a background job (`usm-vramd-drain`) moves the pages into RAM once RAM has room, then stops the
daemon. `usm on` during that time copies the data back into VRAM (**fill**).

### Giving VRAM back to other programs (`GPU_FREE_MB`)

CUDA doesn't share VRAM between programs: once USM holds it, another program's allocations fail (out of memory).
So the daemon borrows its VRAM in 64 MiB pieces and watches the GPU's free memory 20 times a second. What other
programs use is the GPU's total, minus what is free, minus USM's share.
- **Another program starts using the GPU** (it uses 64 MiB more than when the tier started): the daemon gives pieces
  back until `GPU_FREE_MB` (1 GiB by default) is free, and more while that program keeps growing. It picks the pieces
  with the least data first. Empty ones go at once. Ones with data are copied to the spill file first, as in a spill
  (with the standby swap on), and the device keeps serving the whole time.
- **The program is done** (its use back down for 30 s): the daemon takes the pieces back, as long as what was free
  when the tier started stays free, and copies their data back into VRAM.

`usm off` stays off: after a spill, nothing is taken back until `usm on`. Without a standby swap (`STANDBY_MB=0`) no
VRAM can be given back. There is no warning before an allocation, so a program that takes a lot of VRAM in one go
right as it starts may still find too little free. Switch the tier off before those, or raise `GPU_FREE_MB`.
`GPU_FREE_MB=off` never gives VRAM back.

### Sleep and hibernation

Before suspend or hibernate, Linux freezes all programs, `usm-vramd` too. A page still in VRAM could then not be read,
and hibernation would hang. So a systemd unit ordered before `sleep.target` (and before NVIDIA's own suspend units)
switches the tier fully off: the data goes into RAM, or into the disk swap if RAM is tight. Another unit switches the
tier back on after waking. If the tier can't be emptied, the sleep is refused rather than risking a hang. This was
tested with suspend on real GPUs, and with hibernation in a VM (kernel test mode).

### Safety measures in the daemon

- It is **never picked by the OOM killer** (`oom_score_adj -1000`), and all its memory is **locked** (`mlockall`).
- Its own memory allocations never start I/O (`PR_SET_IO_FLUSHER`), so it never waits on its own swap device.
- It never waits for the disk while the kernel depends on it to free memory (the standby swap, above).
- It pre-touches everything it needs before the device goes live: **0 page faults** while serving, measured.
- It **refuses to stop while its device is in use** (ublk `TRY_STOP_DEV`). Swap must be off first.
- It keeps the GPU out of runtime sleep while on. This avoids a wake-up delay on every swap-in and avoids sleep/wake
  cycles, which crashed one test GPU's firmware.
- What it can't survive: being killed with SIGKILL, or a GPU or driver reset. Then the pages in VRAM are gone.

## The guard

The guard (`guard/usm-guard.py`) manages the desktop user's apps. Each app is a systemd scope under `app.slice`, as
GNOME launches it; the scopes of one launch, such as Chrome's two, count as one app. It ticks every 0.5 s.

**When it acts:** only on a real memory stall. That means apps waiting for memory ≥ 30% of the time
(`GUARD_TRIGGER`), or the desktop session itself ≥ 10%, for 3 s in a row (`GUARD_HIGH_TICKS`). Page faults and fast
swap traffic alone don't count.

**When it does nothing:**
- The disk is the bottleneck: average read latency ≥ 100 ms. Pausing apps that only read their memory back doesn't
  help a stalled SSD. Pausing the one filling memory does (its pages are what's being written), so that one is
  still paused.
- It doesn't know which app is in front, because the GNOME extension isn't active. Then it only logs what it would
  have done (`would-freeze`).

**What it pauses:** the eligible app taking the most memory: the one whose memory (in RAM and in swap) grew most in
the last 10 s. If none is growing, the one reading the most memory back from swap. (An app whose memory is being
pushed out to swap isn't growing: it's a victim, and pausing it would only push it out further.) It never pauses:
- the app in front, or an app in front within the last 5 minutes (`GUARD_RECENT_S`);
- apps playing or recording sound (PipeWire);
- apps in `GUARD_EXCLUDE` (terminals, editors, calls, games, VMs…) as a whole;
- apps under 256 MiB, or idle apps.

**Programs in terminal tabs** (`GUARD_TERMINAL_PROGRAMS`, on by default). A terminal runs many unrelated programs
(builds, tests, AI agents, browsers they start), so pausing it whole would be wrong. But one of them can be the one
taking the memory. So inside the apps of `GUARD_EXCLUDE`, the guard looks at each terminal tab (where a terminal
begins in the process tree) and follows the growth down: the smallest program, with what it started, that does at
least 80% of the tab's growth (or of its reads from swap). That program competes with the apps above and can be
paused on its own:
- its processes move into a child cgroup of the app's scope (`usm-paused-PID`) that is frozen. The terminal, its
  shells and its other tabs keep running. Unlike `kill -STOP`, no shell sees a stopped job, and the program keeps
  the keyboard;
- never paused: the program reading a tab's keyboard (its foreground job) if that tab had input since it started,
  within the last minute, or has unread typed input. A program it started in a session of its own (a build, tests,
  a browser) can still pause. Also never: a program with a window in front (or in front in the last 5 minutes), or
  playing sound;
- **typing into the tab** of a paused program that reads it lets it run at once;
- same limits as for apps (20 s, settled, cooldown per tab). Programs left paused after a crash are let go when the
  guard stops or starts.

Only programs started in a terminal (they have one) are looked at; an editor's own helpers aren't.

At most 2 apps or programs are paused at once.

**How long:**
- A pause ends once memory has been calm for 2 s, and at the latest after `GUARD_PAUSE_MAX_S` (20 s).
- The same app then isn't paused again for `GUARD_COOLDOWN_S` (120 s).
- Switching to a paused app resumes it in the same tick.
- If the desktop lags while apps are paused but memory is calm, everything resumes (the safety brake).

**Other protection:**
- It keeps `GUARD_PROTECT_MB` (1 GiB) of RAM protected for GNOME Shell and sound (`memory.low`), so the mouse and
  windows stay responsive.
- systemd watches it (watchdog 30 s). Whenever it stops or crashes, systemd resumes every paused app.

The **GNOME extension** (`desktop/usm-desktop@usm`) writes the app in front, idle time and GNOME Shell's own lag to
`$XDG_RUNTIME_DIR/usm-desktop`; it doesn't record window titles. It also adds the Quick Settings menu. Its switches
run `/usr/local/lib/usm/usm-helper`, which has four fixed actions, through pkexec. The polkit action
`org.usm.switch` allows them without a password for the user at the machine.

## The logger

`tools/usm-logger.py` uses ~0.3% of a core. Files in `/var/log/usm`:
- `samples-DAY.csv` every second: RAM, PSI for everything / apps / the desktop shell, paging, zswap (and how often
  its pool was full), swap per tier (the standby swap apart), device and disk latency, the tier's state (what it
  holds, its slowest batch of requests, writes refused), GPU, the app in front, desktop lag, the guard, and kernel
  messages that matter, counted: swap read and write errors, Linux at out-of-memory, failed allocations;
- `apps-DAY.csv` every 10 s: per-app memory, swap and disk I/O;
- `procs-DAY.csv` every 10 s: the 10 biggest processes, any that grew 256 MiB or more, and USM's own with their CPU
  use; this names the program inside an app (a terminal runs many) that took the memory;
- `events-DAY.log`: stall episodes (with the processes that grew most), desktop freezes of 2 s or more, sleep and
  wake (suspend or hibernation; what the tier moved where before it), swap and tier changes, the tier refusing
  writes, kernel errors, OOM kills, zswap settings;
- `logger-crash.log`: the Python traceback, if the logger ever crashed or hung.

Finished days are gzipped. Logs are kept for 30 days, at most 300 MiB (`LOG_*` settings). It only reads (procfs,
sysfs, cgroups, NVML) and writes from a background thread at idle I/O priority, so a busy disk never stalls the
sampling. `usm report` and `usm dash` read these files.

## The live view (`usm dash`)

`usm dash [MINUTES]` refreshes every second (q quits; c, a and e hide or show the charts, apps and events):
- **every swap** with its requests per second and their **latency**, from zswap in RAM to the VRAM tier and the
  disk. Latency is the average time a read or write took, from the kernel's block counters (`/sys/block/*/stat`),
  which is what a program waits for a page coming back from swap. For a swap file it is the disk's latency, so it
  covers all of that disk's I/O. The counters count whole milliseconds, and the VRAM tier answers in tens of
  microseconds: with only a few requests, the dash looks back up to 15 s for enough of them and marks the figure
  `~` (rough), or shows an upper bound (`<`).
- **charts of the last MINUTES (5)**: swap-in and swap-out (zswap included), read latency of each swap device, RAM
  in use and the time apps waited for memory. They start with the logger's samples, so they are full at once.
- the tier, the guard, the app in front and the desktop's lag, the apps using the most memory and the latest events.

Charts sit side by side from 150 columns; on a small terminal, they get lower and the least useful ones go first.

## The app (`usm app`)

The same data in a window (`desktop/app/usm-app.py`, GTK 4 + libadwaita, Python): open "USM" from the app grid, the
Quick Settings menu's "Live view", or run `usm app`.
- **Right now**: RAM in use, how memory is doing ("All smooth", "Swapping smoothly", "Memory is tight"), and the
  switches for the VRAM tier and the guard. They run `usm-helper` through pkexec, like the GNOME menu.
- **Memory tiers**: RAM → zswap → VRAM tier → disk swap, how full each is, the read latency of the VRAM tier and the
  disk, and the traffic between them, in MiB/s. The VRAM tier's device carries only swap; disk swap is the rest of
  the swap I/O.
- **Over time** (1, 5 or 15 minutes, or an hour): swap latency of each device on a log scale, swap traffic per tier
  (out up, back down), RAM in use and the time apps waited for memory. Point at a chart for the values at that
  moment. Like `usm dash`, the charts start with the logger's samples.
- **Apps and events**: the apps using the most RAM and swap (paused ones marked), and the logger's latest events.

It only reads, like `usm dash`, and needs no root. It draws with the CPU and never opens the GPU: a GPU context on the
NVIDIA card would count as another program using the GPU, and the tier would give VRAM back every time the window
opened (`USM_APP_GPU=1` lets GTK use the GPU). On the test laptop it takes about 100 MiB of RAM and a few percent of
one core; the dots that show traffic between the tiers move only while the window is in front.

## Files

| Path | What |
|---|---|
| `/usr/local/lib/usm/` | programs, `README.md`, `VERSION` |
| `/usr/local/sbin/usm` | the `usm` command |
| `/etc/usm/usm.conf` | settings (`usm config`) |
| `/etc/systemd/system/usm-{vram,guard,logger}.service` | the services; `usm-vramd-{sleep,wake}.service` + drop-ins for sleep |
| `/var/log/usm/` | logs |
| `/var/lib/usm-swap/` | standby swap file, spill file (only while needed) |
| `/usr/local/share/gnome-shell/extensions/usm-desktop@usm/` | GNOME extension |
| `/usr/local/share/applications/com.kha333n.USM.desktop` | the app's launcher (its icon: `/usr/local/share/icons/hicolor/scalable/apps/`) |
| `/usr/share/polkit-1/actions/org.usm.switch.policy` | lets the desktop menu switch USM without a password |
| `/run/usm-*` | runtime state (gone at reboot) |
