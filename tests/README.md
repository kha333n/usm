# Tests

| What | How | Needs |
|---|---|---|
| Benchmark with vs without USM on this machine (contained, ~10 min) | `sudo tests/bench/usm-bench.sh [--quick] [--out FILE.md]` | USM installed, a C compiler; see [docs/benchmarks.md](../docs/benchmarks.md) |
| Offline checks (syntax, settings tool, daemon `--version` / `probe`, docs up to date, `usm dash` and its latency rules, the app's launcher; the app drawn under Xvfb where GTK 4 is there) | `make check` | nothing (CI runs this) |
| Guard rules, deterministic (fake clock and pressure, real pause/resume of tiny test apps) | `sudo tests/desktop/guard-policy-test.py UID` | USM installed, guard **stopped** (`usm guard off`), a logged-in desktop user UID |
| Guard: programs in terminal tabs (a test terminal with 3 tabs of real interactive shells; fake clock, pressure and growth; real cgroups and job control) | `sudo tests/desktop/guard-jobs-test.py UID` | as above |
| Guard on the real desktop (memory hogs: in front / busy / recent / idle) | `make tests/desktop/hog` then `sudo tests/desktop/guard-desktop-test.py UID` | as above; uses a lot of RAM for a minute |
| Pressure / working-set runs | `tests/desktop/pressure-test.sh`, `tests/desktop/touch-test.sh` | as above |
| VRAM given back to another GPU program (`GPU_FREE_MB`) | `make tests/gpu/gpu-claim` then `tests/gpu/gpu-claim MB [STEP_MB] [HOLD_S] [WAIT_S]` while the tier is on (e.g. `2048 128 10 5`); `usm status` and `journalctl -u usm-vramd \| grep -E '^(yield\|regrow)'` show the daemon's side | the tier on, an NVIDIA GPU |
| VRAM device data check while spill / fill run | `sudo tests/spill/spill-check.py DEV SIZE_MB SECONDS` (see the script) | a tier device that is **not** in use as swap |
| A full VRAM: reads while writes find no room (latency), compaction, data check | `cc -O2 -pthread -o full-check tests/spill/full-check.c`, then `sudo ./full-check DEV [SECONDS] [WRITERS] [READERS] [DISCARD_PCT]` | a compressed tier device that is **not** in use as swap (it is overwritten) |

The desktop tests only touch their own test apps (`app-usmtest-*` scopes) and stop them at the end.
