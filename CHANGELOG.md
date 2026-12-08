# Changelog

`jxb --version` prints the version and the commit; every recording's `meta.json` notes it (`jxb`).

## Unreleased

- **Basler cameras (pylon):** SAM's `pylon_camera_package` cross-builds. Basler's licence keeps jxb from
  downloading pylon: the user puts its Debian package for Linux ARM 64 bit into `.work/extras/pylon/`, and the
  optional sysroot extra `pylon` installs it (local `.deb` extras may now name files by pattern; jxb checks that they
  are arm64 packages). Boards with a camera install the same package once as root; profiles list
  `[deploy] board_lib_dirs` (`/opt/pylon/lib`), which jxb puts on `LD_LIBRARY_PATH` before the libraries it ships,
  and a board without pylon gets the sysroot's copies instead of a failed deploy.
- `jxb-fix-needed` maps sysroot paths in `RUNPATH`/`RPATH` to the board path: pylon's CMake config sets the install
  RPATH to its own `lib/`, which became a path of the build host in the board binary.
- The board environment no longer ends `LD_LIBRARY_PATH` with an empty entry (the current directory) when the
  variable was empty.
- F86: SAM's Basler daA1280-54uc on samx at 30 Hz through the whole pipeline (fisheye undistortion, detector at 5 Hz,
  inference p50 29 ms). F87: the kernel crash of F79/F85 also hits the standard kernel: samx reset once two seconds
  after the stack started; the same stack then ran without a crash.
- **One SSH connection per board** for all steps of a jxb command (F88): before, every remote command and rsync was a
  new login, which on the board is a new logind session and cgroup. A deploy now logs in once instead of 15 times and
  takes 4.5 s instead of 8.7 s; a recorded launch once instead of 7 times. `jxb debug` and `jxb gui` still connect
  separately (port and X11 forwarding).
- Sysroots pin the L4T driver packages to the boards' 39.2.1, and the exact dependencies of pinned packages (F89):
  NVIDIA's repository serves L4T 39.2.2 and TensorRT 11.4.1 too, so a sysroot built since 2026-11-12 was newer than
  the boards or failed to resolve. A failed resolution now prints apt's unmet dependencies.
