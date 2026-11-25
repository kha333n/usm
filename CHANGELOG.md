# Changelog

## [Unreleased]

- **Fixed: the desktop could freeze for seconds when the VRAM tier was full** (compressed mode). Seen on the test
  laptop after 20 days: once the VRAM held no more room, every write that found none waited up to 0.2 s for the
  compactor - and held up every other request in its batch while it waited, swap-ins included. Apps waited for
  memory up to 60% of the time, and GNOME Shell froze for up to 23 s. Now a write that finds no room waits at most
  10 ms, and once such a wait found nothing, no write waits again until room comes back. Measured in a test with a
  full VRAM: the slowest read 10 ms instead of 1.4 s. Data was never at risk: a write refused keeps its page in RAM.
- **The VRAM tier keeps more of its VRAM usable.** The compactor only took segments that were at least a third dead.
  Pages rewritten or freed at random leave a little dead space in every segment, so a VRAM could be "full" with 12%
  of it dead (686 MiB on the test laptop). Once the VRAM is nearly full, it now also takes segments with any dead
  space worth copying (1/16), so rewrites of pages already in VRAM find room again.
- **New: the guard can pause one program in a terminal** (`GUARD_TERMINAL_PROGRAMS`, on by default). Terminals and
  editors are never paused as a whole, so a program running in one could take all the memory while the guard
  paused other apps (seen on the test laptop: a program in the terminal grew to 19 GiB; the guard paused Chrome,
  which only pushed Chrome out to swap). Now it follows each terminal tab down to the program taking the memory, and
  pauses just that one (with what it started) in a frozen child cgroup: the terminal, its shells and its other tabs
  keep running, no shell sees a stopped job. Never the program reading the keyboard of a tab typed into since it
  started (but a build or test it started can pause), never one with a window in front. Typing into its tab lets it
  run at once.
- **The guard pauses the app taking the memory, not its victims.** It picked the app with the most page faults, but
  an app whose memory is being pushed out faults the most - it is the victim. Now it picks the one whose memory (in
  RAM and swap) grew most over the last 10 s, and only if none grows, the one swapping in most. On a busy disk it
  still pauses the one filling memory.
- **More logging, to find what made the PC slow:**
  - kernel messages that matter, counted every second: swap read and write errors, Linux at out-of-memory, failed
    allocations; and events for errors, sleep and wake (suspend or hibernation, and the hibernation image);
  - the VRAM tier: how long its slowest batch of requests took, how much it holds now, the standby swap in use, its
    reads and writes in MiB/s; events when it refuses writes (once a minute) or requests wait a second or more;
  - zswap: how often its pool was full and pages it turned away; an event when its settings change;
  - a new `procs-DAY.csv`: the biggest processes, the ones that grew fast and USM's own (with their CPU use) every
    10 s, so a stall says which program inside an app (a terminal runs many) took the memory;
  - events when the desktop froze for 2 s or more, and what the tier did before a sleep (how much it moved where,
    and how long it took);
  - `usm report` shows the new data; stall episodes name the processes that grew most.
- `usm status` showed the pages written since the tier started as "pages stored"; it shows what the tier holds now.
- The logger restarted after some wake-ups (it kept a GPU handle open across the sleep). It closes it when the tier
  goes off now, and starts afresh if one is still open after a sleep. If it ever crashes or hangs, the Python
  traceback lands in `LOG_DIR/logger-crash.log`, and the next start logs that the last one died.
- `usm dash` and the app started their charts from the wrong file on a day the logger was updated (the logger then
  writes a new file for the rest of the day).
- **New: the USM app** (`usm app`, or "USM" in the app grid). The live view in a window: RAM, every memory tier
  (RAM, zswap, the VRAM tier, disk swap) with its latency and traffic, charts of the last 1, 5 or 15 minutes or an
  hour (swap latency, swap traffic per tier, RAM, waiting for memory) with values on hover, the apps using the most
  memory, the latest events, and the VRAM tier and guard switches. Optional: installed where GTK 4.14+ and
  libadwaita are there for Python (Ubuntu 24.04+); `--no-app` skips it, `usm check` says if it can run. It draws
  with the CPU, so opening it never makes the VRAM tier give memory back. The Quick Settings menu's "Live view" opens
  it.
- **`usm dash` shows every swap's latency and charts.** Each swap (zswap, the VRAM tier, disk swap) with its reads
  and writes per second and how long they take on average, and charts of the last 5 minutes (`usm dash 15` for 15):
  swap-in, swap-out, the read latency of each swap device, RAM in use and the time apps waited for memory. The charts
  start with the logger's samples, so they are full at once. Swap-in and swap-out now count pages that zswap keeps
  in RAM too (they only counted the disk and the VRAM tier).

