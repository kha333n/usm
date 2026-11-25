# USM settings

All settings live in `/etc/usm/usm.conf` (plain `KEY=VALUE` lines). Change them with
`usm config set KEY=VALUE` (checked, then applied), see them with `usm config show`, or edit the
file with `usm config edit`. At install time: `sudo ./install.sh --set KEY=VALUE` (repeatable).

This file is generated from `tools/usm_config.py` (`python3 tools/usm_config.py doc`).


## VRAM swap tier

After a change: usm off && usm on, or reboot.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `VRAM_MB` | `auto` | 256..1048576 or auto | How much GPU memory to use as swap, in MiB. auto = all of it but 1 GiB; if this GPU also drives a screen, all but 2 GiB or 30% (whichever is more); never more than is free when the tier starts. When other programs need the GPU's memory, the tier gives it back by itself (see GPU_FREE_MB). |
| `COMPRESS` | `3` | 0..8 | 0 = store pages as they are. 2..8 = compress them (lz4, on the CPU, ~1 us per page): the swap device is COMPRESS x VRAM_MB big. Typical app memory shrinks to about a third, so 3 fills the VRAM well. When the VRAM is nearly full (data that does not compress well), new pages go to the standby swap (STANDBY_MB). Needs liblz4. |
| `SPILL_DIR` | `/var/lib/usm-swap` | path | A directory on a disk (not tmpfs). Holds the standby swap file, and the data when the tier is switched off while RAM is full (it then moves from VRAM to a file here, never through RAM). |
| `STANDBY_MB` | `auto` | 256..1048576 or auto or 0 | Size of the standby swap: a swap file in SPILL_DIR that Linux uses before the VRAM while the VRAM is nearly full or its data is on disk (switching off with RAM full). It keeps the daemon itself from ever waiting on the disk while it serves swap. auto = as big as the VRAM tier, at most 4096, smaller if the disk is short of space. When it fills up while needed, more files of this size are added (as long as the disk keeps 10% free, at least 2 GiB); they go again when it switches off. 0 = none: then a full VRAM refuses writes (Linux keeps those pages in RAM) and switching off needs room in RAM. |
| `GPU_FREE_MB` | `1024` | 0..1048576 or off | VRAM kept free for other programs (games, AI, video, 3D) once they start using the GPU: the tier gives its VRAM back to them in 64 MiB pieces until this much is free - empty pieces at once, the others after their data moved to SPILL_DIR (needs the standby swap) - and takes it back once they have been done for 30 s. off = never give VRAM back. A program that takes a lot of VRAM in one go right as it starts (e.g. llama.cpp, Ollama, some games) may still find too little free: usm off before it, or raise this. |
| `ZSWAP_POOL_WITH_TIER` | `10` | 0..100 or keep | zswap (compressed swap cache in RAM) while the tier is on: a pool of this % of RAM; restored when the tier goes off. 0 = zswap off while on. keep = do not touch zswap. 10 keeps a small fast cache in RAM and leaves the rest of RAM to the apps (tested: 10..40 equally fast, 0 slower, 5 smoother but slower apps). |
| `PAGE_CLUSTER_WITH_TIER` | `3` | 0..6 or keep | Swap readahead while the tier is on (vm.page-cluster: 2^N pages per swap-in; restored when off). 3 = 8 pages: an app coming back from swap returns ~3x faster than with 0. keep = do not touch. |
| `QUEUES` (advanced) | `4` | 1..16 | Request queues of the VRAM daemon (one CPU thread and 8 MiB of locked RAM each). 4 serves ~500 k page faults per second. |
| `TEST_DEVICE_MEMORY` (advanced) | `(empty)` | path or empty | Testing without a GPU: use this PCI device memory instead (e.g. a QEMU ivshmem .../resource2 file). Empty = use the NVIDIA GPU. |

## Guard

After a change: the guard restarts by itself.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `GUARD_MODE` | `full` | full or protect | full = when apps really wait for memory, briefly pause the busiest background app (never the one in front, one used in the last GUARD_RECENT_S seconds, one playing sound, or one in GUARD_EXCLUDE). protect = only keep the desktop itself in RAM (GUARD_PROTECT_MB), never pause anything. |
| `GUARD_EXCLUDE` | `terminal, ptyxis, kgx, wezterm, kitty, alacritty, konsole, tilix, terminator, foot, ghostty, code, codium, cursor, zed, jetbrains, android-studio, sublime, zoom, teams, discord, slack, skype, signal, obs, anydesk, rustdesk, remmina, steam, lutris, heroic, virtualbox, vmware, virt-manager, gnome-boxes` | comma list | Never paused: apps whose name contains one of these (comma list, lower case; see the names in `usm status` or `usm report`). Default: terminals, code editors, calls, games, screen recording, remote desktop, virtual machines. A program started in one of their terminal tabs can still be paused on its own (GUARD_TERMINAL_PROGRAMS). |
| `GUARD_TERMINAL_PROGRAMS` | `on` | on or off | on = when a program started in a terminal tab (in an app of GUARD_EXCLUDE: a terminal, an editor) is the one taking the memory, pause just that program (with what it started), as briefly as an app; the terminal, its shells and its other tabs keep running. Never the program reading the keyboard in a tab typed into within the last minute, or one whose window is in front. off = never pause anything in those apps. |
| `GUARD_MIN_APP_MB` | `256` | 0..1048576 | Apps using less RAM than this (MiB) are never paused - it would free too little. |
| `GUARD_PROTECT_MB` | `1024` | 0..65536 | RAM (MiB) kept for the desktop itself (GNOME Shell, sound), so the mouse and windows stay responsive. |
| `GUARD_TRIGGER` | `0.30` | 0..0.95 | Overload = apps spend at least this share of the time waiting for memory (memory pressure, PSI). Lower = acts sooner. 0 = the default (0.30). |
| `GUARD_HIGH_TICKS` | `6` | 0..120 | How long the overload must last before a pause, in half-seconds (6 = 3 s). 0 = the default (6). |
| `GUARD_PAUSE_MAX_S` | `20` | 3..600 | A pause ends once memory has settled, at the latest after this many seconds. |
| `GUARD_COOLDOWN_S` | `120` | 0..86400 | After a pause the same app is not paused again for this many seconds. |
| `GUARD_RECENT_S` | `300` | 0..86400 | Apps you had in front within this many seconds are never paused. |

## Logger

After a change: the logger restarts by itself.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `LOG_DIR` | `/var/log/usm` | path | Where the logs go: one file per day and kind (samples, apps, events, guard), gzipped after the day. |
| `LOG_INTERVAL` | `1` | 0.2..60 | Seconds between samples. |
| `LOG_KEEP_DAYS` | `30` | 1..3650 | Days of logs to keep. |
| `LOG_MAX_MB` | `300` | 10..1048576 | At most this much (MiB) of logs in LOG_DIR; the oldest go first (a day is ~10 MiB once gzipped). |