- **SAM's dev container** as the cars run it: profiles `samk`/`samk-gpu` (SAM's image of 2026-09-10, Kilted on
  Ubuntu 24.04, the Nano campaigns' code) and `samc`/`samc-gpu` (image of 2026-10-10, Lyrical on 26.04). Board
  commands run in that image with the devcontainer's `docker run` flags; `-gpu` adds `--runtime nvidia`, which the
  devcontainer lacks. A profile's `[runtime] image` replaces jxb's runtime image: `jxb deploy` copies the
  workspace's source (by checksum, without timestamps) and builds it on the board inside the image (`[runtime]
  build`, under the measurement lock); the deployment is also mounted at `/workspaces`, so builds have the same
  paths on every board.
- `jxb image fetch BOARD [--from BOARD|FILE]` and `jxb image export BOARD FILE`: a profile's given image from SAM's
  registry (pinned by digest; the board pulls it, or this host with its login), from another board or from an
  archive. Images are identified by their layers (`[runtime] layers`), which survive save/load and differ between
  builds that share a tag; `deploy`, `launch` and `board check` check the board's copy, and recordings note the
  image in `meta.json`. The registry no longer serves the 2026-09-10 image: its copies on the boards and archives
  are what is left.
- **SAM develop on ROS 2 Lyrical** (`jp721-lyrical-isaac`, natively on the boards): the Lyrical + Isaac sysroot
  resolves again (TensorRT pinned to 10.16 against Isaac ROS's unversioned `tensorrt` dependency, F91) and carries
  pylon; SAM develop builds all 31 packages and runs on samx with the Basler camera and the detector on the GPU,
  with three fixes to SAM's code (F55, F90).
- `jxb deploy` warns about programs that need a library of the deployment the loader cannot reach (a package that
  installs a shared library beside its programs, without an RPATH), and `jxb-elfcheck` reports it: before, both
  counted any directory with a `.so` in it as a library directory (F90).
- `--dry-run` no longer hangs when a command would build the runtime image (`tar` of the sysroot ran for real).
- `jxb board check` asks flock whether the measurement lock is held: the holder's note outlives a recording whose
  SSH session was cut, and the lock showed as held when it was free.
- **Histograms and distributions:** every rate, bag value, callback duration, transport latency, wakeup latency and
  IRQ or nsys duration is a distribution in `summary.json` (exact p50/p90/p95/p99/p99.9, 64-bin histogram). The
  histograms stay out of the terminal: every recording gets `histograms.html` beside `summary.json`, a page for a
  browser with one chart per distribution (counts on hover, p50, p95, p99 and max marked, a name filter), and the
  report names it on its last line. `jxb trace compare` prints the recordings' numbers side by side and writes
  `traces/compare/NAME/histograms.html` with the recordings on one axis each (`--hist PATTERN` selects the
  distributions) and `distributions.png`. Rate statistics now also leave out each topic's last report (the partial
  second of the shutdown); NaN values are left out and counted (F93).
- **Outliers and jitter:** the report lists the series with outliers (above Q3 + 3 IQR; rates: seconds below 90 % of
  the median) with their warm-up, the p99 without it, the worst ones with their times and the longest run.
  `--ros-trace` adds the jitter of every timer (intervals against its period: late runs, periods without a run)
  and of every publisher; the rate probe now reports each message's interval (`dt_us`), and the report shows their
  jitter and late intervals. `trace compare` shows each recording's share of outliers (F94).
- **Significance in `jxb trace compare`:** under each distribution, every recording against the first: the change
  of p50 and p99 with 95 % bootstrap intervals, Cliff's delta and a Mann-Whitney p. The analysis keeps the raw
  values of every distribution for this in `samples.json.gz` beside `summary.json`.

## 1.1.1 (2026-11-12)

- A board that resets during a command no longer leaves jxb waiting: SSH keepalives fail the connection within about a
  minute, and jxb reports whether the board rebooted (its uptime) instead of a login error.
- `jxb board check` shows the uptime, whether the last boot followed a kernel crash (pstore record times, no root),
  free memory and the measurement lock.
- F85: a third board reset shows the same kernel fault as F79 from another code path: the RT kernel's memory-cgroup
  accounting, not only memory reclaim. Docs updated accordingly.
- `AGENTS.md` (with `CLAUDE.md` importing it): a short guide for AI coding agents: commands, repository map, the rules
  for the shared board and the shared checkout, conventions, pitfalls. The outdated `HANDOFF.md` moved to `attic/`.

## 1.1.0 (2026-11-10)

- **ROS 2 tracing** with LTTng, no root: `jxb launch --ros-trace` and `jxb trace ros`. The report gives per callback
  (node, topic, timer or service, C++ symbol) the count and the mean, p99 and max durations; per topic the publish rate
  and the age of taken messages (DDS source timestamp to take). Timelines show the callbacks per thread. Native mode
  only for now (F83).
- Findings F83 (the detector works on 0.32 s old frames: a keep-last-10 queue drained at 5 Hz) and F84 (a second board
  reset, most likely the reclaim bug of F79, while the full stack started).

## 1.0.0 (2026-11-10)

The first complete release: cross-development, deployment, debugging and analysis of ROS 2 / CUDA / TensorRT
software on Jetson Orin boards that stay on stock JetPack 7.2.1. Verified on an Orin Nano 8 GB.

**Build**
- Profiles for JetPack 7.2.1: Jazzy, Kilted, Lyrical + Isaac ROS 5 (Ubuntu 24.04) and Lyrical on Ubuntu 26.04.
- Sysroots built from the board's own apt repositories without emulation, pinned by a package lock; workspace and
  launch-file dependencies (`jxb sysroot rosdeps`); ONNX Runtime 1.31 with CUDA and TensorRT EPs, acados, depthai.
- An xbuild image per profile (cross GCC, nvcc 13.2 for the board, ROS tools, cuda-gdb), a long-lived dev container,
  `cross-colcon-build`, binary checks against the board's library versions.

**Board**
- `deploy`, `run`, `ssh`, Renesas-style `launch` (clean Ctrl-C), natively or in a GPU-enabled runtime container; only
  `~/jxb/` is written on the board.
- `debug` with gdbserver over SSH, also for one node of a launch file; `--cuda` for CUDA kernels.
- `gui`: a board program's window on the desktop over X11.
- Several boards at once: `NAME,NAME`, `@GROUP`, `all`; a ROS domain per board.

**Analysis**
- Recordings: Nsight Systems, tegrastats, kernel traces (ftrace), inference benchmarks, `launch --monitor` (per-process
  CPU and memory, memory counters), `--bag`, `--rates`, `--mem-guard`, helpers such as a synthetic camera.
- Valid measurements on shared boards: a measurement lock, the board's clocks and temperatures at start and end,
  a clock offset per board for a common time axis, tegrastats' real sampling interval, ring-buffer loss in kernel
  traces reported and handled.
- `report` and `summary.json`, `plot`, `compare`, and Perfetto timelines across recordings and boards.

**Tools and documentation**
- VS Code workspace with tasks and debug configurations (CUDA, several boards).
- CI: shell and Python checks, analysis tests and CLI dry runs on every push; image builds for every profile; a
  self-hosted workflow for sysroots and the proof packages.
- [Getting started](docs/getting-started.md), [analyst's guide](docs/analysis.md), [workflows](docs/workflows.md),
  [system architecture](docs/system.md) ([PDF](docs/latex/jxb.pdf)), the SAM stack's
  [measurement report](docs/latex/measurements.pdf) and 82 [findings](docs/findings.md).

**Known limitations**: see [PLAN.md](PLAN.md) and the [system document](docs/system.md), Section 12.