## [0.1.0-beta.3] - 2026-11-06

The VRAM tier now steps aside by itself when other programs need the GPU. Tested on an RTX 3050 6 GB laptop GPU: a
CUDA program asking for 4.5 GB got all of it while the tier held 800 MB of an app's swapped data, which moved to the
disk and back with no errors.

- **New: VRAM goes back to other programs by itself** (`GPU_FREE_MB`, default 1024). CUDA doesn't share VRAM, so
  while the tier held it, a game or AI app that needed GPU memory simply got "out of memory". Now the daemon borrows
  its VRAM in 64 MiB pieces and watches the GPU's free memory. Once another program starts using the GPU, pieces go
  back until `GPU_FREE_MB` is free (empty ones at once, the others after their data moved to the spill file, as in a
  spill), and they are taken back once that program has been done for 30 s. `usm off` stays off until `usm on`.
  `GPU_FREE_MB=off` keeps the old behaviour. Known limit: a program that takes a lot of VRAM in one go right as it
  starts may still find too little free (see the FAQ).
- `usm status` shows how much VRAM is given back, and names the standby swap files correctly (they showed as guard
  temp files).
- `usm check` and the installer no longer open a CUDA context while the tier runs (the daemon would have taken it for
  another program and given VRAM back).
- **Fixed: the Quick Settings menu could switch the guard or the VRAM tier off by itself** on newer GNOME (seen on
  GNOME 50), where showing a switch's new state counts as a click. The guard restarting during an upgrade, or the
  tier coming back on after a wake, could so turn it off for good. Only real clicks switch anything now.

## [0.1.0-beta.2] - 2026-11-05

Fixes a hang. Please update if you run 0.1.0-beta.1.

- **Fixed: the whole system could hang under heavy memory pressure** once the VRAM was full in compressed mode
  (the default). The daemon wrote the data that didn't fit in VRAM to a file itself, while it was serving swap.
  When memory had run out, that file write waited for memory that only finishing swap writes could free, and those
  writes waited for the daemon. Found in a release test: a 2 GiB VM froze within seconds, every time.
- **New: the standby swap** (`STANDBY_MB`, default `auto`: as big as the VRAM tier, at most 4 GiB). An ordinary swap
  file in `SPILL_DIR` that the daemon switches on above its own device while the VRAM is nearly full, or while data
  is in the spill file. Linux then writes new pages to the disk itself. When it fills up while needed, more files of
  the same size are added (the disk keeps 10%, at least 2 GiB, free). It switches off again once the VRAM has room
  and its pages fit in RAM. The daemon no longer touches the disk while the kernel depends on it to free memory.
- The compressed overflow file is gone. Without a standby swap (`STANDBY_MB=0`), a full VRAM refuses writes (Linux
  keeps those pages in RAM), and `usm off` with RAM full is refused.
- The compactor starts earlier (below 1/8 of the VRAM free), so dead space is reclaimed before the standby swap is
  needed.
- `usm status` shows the standby swap when it is on.

## [0.1.0-beta.1] - 2026-11-05

First public beta. Tested on Ubuntu 26.04 (kernel 7.0) with an RTX 3050 6 GB and an RTX 4060 8 GB laptop GPU.

- **VRAM swap tier** (`usm on` / `usm off`): `usm-vramd` (CUDA driver API + kernel ublk) serves a swap device from
  GPU memory, ~9 µs per page fault, ~500 k faults/s with 4 queues. lz4 compression (`COMPRESS=3` by default) with
  overflow to a file on disk. Switching off moves the data into RAM, or straight to a disk file when RAM is full
  (spill), while swapping keeps working. Suspend and hibernate are handled (the tier empties before sleep).
- **Guard** (`usm guard on`, GNOME 45-50): under a real memory stall it pauses the busiest background app for at
  most 20 s; never the app in front, recently used apps, apps playing sound, or excluded apps; does nothing when the
  disk is the bottleneck.
- **Logger and tools**: `usm status | dash | report | mark | log | collect`.
- **GNOME Quick Settings menu** with switches for the tier and the guard.
- **Installer** with questions or fully unattended (`--yes`, `--tier`, `--guard`, `--vram-mb`, `--compress`,
  `--set KEY=VALUE`, `--server`), **`usm config show | get | set | reset | edit`** (checked, applied), **`usm check`**
  (what works on this machine), `VRAM_MB=auto`, `usm uninstall`.
- Prebuilt x86_64 release built on Ubuntu 22.04 (glibc 2.35); the daemon links only against libc.
