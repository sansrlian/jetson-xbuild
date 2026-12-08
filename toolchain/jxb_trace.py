"""jxb trace: profiling and tracing on the board, results and analysis on the host.

  jxb trace nsys NAME [--duration S] [--trace LIST] [--tegrastats] -- CMD ...
      Nsight Systems: CUDA, NVTX, OS runtime, cuBLAS/cuDNN, CPU sampling of the process tree (no root needed)
  jxb trace tegrastats NAME [--interval MS] [--duration S] [--live] [-- CMD ...]
      CPU/GPU/EMC load and clocks, RAM, temperatures, power rails (no root needed)
  jxb trace kernel NAME [--events sched,irq,power] [--duration S] [--live [--top]] [--root sudo|docker|none]
      [-- CMD ...]   ftrace via tracefs (scheduler, IRQs, CPU frequency/idle). Needs root on the board: by
      default sudo asks for your password in the terminal (jxb never handles passwords)
  jxb trace ros NAME [--duration S] [-- CMD ...]   ROS 2 callbacks, topics, executors with LTTng (no root; also
                                                     jxb launch --ros-trace)
  jxb trace report [DIR|BOARD|latest] [--json]      analysis of a recording (writes summary.json)
  jxb trace perfetto [DIR|BOARD|latest ...]         one timeline of recordings (several boards: one time axis)
                                                     for https://ui.perfetto.dev (jxb_perfetto.py)
  jxb trace list [--json]
  jxb trace gui NAME [--tool nsys|ncu]               the board's Nsight GUI as a window here (X11 over SSH)

Recordings land in traces/<board>/<stamp>-<kind>[-<label>]/ with meta.json; stamps come from the host clock
(boards may run without NTP). Every recording also holds the board's power mode, clocks, governors and
temperatures at its start and end (board_state_*.txt): the report flags fixed clocks (jetson_clocks) and changes
in between, `jxb trace compare` differing settings. summary.json is the machine-readable result (e.g. for
JetsonPlanner). Nothing is
installed on the board: nsys and tegrastats come with JetPack, kernel traces use tracefs and a small helper
script that is copied next to the recordings (tools/board/jxb-ftrace.sh).
"""
from __future__ import annotations

import csv
import datetime as dt
import bisect
import gzip
import html
import json
import math
import os
import random
import re
import shlex
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

J = None   # the jxb CLI module (Board, board_env_script, info, fail, sh, REPO), set by register()
q = shlex.quote

NSYS_TRACE = "cuda,nvtx,osrt,cublas,cudnn"
KERNEL_EVENTS = {
    "sched": ["sched/sched_switch", "sched/sched_wakeup", "sched/sched_wakeup_new", "sched/sched_migrate_task",
              "sched/sched_process_exec", "sched/sched_process_exit"],
    "irq": ["irq/irq_handler_entry", "irq/irq_handler_exit", "irq/softirq_entry", "irq/softirq_exit"],
    "power": ["power/cpu_frequency", "power/cpu_idle"],
    "syscalls": ["raw_syscalls/sys_enter", "raw_syscalls/sys_exit"],
    "workqueue": ["workqueue/workqueue_execute_start", "workqueue/workqueue_execute_end"],
}
# jxb's own options of the trace subcommands that take a value (the rest are flags); everything after "--" is CMD
VALUE_OPTIONS = {"--ws", "--label", "--duration", "--delay", "--trace", "--sample", "--interval", "--nsys-arg",
                 "--events", "--root"}


# ----------------------------------------------------------------------------------------------- helpers
def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _trace_root(board) -> str:
    # below the profile's base: the only writable mount of the runtime container
    return board.cfg.get("trace_dir", f"{board.base}/traces")


def _on_board(p, board, ws: Path, command: str, remote: str, tty: bool, tegrastats: bool = False,
              interval: int = 500) -> str:
    """Board-host script: creates the trace dir and runs command with the deployment's environment, natively or in
    the profile's runtime container (board_exec); tegrastats (a board-host tool) runs around it."""
    inner = J.board_exec(p, board, J.board_env_script(p, board, ws) + command, tty=tty)
    if tegrastats:
        inner = _with_tegrastats(f"{remote}/tegrastats.log", interval, inner)
    return f"bash -c {q(f'mkdir -p {q(remote)}; {inner}')}"


def locked(board, desc: str, command: str, a=None, timeout: int = 3600) -> str:
    """Wraps a board-host command in the board's measurement lock (~/jxb/.measure.lock, flock): measurements of
    several users or sessions on a shared board run one after another instead of measuring each other's load.
    --no-lock (a.no_lock) skips it."""
    if a is not None and getattr(a, "no_lock", False):
        return command
    lock = board.cfg.get("measure_lock", f"/home/{board.user}/jxb/.measure.lock")
    note = f"{desc}, since {dt.datetime.now():%Y-%m-%d %H:%M:%S} (host time)"
    # .info names the holder while the lock is held (holders that don't write it show as unknown)
    held = f"echo {q(note)} > {q(lock)}.info; {command}; rc=$?; rm -f {q(lock)}.info; exit $rc"
    return (f"flock -n {q(lock)} true 2>/dev/null || echo \"[jxb] {board.name} is busy with another measurement "
            f"($(cat {q(lock)}.info 2>/dev/null || echo 'holder unknown')); waiting up to {timeout} s\"; "
            f"exec flock -o -w {timeout} -E 75 {q(lock)} bash -c {q(held)}")


def _nsys(p, board) -> str:
    """nsys for the profiled command: on PATH natively; in the runtime container only /opt/nvidia/nsight-systems is
    mounted, so the real binary behind the board's nsys."""
    if "nsys" in board.cfg or not J.uses_container(p, board):
        return board.cfg.get("nsys", "nsys")
    return str(board.ssh('readlink -f "$(command -v nsys)"', capture=True)).strip() or "nsys"


def _new_trace(board, kind: str, label: str | None) -> tuple[Path, str]:
    name = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{kind}"
    if label:
        name += "-" + re.sub(r"[^A-Za-z0-9_.-]+", "_", label)
    return J.REPO / "traces" / board.name / name, f"{_trace_root(board)}/{name}"


def _fetch(board, remote: str, local: Path) -> None:
    if not J.DRY_RUN:
        local.mkdir(parents=True, exist_ok=True)
    J.sh(["rsync", "-az", "-e", shlex.join(["ssh", *board.ssh_opts]), f"{board.target}:{remote}/", f"{local}/"])


def _with_tegrastats(log: str, interval: int, command: str) -> str:
    """Runs tegrastats in the background around a shell command, keeping the command's exit code. tegrastats gets
    no inherited stdio (a leftover must never hold the SSH channel open) and is stopped on any exit of the shell."""
    return (f"tegrastats --interval {interval} --logfile {q(log)} < /dev/null > /dev/null 2>&1 & JXB_TS=$!; "
            f"trap 'kill $JXB_TS 2>/dev/null' EXIT; trap 'exit 130' INT TERM HUP; {command}; rc=$?; "
            f"kill $JXB_TS 2>/dev/null; wait $JXB_TS 2>/dev/null; exit $rc")


# The board's power, clock and thermal state as path:value lines (sysfs of the board host, no root, ~25 ms): power
# mode, CPU policies, devfreq devices (GPU, EMC = bwmgr, video and vision engines), CPU idle states, GPU rail gating,
# fan, temperatures. jetson_clocks shows as minimum = maximum and disabled idle states.
BOARD_STATE = (
    'echo "clock:$(date +%s.%N) $(cut -d" " -f1 /proc/uptime)"; '   # the board's wall clock and uptime: time axis
    'echo "nvpmodel:$(nvpmodel -q 2>/dev/null | sed -n "s/^NV Power Mode: //p")"; '
    'echo "nvfancontrol:$(systemctl is-active nvfancontrol 2>/dev/null)"; c=/sys/devices/system/cpu; '
    "grep -H . $c/cpufreq/policy*/{scaling_governor,scaling_min_freq,scaling_max_freq,scaling_cur_freq,"
    "cpuinfo_min_freq,cpuinfo_max_freq} $c/cpu[0-9]*/cpuidle/state*/disable "
    "/sys/class/devfreq/*/{governor,min_freq,max_freq,cur_freq} /sys/devices/platform/gpu.0/railgate_enable "
    "/sys/devices/platform/pwm-fan*/hwmon/hwmon*/pwm[0-9] /sys/class/thermal/thermal_zone*/{type,temp} "
    "2>/dev/null; true")


def with_ros_trace(remote: str, command: str, session: str) -> str:
    """Runs a board-host command inside an LTTng userspace session that records ROS 2's tracepoints (`tracetools`,
    which the ROS libraries link against). No root: lttng starts a session daemon for the user, and processes of the
    user register with it. Afterwards babeltrace converts the trace to text with the board's clock in seconds
    (ros2.txt; its warnings, e.g. discarded events, in ros2.log); `.ros2-done` marks the end."""
    lt = f"{remote}/lttng"
    start = (f"lttng create {q(session)} --output={q(lt)} > /dev/null && "
             f"lttng enable-channel --userspace --session={q(session)} --subbuf-size=1M --num-subbuf=8 jxb > /dev/null && "
             f"lttng enable-event --userspace --session={q(session)} --channel=jxb 'ros2:*' > /dev/null && "
             f"lttng add-context --userspace --session={q(session)} --channel=jxb -t vpid -t vtid -t procname > /dev/null && "
             f"lttng start {q(session)} > /dev/null")
    stop = (f"lttng stop {q(session)} > /dev/null 2>&1; lttng destroy {q(session)} > /dev/null 2>&1; "
            f"babeltrace --clock-seconds --no-delta {q(lt)} > {q(remote + '/ros2.txt')} 2> {q(remote + '/ros2.log')}")
    script = (f"mkdir -p {q(remote)}; traced=; if command -v lttng > /dev/null && {start}; then traced=1; else "
              f"echo '[jxb] no ROS 2 trace: lttng is missing or failed on this board' >&2; fi; "
              f"trap : INT TERM HUP; ( {command} ); rc=$?; if [ -n \"$traced\" ]; then {stop}; fi; "
              f"touch {q(remote + '/.ros2-done')}; exit $rc")
    return f"bash -c {q(script)}"


def with_board_state(remote: str, command: str) -> str:
    """Records the board state (BOARD_STATE) into the trace directory before and after a board-host command, keeping
    its exit code; inside the measurement lock, so another user's jetson_clocks shows. The command runs in a
    subshell, so its own traps and exit stay there. The trap keeps the shell alive for the end state after Ctrl-C
    (a trap, unlike an ignored signal, is not inherited: the command still gets SIGINT)."""
    script = (f"mkdir -p {q(remote)}; ( {BOARD_STATE} ) > {q(remote + '/board_state_start.txt')}; "
              f"trap : INT TERM HUP; ( {command} ); rc=$?; "
              f"( {BOARD_STATE} ) > {q(remote + '/board_state_end.txt')}; exit $rc")
    return f"bash -c {q(script)}"


def clock_offset(board, rounds: int = 8) -> dict | None:
    """The board's clock against this host's (offset_s = board - host): one SSH connection answers a few requests
    with the board's time; the fastest round trip bounds the error (rtt_s / 2). Boards may run without NTP (the
    Nano's clock is at 1970), so this is what puts their timestamps on a common time axis."""
    if J.DRY_RUN:
        return None
    proc = subprocess.Popen(["ssh", *board.ssh_opts, board.target, "while read -r _; do date +%s.%N; done"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    best = None
    try:
        for i in range(rounds + 1):
            t0 = time.time()
            proc.stdin.write("x\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            t1 = time.time()
            if not line.strip():
                return None
            if i and (best is None or t1 - t0 < best[1]):   # the first answer includes the connection setup
                best = (float(line) - (t0 + t1) / 2, t1 - t0)
    except (OSError, ValueError):
        return None
    finally:
        proc.kill()
        proc.wait()
    return {"offset_s": round(best[0], 6), "rtt_s": round(best[1], 6)} if best else None


def _save(board, p, a, kind: str, local: Path, remote: str, started: str, wall: float, rc: int, **extra) -> None:
    _fetch(board, remote, local)
    if J.DRY_RUN:
        return
    if not a.keep:
        board.ssh(f"rm -rf {q(remote)}", check=False)
    meta = {"kind": kind, "board": board.name, "host": board.host, "profile": p.name, "ros_distro": p.distro,
            "label": a.label, "command": list(a.cmd), "started": started, "wall_s": round(wall, 3), "rc": rc,
            "clock": clock_offset(board), "jxb": J.version_string(), **extra}
    rt = J.foreign_image(p)
    if rt:   # which image the stack ran in, as the profile pins it (deploy and fetch check the board's copy)
        meta["runtime_image"] = {k: rt[k] for k in ("image", "layers", "pull", "gpu") if k in rt}
    (local / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    summary = analyze(local)
    print(to_json(summary) if a.json else format_summary(summary))
    J.info(f"trace saved: {local}")


# ------------------------------------------------------------------------------------------------- nsys
def cmd_nsys(p, a) -> None:
    if not a.cmd:
        J.fail("usage: jxb trace nsys NAME [options] -- CMD ...")
    board = J.Board(a.name, p)
    ws = Path(a.ws or Path.cwd()).resolve()
    local, remote = _new_trace(board, "nsys", a.label)
    nsys = board.cfg.get("nsys", "nsys")   # the board host's, for the export
    rep = f"{remote}/report"
    prof = [_nsys(p, board), "profile", "--output", rep, "--force-overwrite", "true", "--trace", a.trace,
            "--sample", a.sample, "--cpuctxsw", a.sample, "--kill", "2"]   # SIGINT: ROS nodes shut down cleanly
    if a.duration:
        prof += ["--duration", str(a.duration)]
    if a.delay:
        prof += ["--delay", str(a.delay)]
    prof += [x for arg in a.nsys_arg for x in shlex.split(arg)]
    cmd = J.board_launch_args(board, ws, a.cmd)   # workspace launch files -> their deployed copies
    script = _on_board(p, board, ws, shlex.join(prof + cmd), remote, _tty(), a.tegrastats, a.interval)
    J.info(f"nsys on {board.name}: {shlex.join(a.cmd)} (Ctrl-C ends the recording and keeps the report)")
    started, t0 = _now(), time.time()
    rc = board.ssh(locked(board, f"jxb trace nsys {local.name}", with_board_state(remote, script), a), tty=_tty(),
                   check=False)
    wall = time.time() - t0
    J.info("exporting the report to SQLite on the board")
    board.ssh(f"out=$({nsys} export --type sqlite --force-overwrite true --output {q(rep + '.sqlite')} "
              f"{q(rep + '.nsys-rep')} 2>&1) || echo \"$out\" | tail -5", check=False)   # progress bars only on errors
    _save(board, p, a, "nsys", local, remote, started, wall, rc, trace=a.trace, sample=a.sample,
          interval_ms=a.interval if a.tegrastats else None)


def _union_ns(rows) -> int:
    total, start, end = 0, None, None
    for s, e in rows:
        if end is None or s > end:
            if end is not None:
                total += end - start
            start, end = s, e
        elif e > end:
            end = e
    return total + (end - start if end is not None else 0)


def nsys_summary(db: Path, top: int = 12) -> dict:
    """Kernel/memcpy/API/NVTX/OS-runtime/CPU-sample statistics from an `nsys export --type sqlite` database."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}

    def cols(t: str) -> set[str]:
        return {r[1] for r in con.execute(f"PRAGMA table_info({t})")}

    def grouped(sql: str) -> list[dict]:
        return [{"name": n, "count": c, "total_ms": round(tot / 1e6, 3), "avg_us": round(tot / c / 1e3, 2),
                 "max_us": round(mx / 1e3, 2)} for n, c, tot, mx in con.execute(sql)]

    def with_dists(rows: list[dict], sql: str) -> list[dict]:
        """Adds the duration distribution (us) of each row, with the samples; sql selects (name, start in ns,
        duration in ns) WHERE name IN ({})."""
        if rows:
            durs: dict[str, list[tuple[float, float]]] = defaultdict(list)
            for n, start, ns in con.execute(sql.format(",".join("?" * len(rows))), [r["name"] for r in rows]):
                durs[n].append((start / 1e9, ns / 1e3))
            for r in rows:
                pts = sorted(durs.get(r["name"], []))
                r["dist"] = keep(distribution((x for _, x in pts), "us"), pts, "nsys")
        return rows

    out: dict = {"errors": []}
    spans = [con.execute(f"SELECT min(start), max(end) FROM {t}").fetchone()
             for t in ("CUPTI_ACTIVITY_KIND_KERNEL", "CUPTI_ACTIVITY_KIND_RUNTIME", "OSRT_API", "NVTX_EVENTS")
             if t in tables]
    spans = [s for s in spans if s[0] is not None and s[1] is not None]
    t0, t1 = (min(s[0] for s in spans), max(s[1] for s in spans)) if spans else (0, 0)
    out["span_s"] = round((t1 - t0) / 1e9, 3)

    def section(key: str, fn) -> None:
        try:
            out[key] = fn()
        except sqlite3.Error as e:   # schema differences between nsys versions: keep the other sections
            out["errors"].append(f"{key}: {e}")

    K = "CUPTI_ACTIVITY_KIND_KERNEL"
    if K in tables:
        def gpu() -> dict:
            name = "shortName" if "shortName" in cols(K) else "demangledName"
            ks = grouped(f"SELECT s.value, count(*), sum(k.end - k.start), max(k.end - k.start) FROM {K} k "
                         f"JOIN StringIds s ON s.id = k.{name} GROUP BY k.{name} ORDER BY 3 DESC")
            total = sum(k["total_ms"] for k in ks)
            for k in ks:
                k["pct"] = round(100 * k["total_ms"] / total, 1) if total else 0.0
            busy = _union_ns(con.execute(f"SELECT start, end FROM {K} ORDER BY start"))
            with_dists(ks[:top], f"SELECT s.value, k.start, k.end - k.start FROM {K} k "
                                 f"JOIN StringIds s ON s.id = k.{name} WHERE s.value IN ({{}})")
            return {"kernel_launches": sum(k["count"] for k in ks), "kernel_time_ms": round(total, 3),
                    "busy_ms": round(busy / 1e6, 3),
                    "busy_pct": round(100 * busy / (t1 - t0), 1) if t1 > t0 else None, "top_kernels": ks[:top]}
        section("gpu", gpu)
    M = "CUPTI_ACTIVITY_KIND_MEMCPY"
    if M in tables:
        kinds = {1: "HtoD", 2: "DtoH", 8: "DtoD", 9: "HtoH", 10: "PtoP"}   # CUpti_ActivityMemcpyKind
        section("memcpy", lambda: [
            {"kind": kinds.get(k, str(k)), "count": c, "mb": round(b / 1e6, 3), "total_ms": round(t / 1e6, 3)}
            for k, c, b, t in con.execute(f"SELECT copyKind, count(*), sum(bytes), sum(end - start) FROM {M} "
                                          "GROUP BY copyKind ORDER BY 4 DESC")])
    R = "CUPTI_ACTIVITY_KIND_RUNTIME"
    if R in tables:
        section("cuda_api", lambda: with_dists(grouped(
            f"SELECT s.value, count(*), sum(r.end - r.start), max(r.end - r.start) FROM {R} r "
            f"JOIN StringIds s ON s.id = r.nameId GROUP BY r.nameId ORDER BY 3 DESC LIMIT {top}"),
            f"SELECT s.value, r.start, r.end - r.start FROM {R} r JOIN StringIds s ON s.id = r.nameId "
            "WHERE s.value IN ({})"))
    N = "NVTX_EVENTS"
    if N in tables:
        def nvtx() -> list[dict]:
            if "textId" in cols(N):
                name, join = "coalesce(n.text, s.value)", "LEFT JOIN StringIds s ON s.id = n.textId"
            else:
                name, join = "n.text", ""
            return with_dists(
                grouped(f"SELECT {name} AS label, count(*), sum(n.end - n.start), max(n.end - n.start) "
                        f"FROM {N} n {join} WHERE n.end > n.start GROUP BY label ORDER BY 3 DESC LIMIT {top}"),
                f"SELECT {name}, n.start, n.end - n.start FROM {N} n {join} WHERE n.end > n.start AND {name} IN ({{}})")
        section("nvtx", nvtx)
    O = "OSRT_API"
    if O in tables:
        section("os_runtime", lambda: with_dists(grouped(
            f"SELECT s.value, count(*), sum(o.end - o.start), max(o.end - o.start) FROM {O} o "
            f"JOIN StringIds s ON s.id = o.nameId GROUP BY o.nameId ORDER BY 3 DESC LIMIT {top}"),
            f"SELECT s.value, o.start, o.end - o.start FROM {O} o JOIN StringIds s ON s.id = o.nameId "
            "WHERE s.value IN ({})"))
    if "SAMPLING_CALLCHAINS" in tables:   # leaf functions of the CPU samples (--sample process-tree)
        section("cpu_samples", lambda: [
            {"function": f, "samples": n} for f, n in con.execute(
                "SELECT s.value, count(*) FROM SAMPLING_CALLCHAINS c JOIN StringIds s ON s.id = c.symbol "
                "WHERE c.stackDepth = 0 GROUP BY c.symbol ORDER BY 2 DESC LIMIT ?", (top,))])
    if "PROCESSES" in tables:
        section("processes", lambda: [{"pid": pid, "name": n} for pid, n in
                                      con.execute("SELECT pid, name FROM PROCESSES ORDER BY pid")])
    if not out["errors"]:
        del out["errors"]
    return out


# ------------------------------------------------------------------------------------------- tegrastats
_TS = {
    "ram": re.compile(r"\bRAM (\d+)/(\d+)MB"),
    "swap": re.compile(r"\bSWAP (\d+)/(\d+)MB"),
    "cpu": re.compile(r"\bCPU \[([^\]]*)\]"),
    "gpu": re.compile(r"\bGR3D_FREQ (\d+)%(?:@\[?(\d+)\]?)?"),
    "emc": re.compile(r"\bEMC_FREQ (\d+)%(?:@(\d+))?"),
    "temp": re.compile(r"\b([A-Za-z][\w]*)@(-?\d+(?:\.\d+)?)C\b"),
    "rail": re.compile(r"\b([A-Z][A-Z0-9_]+) (\d+)mW/(\d+)mW"),
}


def parse_tegrastats(line: str) -> dict | None:
    """One tegrastats line -> flat dict (ram_used_mb, cpu_avg_pct, gpu_pct, temp_<zone>_c, power_<rail>_mw ...)."""
    m = _TS["ram"].search(line)
    if not m:
        return None
    s: dict = {"ram_used_mb": int(m[1]), "ram_total_mb": int(m[2])}
    if m := _TS["swap"].search(line):
        s["swap_used_mb"] = int(m[1])
    if m := _TS["cpu"].search(line):
        loads, freqs = [], []
        for core in m[1].split(","):
            pct, sep, mhz = core.strip().partition("%@")
            if sep and pct.isdigit():
                loads.append(int(pct))
                if mhz.isdigit():
                    freqs.append(int(mhz))
        if loads:
            s.update(cpu_avg_pct=round(statistics.fmean(loads), 1), cpu_max_pct=max(loads), cpu_online=len(loads))
        if freqs:
            s["cpu_mhz"] = max(freqs)
    if m := _TS["gpu"].search(line):
        s["gpu_pct"] = int(m[1])
        if m[2]:
            s["gpu_mhz"] = int(m[2])
    if m := _TS["emc"].search(line):
        s["emc_pct"] = int(m[1])
    for zone, temp in _TS["temp"].findall(line):
        s[f"temp_{zone.lower()}_c"] = float(temp)
    for rail, cur, _avg in _TS["rail"].findall(line):
        s[f"power_{rail.lower()}_mw"] = int(cur)
    return s


TEGRASTATS_STAMP_RE = re.compile(r"^(\d\d)-(\d\d)-(\d{4}) (\d\d):(\d\d):(\d\d) ")


def tegrastats_interval(stamps: list[float | None], nominal_s: float) -> float:
    """tegrastats' real sampling interval: its lines carry the board's clock to the second, and a linear fit over a
    recording of 30 s or more pins the interval down to < 0.5 % (0.1 % over 25 minutes); on the Nano it is
    1.2-1.5 % longer than --interval (F67). Shorter recordings, or a fit far from nominal, keep the nominal one."""
    pts = [(i, t) for i, t in enumerate(stamps) if t is not None]
    if len(pts) < 3 or pts[-1][1] - pts[0][1] < 30:
        return nominal_s
    slope = statistics.linear_regression([i for i, _ in pts], [t for _, t in pts]).slope
    return slope if abs(slope / nominal_s - 1) < 0.05 else nominal_s


def tegrastats_summary(log: Path, interval_ms: int) -> dict:
    samples, stamps = [], []
    for line in log.read_text(errors="replace").splitlines():
        s = parse_tegrastats(line)
        if s:
            samples.append(s)
            m = TEGRASTATS_STAMP_RE.match(line)
            stamps.append(dt.datetime(int(m[3]), int(m[1]), int(m[2]), int(m[4]), int(m[5]), int(m[6])).timestamp()
                          if m else None)
    interval = tegrastats_interval(stamps, interval_ms / 1000)
    keys = sorted({k for s in samples for k in s})
    with open(log.with_suffix(".csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["t_s", *keys])
        w.writeheader()
        for i, s in enumerate(samples):
            w.writerow({"t_s": round(i * interval, 3), **s})
    metrics = {}
    for k in keys:
        vals = [s[k] for s in samples if k in s]
        metrics[k] = {"mean": round(statistics.fmean(vals), 2), "min": min(vals), "max": max(vals)}
    out = {"samples": len(samples), "interval_ms": interval_ms, "interval_real_ms": round(interval * 1000, 2),
           "duration_s": round(len(samples) * interval, 2), "metrics": metrics, "csv": log.with_suffix(".csv").name}
    vin = [s["power_vdd_in_mw"] for s in samples if "power_vdd_in_mw" in s]
    if vin:   # board input power integrated over the recording
        out["energy_j"] = round(sum(vin) * interval / 1000, 2)
    return out


def _sample_line(s: dict) -> str:
    parts = [f"{s.get('t_s', 0):7.1f}s"]
    if "cpu_avg_pct" in s:
        parts.append(f"CPU {s['cpu_avg_pct']:4.0f}% (max {s['cpu_max_pct']:3d}%) @{s.get('cpu_mhz', '?')}MHz")
    if "gpu_pct" in s:
        parts.append(f"GPU {s['gpu_pct']:3d}%" + (f" @{s['gpu_mhz']}MHz" if "gpu_mhz" in s else ""))
    if "emc_pct" in s:
        parts.append(f"EMC {s['emc_pct']:3d}%")
    parts.append(f"RAM {s['ram_used_mb'] / 1024:.1f}/{s['ram_total_mb'] / 1024:.1f}G")
    if "power_vdd_in_mw" in s:
        parts.append(f"VDD_IN {s['power_vdd_in_mw'] / 1000:5.2f}W")
    temps = [v for k, v in s.items() if k.startswith("temp_")]
    if temps:
        parts.append(f"max {max(temps):.1f}C")
    return "  ".join(parts)


def cmd_tegrastats(p, a) -> None:
    board = J.Board(a.name, p)
    if a.live:
        proc = subprocess.Popen(["ssh", *board.ssh_opts, board.target, f"exec tegrastats --interval {a.interval}"],
                                stdout=subprocess.PIPE, text=True)
        t = 0.0
        try:
            for line in proc.stdout:
                s = parse_tegrastats(line)
                if s is None:
                    continue
                s["t_s"] = round(t, 3)
                print(json.dumps(s) if a.json else _sample_line(s), flush=True)
                t += a.interval / 1000
                if a.duration and t >= a.duration:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            proc.terminate()
        return
    local, remote = _new_trace(board, "tegrastats", a.label)
    log = f"{remote}/tegrastats.log"
    if a.cmd:
        ws = Path(a.ws or Path.cwd()).resolve()
        run = (["timeout", "--foreground", "-s", "INT", str(a.duration)] if a.duration else []) + \
            J.board_launch_args(board, ws, a.cmd)
        script = _on_board(p, board, ws, shlex.join(run), remote, _tty(), tegrastats=True, interval=a.interval)
    else:
        command = f"timeout {a.duration or 10} tegrastats --interval {a.interval} --logfile {q(log)}; true"
        script = f"bash -c {q(f'mkdir -p {q(remote)}; {command}')}"
    J.info(f"tegrastats on {board.name} every {a.interval} ms"
           + (f" while running: {shlex.join(a.cmd)}" if a.cmd else f" for {a.duration or 10} s"))
    started, t0 = _now(), time.time()
    rc = board.ssh(locked(board, f"jxb trace tegrastats {local.name}", with_board_state(remote, script), a),
                   tty=_tty() and bool(a.cmd), check=False)
    _save(board, p, a, "tegrastats", local, remote, started, time.time() - t0, rc, interval_ms=a.interval)


# ------------------------------------------------------------------------------------------- ROS 2 trace
def cmd_ros(p, a) -> None:
    """ROS 2 callbacks, topics and executors with LTTng (with_ros_trace): while CMD runs, or for --duration. Start
    the nodes inside the recording (CMD, or jxb launch --ros-trace) to see which topic or timer each callback serves."""
    board = J.Board(a.name, p)
    if J.uses_container(p, board):
        J.fail("ROS 2 tracing runs natively for now (--mode native): processes in the runtime container don't reach "
               "the board's LTTng session daemon")
    local, remote = _new_trace(board, "ros", a.label)
    if a.cmd:
        ws = Path(a.ws or Path.cwd()).resolve()
        run = (["timeout", "--foreground", "-s", "INT", str(a.duration)] if a.duration else []) + \
            J.board_launch_args(board, ws, a.cmd)
        inner = J.board_exec(p, board, J.board_env_script(p, board, ws) + shlex.join(run), tty=_tty())
    else:
        inner = f"sleep {a.duration or 10}"
    if a.tegrastats:
        inner = _with_tegrastats(f"{remote}/tegrastats.log", a.interval, inner)
    J.info(f"ROS 2 trace on {board.name}" + (f": {shlex.join(a.cmd)}" if a.cmd else f" for {a.duration or 10} s"))
    started, t0 = _now(), time.time()
    script = with_board_state(remote, with_ros_trace(remote, inner, f"jxb-{local.name}"))
    rc = board.ssh(locked(board, f"jxb trace ros {local.name}", script, a), tty=_tty() and bool(a.cmd), check=False)
    _save(board, p, a, "ros", local, remote, started, time.time() - t0, rc,
          interval_ms=a.interval if a.tegrastats else None)


# ------------------------------------------------------------------------------------------ kernel trace
FTRACE_RE = re.compile(r"^\s*(?P<comm>.+?)-(?P<pid>\d+)\s+(?:\(\s*(?P<tgid>[\d-]+)\)\s+)?\[(?P<cpu>\d+)\]\s+"
                       r"(?:[\w.]{4,8}\s+)?(?P<ts>\d+\.\d+):\s+(?P<event>\w+):\s?(?P<args>.*)$")
SWITCH_RE = re.compile(r"prev_comm=(?P<pc>.*?) prev_pid=(?P<pp>-?\d+) prev_prio=(?P<ppr>-?\d+) "
                       r"prev_state=(?P<ps>\S+) ==> next_comm=(?P<nc>.*?) next_pid=(?P<np>-?\d+) "
                       r"next_prio=(?P<npr>-?\d+)")
WAKEUP_RE = re.compile(r"comm=(?P<comm>.*?) pid=(?P<pid>\d+) prio=(?P<prio>-?\d+)")
IRQ_RE = re.compile(r"irq=(?P<irq>\d+)(?: name=(?P<name>\S+))?")
SOFTIRQ_RE = re.compile(r"vec=(?P<vec>\d+) \[action=(?P<action>\w+)\]")


def _pct(vals: list[float], p: float) -> float:
    return vals[min(len(vals) - 1, int(p * len(vals)))]


# ----------------------------------------------------------------------------- distributions and histograms
# Every distribution in summary.json (latencies, durations, rates, numeric bag values) has the same form:
#   {"unit", "n", "min", "mean", "stdev", "p1", "p50", "p90", "p95", "p99", "p999", "max",
#    "hist": {"scale": "linear"|"log", "lo", "hi", "counts": [HIST_BINS counts]}, "tail": {...} (tail_summary)}
# The histogram spans min..max; its bins are log-spaced when all values are positive and span more than a factor 3
# (latencies: most short, a long tail), so the bulk keeps its shape next to far outliers. Durations of 0 (below the
# clock's resolution: ftrace counts in microseconds) don't prevent that: the log bins then start at the smallest
# positive value, and the zeros count into the first bin. histograms.html and the comparison's plot re-bin the
# histogram onto their own axes; percentiles are exact (nearest rank, like _pct).
HIST_BINS = 64
PCTS = (("p1", 0.01), ("p50", 0.5), ("p90", 0.9), ("p95", 0.95), ("p99", 0.99), ("p999", 0.999))
UNICODE: bool | None = None   # µs; None: if stdout is UTF-8 and JXB_ASCII is unset (jxb_plot, histograms.html: True)
TIME_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0}


def _uni() -> bool:
    if UNICODE is not None:
        return UNICODE
    return not os.environ.get("JXB_ASCII") and "utf" in (getattr(sys.stdout, "encoding", None) or "").lower()


def _sig(v: float, digits: int = 5) -> float:
    return float(f"{v:.{digits}g}")


def distribution(values, unit: str | None = None, bins: int = HIST_BINS) -> dict | None:
    """Statistics and histogram of values (the form above), None without values. NaN and infinite values (a node
    publishing NaN) are left out and counted in "nonfinite"."""
    v, bad = [], 0
    for x in values:
        if math.isfinite(x):
            v.append(x)
        else:
            bad += 1
    v.sort()
    if not v:
        return None
    n, lo, hi = len(v), v[0], v[-1]
    mean = math.fsum(v) / n
    sd = math.sqrt(math.fsum((x - mean) ** 2 for x in v) / (n - 1)) if n > 1 else 0.0
    first = v[bisect.bisect_right(v, 0.0)] if hi > 0 else None   # smallest positive value
    log = first is not None and hi > 3 * first and (lo > 0 or (lo == 0 and unit in TIME_UNITS))
    h_lo = first if log else lo
    counts = [0] * (bins if hi > h_lo else 1)
    if hi > h_lo:
        k = bins / (math.log(hi / h_lo) if log else hi - h_lo)
        for x in v:
            counts[min(bins - 1, int((math.log(x / h_lo) if log else x - h_lo) * k) if x > h_lo else 0)] += 1
    else:
        counts[0] = n
    return {"unit": unit, "n": n, "min": _sig(lo), "mean": _sig(mean), "stdev": _sig(sd),
            **{k: _sig(_pct(v, p)) for k, p in PCTS}, "max": _sig(hi),
            "hist": {"scale": "log" if log else "linear", "lo": _sig(h_lo), "hi": _sig(hi), "counts": counts},
            **({"nonfinite": bad} if bad else {})}


def tail_summary(series: list[tuple[float, float]], below: float | None = None) -> dict | None:
    """Outliers of a time-ordered series [(t in s, value)] and when they happened. An outlier lies above Tukey's outer
    fence Q3 + 3 IQR, with the IQR at least a tenth of the median, so steady or quantized values don't turn every
    deviation into an outlier; with `below` (rates: drops), a value below it. warmup: the outliers that open the
    series, before its first normal value (the first inference after a start); steady: the statistics without
    them. Times are seconds after the series' first value. None for fewer than 10 values."""
    vals = sorted(v for _, v in series)
    if len(vals) < 10:
        return None
    if below is None:
        q1, q2, q3 = _pct(vals, 0.25), _pct(vals, 0.5), _pct(vals, 0.75)
        fence = q3 + 3 * max(q3 - q1, 0.1 * abs(q2))
        out = [v > fence for _, v in series]
        side = {"above": _sig(fence)}
    else:
        out = [v < below for _, v in series]
        side = {"below": _sig(below)}
    warmup = next((i for i, o in enumerate(out) if not o), len(out))
    run = longest = 0
    for o in out:
        run = run + 1 if o else 0
        longest = max(longest, run)
    t0 = series[0][0]
    worst = sorted((p for p, o in zip(series, out) if o), key=lambda p: p[1], reverse=below is None)[:3]
    steady = sorted(v for _, v in series[warmup:])
    return {**side, "n": len(out), "outliers": sum(out), "share_pct": round(100 * sum(out) / len(out), 2),
            "warmup": warmup,
            "warmup_worst": _sig(max(v for _, v in series[:warmup]) if below is None
                                 else min(v for _, v in series[:warmup])) if warmup else None,
            "longest_run": longest, "worst": [[round(t - t0, 2), _sig(v)] for t, v in worst],
            "steady": {"n": len(steady), "p50": _sig(_pct(steady, 0.5)), "p99": _sig(_pct(steady, 0.99)),
                       "max": _sig(steady[-1])} if steady else None}


SAMPLE_CLOCKS = ("board", "ftrace", "nsys")


def keep(d: dict | None, pts, clock: str | None) -> dict | None:
    """Attaches a distribution's raw values, [(t in s, value)] in time order, for samples.json.gz (analyze(); the
    analysis image's statistics, change points and tail fits need them, the histogram is not enough); to_json leaves
    keys that start with "_" out. clock, the clock of t, which jxb_frames.py maps to this host's: "board" (the
    board's wall clock), "ftrace" (the kernel trace's, seconds since boot), "nsys" (since the nsys session's start);
    None: the values have no times of their own. Non-finite values are left out, like in the distribution."""
    if d is not None:
        pts = [(t, v) for t, v in pts if math.isfinite(v)]
        d["_samples"] = {"clock": clock, "t": [round(t, 6) for t, _ in pts] if clock else None,
                         "v": [_sig(v, 6) for _, v in pts]}
    return d


def public(obj):
    """obj without the keys that start with "_" (the raw values keep() attached), at any depth."""
    if isinstance(obj, dict):
        return {k: public(v) for k, v in obj.items() if not (isinstance(k, str) and k.startswith("_"))}
    if isinstance(obj, list):
        return [public(v) for v in obj]
    return obj


def gaps_ms(times: list[float]) -> list[float]:
    """The intervals in ms between event times in s (sorted first)."""
    times = sorted(times)
    return [(b - a) * 1e3 for a, b in zip(times, times[1:])]


def jitter_summary(gaps: list[float], period_ms: float | None = None, times: list[float] | None = None,
                   clock: str | None = None) -> dict | None:
    """Intervals between events (ms) as a distribution, against the nominal period (a timer's) or, without one,
    their median. late: intervals longer than 1.5 periods; missed (nominal period only): the periods without an
    event, from the time span and the number of events. A timer that runs late and then on schedule again misses
    nothing, and messages delivered in bursts (at the rate probe: 2.6-18.5 ms for 10 ms, F94) are late without being
    lost, so missed doesn't count late intervals. jitter: the intervals' standard deviation, spread: p99 - p1. None
    for fewer than 2 intervals. times (each interval's end) and clock keep the intervals as samples."""
    d = distribution(gaps, "ms") if len(gaps) >= 2 else None
    if d is None:
        return None
    keep(d, zip(times if times is not None else [0.0] * len(gaps), gaps), clock if times is not None else None)
    period = period_ms or d["p50"]
    late = sum(g > 1.5 * period for g in gaps) if period > 0 else 0
    return {"period_ms": _sig(period), "nominal": bool(period_ms), "late": late,
            "missed": max(0, round(math.fsum(gaps) / period) - len(gaps)) if period_ms else None,
            "jitter_ms": d["stdev"],
            "spread_ms": _sig(d["p99"] - d["p1"]), "interval": d}


def hist_edges(h: dict) -> list[float]:
    k, lo, hi = len(h["counts"]), h["lo"], h["hi"]
    if h["scale"] == "log":
        return [lo * (hi / lo) ** (i / k) for i in range(k + 1)]
    return [lo + (hi - lo) * i / k for i in range(k + 1)]


def _nice125(x: float, up: bool) -> float:
    """The value of the 1-2-5 sequence (..., 0.5, 1, 2, 5, 10, ...) next to x > 0, at or above it (up) or below."""
    e = math.floor(math.log10(x))
    for m in ((1, 2, 5, 10) if up else (10, 5, 2, 1)):
        c = m * 10.0 ** e
        if (c >= x * (1 - 1e-3)) if up else (c <= x * (1 + 1e-3)):   # 0.9998 ms (float noise): 1 ms
            return c
    return x


def _step(span: float) -> float:
    """A 1-2-5 step that divides span into about four parts."""
    return _nice125(span / 4, True) if span > 0 else 1.0


def hist_axis(dists: list[dict | None], zero: bool = False, snap: bool = True) -> tuple[str, float, float]:
    """A display axis (scale, lo, hi) that covers the distributions' histograms: log when they are positive and span
    more than a factor 3, else linear; zero: linear from 0 (rates). snap: bounds on round numbers (axes with labels)."""
    ds = [d for d in dists if d]
    lo, hi = min(d["hist"]["lo"] for d in ds), max(d["hist"]["hi"] for d in ds)
    if lo <= 0 < hi and all(d.get("unit") in TIME_UNITS and d["min"] >= 0 for d in ds):
        # durations: 0 is below the clock's resolution, the first cell of a log axis shows it
        lo = min((d["hist"]["lo"] for d in ds if d["hist"]["lo"] > 0), default=lo)
    if zero:
        return "linear", min(lo, 0.0), hi if hi > min(lo, 0.0) else 1.0
    if lo > 0 and hi > 3 * lo:
        return ("log", _nice125(lo, False), _nice125(hi, True)) if snap else ("log", lo, hi)
    if hi <= lo:   # one value: in the middle
        pad = abs(lo) * 0.1 or 1.0
        return "linear", lo - pad, hi + pad
    if snap:
        st = _step(hi - lo)
        lo, hi = math.floor(lo / st + 1e-9) * st, math.ceil(hi / st - 1e-9) * st
    return "linear", lo, hi


def _pos(x: float, axis: tuple[str, float, float]) -> float:
    scale, lo, hi = axis
    if scale == "log":
        return math.log(x / lo) / math.log(hi / lo) if x > 0 else -1.0
    return (x - lo) / (hi - lo)


def rebin(d: dict, axis: tuple[str, float, float], cells: int) -> list[float]:
    """A distribution's histogram as counts in `cells` equal cells of axis: each bin's count spreads over the cells
    it overlaps; values outside the axis go to its first or last cell."""
    h, out = d["hist"], [0.0] * cells
    if len(h["counts"]) == 1 or h["hi"] <= h["lo"]:
        out[min(cells - 1, max(0, int(_pos(h["lo"], axis) * cells)))] += sum(h["counts"])
        return out
    edges = hist_edges(h)
    for i, n in enumerate(h["counts"]):
        if not n:
            continue
        a = min(cells, max(0.0, _pos(edges[i], axis) * cells))
        b = min(cells, max(0.0, _pos(edges[i + 1], axis) * cells))
        if b - a < 1e-9:
            out[min(cells - 1, int(a))] += n
            continue
        for c in range(int(a), min(cells, math.ceil(b))):
            share = min(b, c + 1) - max(a, c)
            if share > 0:
                out[c] += n * share / (b - a)
    return out


def _unit(unit: str | None) -> str:
    return (unit or "").replace("us", "µs" if _uni() else "us")


def _tick(v: float, unit: str | None) -> str:
    """A tick label: times in the unit that fits (1 ms, 500µs), else the number."""
    if unit in TIME_UNITS and v > 0:
        s = v * TIME_UNITS[unit]
        for u in ("s", "ms", "us", "ns"):
            if s >= TIME_UNITS[u] * (1 - 1e-9) or u == "ns":
                return f"{s / TIME_UNITS[u]:g}{_unit(u)}"
    return f"{v:g}"


def _num(v, digits: int = 4) -> str:
    """A table number with `digits` significant digits, without an exponent where possible."""
    if v is None:
        return "-"
    if isinstance(v, int):
        return str(v)
    if 1e3 - 0.05 <= abs(v) < 1e15:   # 9999.6 -> 10000, not 1e+04
        whole = len(f"{abs(v):.0f}")
        return f"{v:.{max(0, digits - whole)}f}"
    return f"{v:.{digits}g}" if v else "0"


def _grid(header: list[str], rows: list[list[str]], align: str) -> list[str]:
    """Aligned text table: per column r (right) or l (left); the last column is not padded."""
    widths = [max(len(c) for c in col) for col in zip(header, *rows)]

    def line(cells: list[str]) -> str:
        return ("  " + "  ".join(c if i == len(cells) - 1 else c.rjust(w) if a == "r" else c.ljust(w)
                                 for i, (c, w, a) in enumerate(zip(cells, widths, align)))).rstrip()
    return [line(header)] + [line(r) for r in rows]


def dist_table(rows: list[list[str]], head: list[str], tail_head: list[str], align: str | None = None) -> list[str]:
    """A table of distributions' statistics: the number columns (head, right-aligned unless align says otherwise),
    then the names (tail_head, left-aligned). The histograms are in histograms.html (write_histograms)."""
    return _grid([*head, *tail_head], rows, (align or "r" * len(head)) + "l" * len(tail_head))


def _tail_text(t: dict, unit: str | None) -> str:
    """One line on a distribution's outliers (tail_summary)."""
    u = f" {_unit(unit)}" if unit else ""
    if "below" in t:   # rates: seconds below 90 % of the median
        text = (f"{t['outliers']} of {t['n']} seconds ({t['share_pct']:g} %) below "
                f"{_num(t['below'])}{u}, at most {t['longest_run']} in a row; lowest "
                + ", ".join(f"{_num(v)} at {_num(at)} s" for at, v in t["worst"]))
    else:
        text = (f"{t['outliers']} of {t['n']} ({t['share_pct']:g} %) above {_num(t['above'])}{u}; worst "
                + ", ".join(f"{_num(v)} at {_num(at)} s" for at, v in t["worst"]))
    if t["warmup"]:
        text += f"; warm-up: the first {t['warmup']} ({_num(t['warmup_worst'])}{u})"
        if t.get("steady"):
            text += f", without it p99 {_num(t['steady']['p99'])}, max {_num(t['steady']['max'])}"
    return text


def format_tails(s: dict, limit: int = 10) -> list[str]:
    """The distributions with outliers (tail_summary): bag values and rates first (the topics the user chose), then
    the others, most outliers first."""
    tails = sorted(((name, d) for name, d in distributions(s).items() if (d.get("tail") or {}).get("outliers")),
                   key=lambda nd: (_group(nd[0]) not in ("bag", "rate"), -nd[1]["tail"]["share_pct"]))   # yours first
    if not tails:
        return []
    lines = ["outliers: values above Q3 + 3 IQR, for rates seconds below 90 % of the median; warm-up: the outliers "
             "a series starts with (times: s after its first value)"]
    lines += [f"  {name}: {_tail_text(d['tail'], d.get('unit'))}" for name, d in tails[:limit]]
    if len(tails) > limit:
        lines.append(f"  ... {len(tails) - limit} more with outliers: histograms.html shows them all")
    return lines


def distributions(s: dict) -> dict[str, dict]:
    """Every distribution of a summary, by a name that stays the same in other recordings of the same stack (for
    histograms.html and `jxb trace compare --hist PATTERN`): bag TOPIC:FIELD, rate TOPIC, rate interval TOPIC,
    ros callback NODE WHAT, ros latency TOPIC, ros timer NODE WHAT, ros publish TOPIC, kernel wakeup (all tasks),
    kernel wakeup TASK, kernel irq NAME, nsys kernel|nvtx|cuda|osrt NAME. A name that repeats (two callbacks of one
    node on timers of the same period, two publishers of a topic) gets its callback address, pid or node."""
    out: dict[str, dict] = {}

    def add(name: str, d: dict | None, ref=None) -> None:
        if d and "hist" in d:
            out[name if name not in out else f"{name} [{ref}]"] = d
    for k, d in ((s.get("bag") or {}).get("series") or {}).items():
        add(f"bag {k}", d)
    for topic, r in (s.get("rates") or {}).items():
        add(f"rate {topic}", r.get("dist"))
    for topic, r in (s.get("rates") or {}).items():
        add(f"rate interval {topic}", (r.get("jitter") or {}).get("interval"))
    ros = s.get("ros") or {}
    for c in ros.get("callbacks", []):
        add(f"ros callback {c.get('node') or '?'} {c.get('what')}", c.get("dist"), c.get("callback"))
    for t in ros.get("topics", []):
        add(f"ros latency {t['topic']}", t.get("latency"))
    for t in ros.get("timers", []):
        add(f"ros timer {t.get('node') or '?'} {t.get('what')}", t.get("interval"), t.get("callback"))
    for p in ros.get("publishers", []):
        add(f"ros publish {p['topic']}", p.get("interval"), p.get("node"))
    k = s.get("kernel") or {}
    add("kernel wakeup (all tasks)", k.get("wakeup_us"))
    for t in k.get("top_tasks", []):
        add(f"kernel wakeup {t['comm']}", t.get("wakeup_us"), t.get("pid"))
    for i in k.get("irqs", []):
        add(f"kernel irq {i['name']}", i.get("dist"))
    n = s.get("nsys") or {}
    for r in (n.get("gpu") or {}).get("top_kernels", []):
        add(f"nsys kernel {r['name']}", r.get("dist"))
    for key, label in (("nvtx", "nvtx"), ("cuda_api", "cuda"), ("os_runtime", "osrt")):
        for r in n.get(key) or []:
            add(f"nsys {label} {r['name']}", r.get("dist"))
    return out


def _matches(name: str, patterns: list[str]) -> bool:
    return not patterns or any(p.lower() in name.lower() for p in patterns)


# ----------------------------------------------------------------------------- histograms.html
# The histograms are a page of their own, not part of the terminal report: DIR/histograms.html (analyze()) with every
# distribution of the recording, traces/compare/<name>/histograms.html with the compared ones on one axis each.
# Inline SVG, no scripts beyond a name filter, nothing loaded from the network: it opens from the disk.
SVG_W, SVG_H = 680, 170
SVG_PLOT = (64, 668, 30, 140)   # x0, x1, y0, y1 of the plot area
SVG_CELLS = 96
SERIES_COLORS = ("#2f6db5", "#d9822b", "#2e9a5a", "#c2384b", "#7856c2", "#8a6a3b", "#c2559f", "#4f7a8c")
MARKS = (("p50", "#2e9a5a"), ("p95", "#d9822b"), ("p99", "#c2384b"), ("max", "#777777"))


def _hist_ticks(axis: tuple[str, float, float]) -> list[float]:
    """Tick values of a histogram axis: on a log axis the decades, with 2s and 5s for three decades or fewer."""
    scale, lo, hi = axis
    if scale == "log":
        e0, e1 = math.floor(math.log10(lo)), math.ceil(math.log10(hi))
        ts = [m * 10.0 ** e for e in range(e0, e1 + 1) for m in ((1, 2, 5) if e1 - e0 <= 3 else (1,))]
        ts = [t for t in ts if lo * (1 - 1e-9) <= t <= hi * (1 + 1e-9)]
        return ts[::math.ceil(len(ts) / 10)]
    st = _step(hi - lo)
    return [0.0 if abs(k * st) < st * 1e-9 else k * st
            for k in range(math.ceil(lo / st - 1e-9), math.floor(hi / st + 1e-9) + 1)]


def svg_hist(series: list[tuple[str, dict | None]]) -> str:
    """The histogram of one distribution, or of several recordings' on one axis (as shares of their values, so
    recordings of different length compare), as an SVG: bars with their range and count on hover, p50, p95, p99
    and max marked; several: one outline per recording, its p50 dashed."""
    ds = [(k, d) for k, (_, d) in enumerate(series) if d]
    axis = hist_axis([d for _, d in ds])   # rates too from min to max: a drop to 0 Hz makes min 0
    x0, x1, y0, y1 = SVG_PLOT
    one = len(series) == 1
    unit = next((d.get("unit") for _, d in ds if d.get("unit")), None)

    def x(v: float) -> float:
        return round(x0 + min(1.0, max(0.0, _pos(v, axis))) * (x1 - x0), 1)
    scale, lo, hi = axis
    edges = [lo * (hi / lo) ** (i / SVG_CELLS) if scale == "log" else lo + (hi - lo) * i / SVG_CELLS
             for i in range(SVG_CELLS + 1)]
    if one:   # its own bins, exact counts (one bin: all values equal)
        hh = ds[0][1]["hist"]
        e = hist_edges(hh) if len(hh["counts"]) > 1 else [hh["lo"], hh["hi"]]
        bins = list(zip(e, e[1:], hh["counts"]))
        top = max(hh["counts"]) or 1
    else:
        cells = {k: [c / d["n"] for c in rebin(d, axis, SVG_CELLS)] for k, d in ds}
        top = max((max(c) for c in cells.values()), default=0.0) or 1.0
    out = [f'<svg viewBox="0 0 {SVG_W} {SVG_H}" role="img">']
    for t in _hist_ticks(axis):
        out.append(f'<line class="grid" x1="{x(t)}" x2="{x(t)}" y1="{y0}" y2="{y1}"/>'
                   f'<text x="{x(t)}" y="{y1 + 15}" text-anchor="{"end" if x(t) > x1 - 20 else "middle"}">'
                   f'{html.escape(_tick(t, unit))}</text>')
    out.append(f'<line class="axis" x1="{x0}" x2="{x1}" y1="{y1}" y2="{y1}"/>'
               f'<text x="{x0 - 6}" y="{y0 + 4}" text-anchor="end">'
               f'{_num(top) if one else f"{top * 100:.3g} %"}</text>'
               f'<text x="{x0 - 6}" y="{y1}" text-anchor="end">0</text>'
               + (f'<text x="{x1}" y="{y1 + 28}" text-anchor="end">log axis</text>' if scale == "log" else ""))
    h = y1 - y0
    for k, d in ds:
        color = SERIES_COLORS[k % len(SERIES_COLORS)]
        if one:
            for e, f, c in bins:
                if c > 0:
                    bh = max(1.0, c / top * h)
                    out.append(f'<rect x="{x(e)}" y="{round(y1 - bh, 1)}" '
                               f'width="{max(1.5, round(x(f) - x(e) - 0.4, 1))}" height="{round(bh, 1)}" '
                               f'fill="{color}"><title>{_num(e)} to {_num(f)}: {c}</title></rect>')
        else:
            pts = [f"{x0},{y1}"]
            for i, c in enumerate(cells[k]):
                yy = round(y1 - c / top * h, 1)
                pts += [f"{x(edges[i])},{yy}", f"{x(edges[i + 1])},{yy}"]
            out.append(f'<polyline points="{" ".join(pts)} {x1},{y1}" fill="none" stroke="{color}" '
                       f'stroke-width="1.4"><title>{html.escape(series[k][0])}</title></polyline>')
        if not one:
            out.append(f'<line x1="{x(d["p50"])}" x2="{x(d["p50"])}" y1="{y0}" y2="{y1}" stroke="{color}" '
                       f'stroke-width="1.2" stroke-dasharray="4 3"><title>p50 {_num(d["p50"])}</title></line>')
            continue
        # p50, p95, p99, max: marks that coincide share a label (p95=p99=max); labels that would overlap move to
        # the next row, and the last ones end at their mark when they would leave the picture
        groups: list[list] = []
        for key, mc in MARKS:
            if groups and x(d[key]) - groups[-1][0] < 2:
                groups[-1][1].append(key)
            else:
                groups.append([x(d[key]), [key], mc])
        ends: list[float] = []
        for gx, keys, mc in groups:
            label = "=".join(keys)
            w = 6.1 * len(label)
            left = gx - 3 - w if gx + 3 + w > SVG_W else gx + 3
            row = next((i for i, e in enumerate(ends) if left > e + 4), len(ends))
            ends[row:row + 1] = [left + w]
            ty = y0 - 18 + 9 * min(row, 3)
            title = ", ".join(f"{k} {_num(d[k])}" for k in keys)
            out.append(f'<line x1="{gx}" x2="{gx}" y1="{ty - 8}" y2="{y1}" stroke="{mc}" stroke-width="1.2" '
                       f'stroke-dasharray="4 3"><title>{title}</title></line>'
                       f'<text x="{round(left, 1)}" y="{ty}" fill="{mc}"><title>{title}</title>{label}</text>')
    out.append("</svg>")
    return "".join(out)


def _hist_stats(d: dict) -> str:
    return (f"n {d['n']}, mean {_num(d['mean'])}, stdev {_num(d['stdev'])}, min {_num(d['min'])}, "
            f"p50 {_num(d['p50'])}, p95 {_num(d['p95'])}, p99 {_num(d['p99'])}, p99.9 {_num(d['p999'])}, "
            f"max {_num(d['max'])}" + (f"; {d['nonfinite']} NaN/inf left out" if d.get("nonfinite") else ""))


HIST_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ --bg: #ffffff; --fg: #1d1f23; --muted: #5d636e; --line: #d5d9e0; --card: #f6f7f9; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg: #16181c; --fg: #e3e6eb; --muted: #9aa2ae; --line: #3a3f48; --card: #1f2227; }}
}}
body {{ background: var(--bg); color: var(--fg); font: 14px/1.45 system-ui, sans-serif; margin: 0 auto;
       max-width: 760px; padding: 16px; }}
h1 {{ font-size: 1.3em; margin: 0 0 4px; }} h2 {{ font-size: 1.1em; margin: 28px 0 8px; }}
h3 {{ font-size: 0.95em; margin: 0 0 4px; font-family: ui-monospace, monospace; overflow-wrap: anywhere; }}
p, .stats {{ color: var(--muted); margin: 2px 0; }} .stats {{ font-size: 0.85em; }}
section {{ background: var(--card); border: 1px solid var(--line); border-radius: 6px; padding: 10px 12px;
          margin: 10px 0; }}
svg {{ width: 100%; height: auto; display: block; margin-top: 6px; }}
svg text {{ font: 10px ui-monospace, monospace; fill: var(--muted); }}
svg .grid {{ stroke: var(--line); }} svg .axis {{ stroke: var(--muted); }}
input {{ width: 100%; box-sizing: border-box; padding: 6px 8px; margin: 12px 0 0; font: inherit;
        background: var(--card); color: var(--fg); border: 1px solid var(--line); border-radius: 4px; }}
.key {{ display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; }}
</style></head><body>
<h1>{title}</h1>
{intro}
<input id="filter" type="search" placeholder="filter by name, e.g. inference or ros callback">
{body}
<script>
document.getElementById("filter").addEventListener("input", e => {{
  const q = e.target.value.toLowerCase();
  document.querySelectorAll("section").forEach(s => {{ s.hidden = !s.dataset.name.includes(q); }});
  document.querySelectorAll("h2").forEach(h => {{
    let n = h.nextElementSibling, any = false;
    while (n && n.tagName === "SECTION") {{ any ||= !n.hidden; n = n.nextElementSibling; }}
    h.hidden = !any;
  }});
}});
</script>
</body></html>
"""


def histograms_html(title: str, intro: list[str], labels: list[str],
                    panels: list[tuple[str, list[dict | None], list[str]]]) -> str:
    """A page of histograms, grouped by source (bag, rate, ros callback, ...): per panel (name, each recording's
    distribution, notes such as the comparison against the first)."""
    global UNICODE
    keep_uni, UNICODE = UNICODE, True   # µs in the page whatever the terminal is
    try:
        esc = html.escape
        body, group = [], None
        many = len(labels) > 1
        for name, ds, notes in panels:
            if _group(name) != group:
                group = _group(name)
                body.append(f"<h2>{esc(group)}</h2>")
            unit = next((d.get("unit") for d in ds if d and d.get("unit")), None)
            rows = []
            for k, (lb, d) in enumerate(zip(labels, ds)):
                key = (f'<span class="key" style="background:{SERIES_COLORS[k % len(SERIES_COLORS)]}"></span>'
                       f"{esc(lb)}: " if many else "")
                rows.append(f'<div class="stats">{key}{esc(_hist_stats(d)) if d else "not in this recording"}</div>')
                if d and (d.get("tail") or {}).get("outliers"):
                    rows.append(f'<div class="stats">{"&nbsp;" * 4 if many else ""}outliers: '
                                f'{esc(_tail_text(d["tail"], unit))}</div>')
            rows += [f'<div class="stats">{esc(n)}</div>' for n in notes]
            body.append(f'<section data-name="{esc(name.lower())}"><h3>{esc(name)}'
                        f'{f" ({esc(_unit(unit))})" if unit else ""}</h3>{"".join(rows)}'
                        f'{svg_hist(list(zip(labels, ds)))}</section>')
        return HIST_PAGE.format(title=esc(title), intro="".join(f"<p>{esc(t)}</p>" for t in intro),
                                body="\n".join(body))
    finally:
        UNICODE = keep_uni


def write_histograms(d: Path, s: dict) -> Path | None:
    """DIR/histograms.html: every distribution of the recording (removed when it has none)."""
    path = d / "histograms.html"
    ds = distributions(s)
    if not ds:
        path.unlink(missing_ok=True)
        return None
    m = s.get("meta") or {}
    intro = [f"board {m.get('board') or '?'}, profile {m.get('profile') or '?'}, label {m.get('label') or '-'}; "
             f"{len(ds)} distributions",
             "Hover a bar for its range and count. Log axes where the values span more than a factor 3; "
             "outliers: above Q3 + 3 IQR (rates: seconds below 90 % of the median); warm-up: the outliers a series "
             "starts with."]
    path.write_text(histograms_html(f"Histograms: {s['trace']}", intro, [s["trace"]],
                                    [(name, [x], []) for name, x in ds.items()]))
    return path


def write_compare_histograms(out: Path, sums: list[dict], labels: list[str], names: list[str],
                             samples: list[dict[str, dict]] | None = None) -> Path:
    """OUT/histograms.html: the compared distributions (compare_selection), the recordings on one axis each, with
    each one's difference from the first (significance())."""
    idx = [distributions(s) for s in sums]
    panels = []
    for name in names:
        ref = (samples or [{}])[0].get(name)
        notes = []
        for lb, smp, i in zip(labels[1:], (samples or [])[1:], idx[1:]):
            sig = significance(ref["v"], smp[name]["v"]) if ref and name in smp else None
            if sig:
                notes.append(format_significance(sig, lb, labels[0], (i.get(name) or {}).get("unit")).strip())
        panels.append((name, [i.get(name) for i in idx], notes))
    intro = [f"{len(sums)} recordings: " + ", ".join(labels),
             "Each recording as shares of its values; dashed: its p50. Each against the first: p50 and p99 change "
             "with 95 % bootstrap intervals, Cliff's delta, Mann-Whitney p (successive values of a run are "
             "correlated: the intervals are too narrow, p too small)."]
    out.mkdir(parents=True, exist_ok=True)
    path = out / "histograms.html"
    path.write_text(histograms_html(f"Histograms: {out.name}", intro, labels, panels))
    return path


def recording_labels(sums: list[dict]) -> list[str]:
    """Short names of recordings for comparisons: their labels, with the board where labels repeat."""
    labels = [(s.get("meta") or {}).get("label") or s["trace"] for s in sums]
    if len(set(labels)) < len(labels):
        labels = [f"{Path(s.get('dir', '')).parent.name}/{lb}" for s, lb in zip(sums, labels)]
    return labels if len(set(labels)) == len(labels) else [s["trace"] for s in sums]


def _group(name: str) -> str:
    """bag, rate, ros callback, kernel wakeup, nsys kernel, ...: the source of a distribution's name."""
    words = name.split(" ")
    return " ".join(words[:2] if words[0] in ("ros", "kernel", "nsys") else words[:1])


def compare_selection(idx: list[dict[str, dict]], patterns: list[str] | None = None,
                      per_group: int = 6) -> tuple[list[str], int, int]:
    """The names of the distributions to compare (idx: distributions() of each recording): those that two or more
    recordings have and match a pattern (all for []); without patterns all bag values and rates (the topics the user
    chose) and the first per_group of each other source. Also: how many more two or more recordings have, and how
    many only one has."""
    need = min(2, len(idx))
    every = list(dict.fromkeys(n for i in idx for n in i))
    names = [n for n in every if sum(n in i for i in idx) >= need]
    order = list(dict.fromkeys(_group(n) for n in names))
    names.sort(key=lambda n: order.index(_group(n)))   # stable: within a source, in the recordings' order
    if patterns is not None:
        chosen = [n for n in names if _matches(n, patterns)]
    else:
        seen: dict[str, int] = defaultdict(int)
        chosen = []
        for n in names:
            seen[_group(n)] += 1
            if seen[_group(n)] <= per_group or _group(n) in ("bag", "rate"):
                chosen.append(n)
    return chosen, len(names) - len(chosen), len(every) - len(names)


BOOT_REPS = 2000


def quantile_boot(v: list[float], q: float, rng, reps: int = BOOT_REPS) -> list[float]:
    """Bootstrap replicates of the nearest-rank quantile (_pct) of the sorted values v. The r-th smallest of n values
    drawn with replacement is v[floor(U * n)], U the r-th smallest of n uniform numbers, which is Beta(r, n + 1 - r)
    distributed: one random number per replicate instead of a resample of n values, the same distribution."""
    n = len(v)
    r = min(n, int(q * n) + 1)
    return [v[min(n - 1, int(rng.betavariate(r, n + 1 - r) * n))] for _ in range(reps)]


def mann_whitney(a: list[float], b: list[float]) -> tuple[float, float]:
    """Two-sided Mann-Whitney U test of b against a (normal approximation with tie and continuity correction): its
    p-value, and Cliff's delta P(b > a) - P(b < a), from -1 (b always smaller) over 0 to +1 (always larger)."""
    n1, n2 = len(a), len(b)
    n = n1 + n2
    pooled = sorted([(x, 0) for x in a] + [(x, 1) for x in b])
    rank_b = ties = 0.0
    i = 0
    while i < n:
        j = i
        while j + 1 < n and pooled[j + 1][0] == pooled[i][0]:
            j += 1
        t = j - i + 1
        ties += t ** 3 - t
        rank_b += (i + j + 2) / 2 * sum(g for _, g in pooled[i:j + 1])   # tied values share their mean rank
        i = j + 1
    u = rank_b - n2 * (n2 + 1) / 2   # pairs with b > a, ties as halves
    sd = math.sqrt(n1 * n2 / 12 * ((n + 1) - ties / (n * (n - 1)))) if n > 1 else 0.0
    p = math.erfc(max(0.0, abs(u - n1 * n2 / 2) - 0.5) / sd / math.sqrt(2)) if sd > 0 else 1.0
    return p, 2 * u / (n1 * n2) - 1


def significance(a: list[float], b: list[float], seed: int = 1) -> dict | None:
    """How b's values differ from a's: the change of p50 and p99 with 95 % bootstrap intervals (relative, or in the
    unit where a's quantile can be 0), the Mann-Whitney p-value and Cliff's delta. p99 needs 100 values of each.
    Both assume independent values: successive latencies of one run are correlated, which makes the intervals too
    narrow and p too small; they don't replace a second run. None below 10 values."""
    if min(len(a), len(b)) < 10:
        return None
    rng = random.Random(seed)
    a, b = sorted(a), sorted(b)
    out: dict = {"n": [len(a), len(b)]}
    for key, q in (("p50", 0.5), ("p99", 0.99)):
        if q > 0.5 and min(len(a), len(b)) < 100:
            continue
        ra, rb = quantile_boot(a, q, rng), quantile_boot(b, q, rng)
        rel = all(x > 0 for x in ra) and _pct(a, q) > 0
        diffs = sorted((y / x - 1) * 100 if rel else y - x for x, y in zip(ra, rb))
        est = (_pct(b, q) / _pct(a, q) - 1) * 100 if rel else _pct(b, q) - _pct(a, q)
        out[key] = {"change": _sig(est, 3), "lo": _sig(_pct(diffs, 0.025), 3), "hi": _sig(_pct(diffs, 0.975), 3),
                    "relative": rel}
    out["p"], out["delta"] = mann_whitney(a, b)
    out["p"], out["delta"] = _sig(out["p"], 2), round(out["delta"], 3)
    return out


def _change(c: dict, unit: str | None) -> str:
    sign = lambda v: f"{v:+.3g}"   # noqa: E731
    suffix = " %" if c["relative"] else (f" {unit}" if unit else "")
    return f"{sign(c['change'])}{suffix} ({sign(c['lo'])} to {sign(c['hi'])})"


def format_significance(sig: dict, label: str, ref: str, unit: str | None) -> str:
    parts = [f"{k} {_change(sig[k], unit)}" for k in ("p50", "p99") if k in sig]
    p = "p < 0.001" if sig["p"] < 0.001 else f"p = {sig['p']:.2g}"
    return f"  {label} vs {ref}: {', '.join(parts)}, Cliff's delta {sig['delta']:+.2f}, {p}"


def format_compare(sums: list[dict], labels: list[str], patterns: list[str] | None = None,
                   samples: list[dict[str, dict]] | None = None) -> list[str]:
    """The distributions of several recordings side by side (compare_selection): per distribution one row per
    recording, all on one axis; with the recordings' samples (load_samples) each one's difference from the first
    (significance())."""
    idx = [distributions(s) for s in sums]
    chosen, rest, single = compare_selection(idx, patterns)
    lines = [f"distributions of {len(sums)} recordings (p50 etc. in its unit; out%: outliers, for rates seconds "
             "below 90 % of the median):"]
    if samples:
        lines.append("each against the first: p50 and p99 change with 95 % bootstrap intervals, Cliff's delta "
                     "(-1..+1: how often larger), Mann-Whitney p; successive values of a run are correlated, so the "
                     "intervals are too narrow and p too small: repeat a run before trusting a small change")
    for name in chosen:
        ds = [i.get(name) for i in idx]
        unit = next((d.get("unit") for d in ds if d), None)
        lines += ["", name + (f" ({_unit(unit)})" if unit else "")]
        lines += dist_table([[lb, str(d["n"]) if d else "-", *_stats(d, "mean", "p50", "p95", "p99", "max"),
                              _num((d.get("tail") or {}).get("share_pct")) if d else "-"]
                             for lb, d in zip(labels, ds)],
                            ["recording", "n", "mean", "p50", "p95", "p99", "max", "out%"], [], align="lrrrrrrr")
        ref = (samples or [{}])[0].get(name)
        for lb, smp in zip(labels[1:], (samples or [])[1:]):
            sig = significance(ref["v"], smp[name]["v"]) if ref and name in smp else None
            if sig:
                lines.append(format_significance(sig, lb, labels[0], unit))
    if not chosen:
        lines.append(f"  none{' matches ' + ' '.join(patterns) if patterns else ''}")
    if rest and patterns is None:
        lines += ["", f"{rest} more: --hist PATTERN (e.g. --hist 'ros callback'), all of them: --hist"]
    if single:
        lines.append(f"{single} distribution{'s are' if single > 1 else ' is'} in one recording only")
    return lines


def to_json(obj) -> str:
    """JSON with an indent of 2, lists of numbers on one line (histogram counts, time series points). Only lists
    spread over lines are joined: a newline inside a JSON string is escaped, so strings stay as they are."""
    return re.sub(r"\[\n\s+([-0-9.eE+,\s]+?)\n\s*\]",
                  lambda m: "[" + ", ".join(x.strip() for x in m[1].split(",")) + "]",
                  json.dumps(public(obj), indent=2))


class SchedStats:
    """Scheduler and IRQ statistics from ftrace text lines: per-task CPU time, context switches, wakeup latency
    (sched_wakeup -> sched_switch in), per-CPU busy time, IRQ/softirq handler times."""

    def __init__(self) -> None:
        self.comm: dict[int, str] = {}
        self.tgid: dict[int, int] = {}
        self.cur: dict[int, tuple[int, float]] = {}   # cpu -> (pid running, since)
        self.reset(None)

    def reset(self, ts: float | None) -> None:
        """Starts a new statistics window (live view); the running tasks carry over."""
        self.t0 = self.t1 = ts
        self.cur = {cpu: (pid, ts) for cpu, (pid, _) in self.cur.items()} if ts is not None else {}
        self.run: dict[int, float] = defaultdict(float)
        self.idle: dict[int, float] = defaultdict(float)
        self.switches: dict[int, int] = defaultdict(int)
        self.preempted: dict[int, int] = defaultdict(int)
        self.woken: dict[int, float] = {}
        self.lat: dict[int, list[tuple[float, float]]] = defaultdict(list)   # pid -> (switch-in time, latency s)
        self.irq_open: dict[tuple[int, str], float] = {}
        self.irqs: dict[str, list] = defaultdict(lambda: [0, 0.0, 0.0])   # name -> [count, total s, max s]
        self.irq_times: dict[str, list[tuple[float, float]]] = defaultdict(list)   # name -> (start, duration s)
        self.events: dict[str, int] = defaultdict(int)
        self.ctxsw = 0

    def feed(self, line: str) -> float | None:
        """Consumes one line; returns its timestamp if it was a trace event."""
        m = FTRACE_RE.match(line)
        if not m:
            return None
        ts, cpu, ev = float(m["ts"]), int(m["cpu"]), m["event"]
        if self.t0 is None:
            self.t0 = ts
        self.t1 = ts
        self.events[ev] += 1
        if m["tgid"] and m["tgid"].strip("-"):
            self.tgid[int(m["pid"])] = int(m["tgid"])
        if ev == "sched_switch":
            s = SWITCH_RE.search(m["args"])
            if s:
                self._switch(ts, cpu, int(s["pp"]), s["pc"], s["ps"], int(s["np"]), s["nc"])
        elif ev in ("sched_wakeup", "sched_wakeup_new"):
            w = WAKEUP_RE.search(m["args"])
            if w:
                pid = int(w["pid"])
                self.comm.setdefault(pid, w["comm"])
                self.woken.setdefault(pid, ts)
        elif ev in ("irq_handler_entry", "irq_handler_exit"):
            i = IRQ_RE.search(m["args"])
            if i:
                self._irq(ts, cpu, f"irq{i['irq']}" + (f" {i['name']}" if i["name"] else ""), i["irq"],
                          ev.endswith("entry"))
        elif ev in ("softirq_entry", "softirq_exit"):
            i = SOFTIRQ_RE.search(m["args"])
            if i:
                self._irq(ts, cpu, f"softirq {i['action']}", f"s{i['vec']}", ev.endswith("entry"))
        return ts

    def _switch(self, ts, cpu, prev, prev_comm, prev_state, nxt, next_comm) -> None:
        self.ctxsw += 1
        if cpu in self.cur:
            pid, since = self.cur[cpu]
            if since is not None:
                (self.idle if pid == 0 else self.run)[cpu if pid == 0 else pid] += ts - since
        self.comm[prev], self.comm[nxt] = prev_comm, next_comm
        if prev and prev_state.startswith("R"):
            self.preempted[prev] += 1
        self.cur[cpu] = (nxt, ts)
        if nxt:
            self.switches[nxt] += 1
            woken = self.woken.pop(nxt, None)
            if woken is not None:
                self.lat[nxt].append((ts, ts - woken))

    def _irq(self, ts, cpu, name, key, entry: bool) -> None:
        if entry:
            self.irq_open[(cpu, key)] = ts
            self.irq_open[(cpu, "name" + key)] = name   # the exit event carries no name
            return
        start = self.irq_open.pop((cpu, key), None)
        name = self.irq_open.pop((cpu, "name" + key), name)
        if start is not None:
            st = self.irqs[name]
            st[0] += 1
            st[1] += ts - start
            st[2] = max(st[2], ts - start)
            self.irq_times[name].append((start, ts - start))

    def summary(self, top: int = 15) -> dict:
        span = (self.t1 - self.t0) if self.t0 is not None else 0.0
        run, idle = defaultdict(float, self.run), defaultdict(float, self.idle)
        for cpu, (pid, since) in self.cur.items():   # tasks still running at the end of the window
            if since is not None:
                (idle if pid == 0 else run)[cpu if pid == 0 else pid] += self.t1 - since
        tasks = []
        for pid, t in sorted(run.items(), key=lambda kv: -kv[1])[:top]:
            tasks.append({"pid": pid, "tgid": self.tgid.get(pid), "comm": self.comm.get(pid, "?"),
                          "cpu_ms": round(t * 1e3, 3), "cpu_pct": round(100 * t / span, 2) if span else 0.0,
                          "switches": self.switches.get(pid, 0), "preempted": self.preempted.get(pid, 0),
                          # wakeup latency: sched_wakeup -> switched in
                          "wakeup_us": self._us(self.lat.get(pid, []))})
        procs: dict[int, float] = defaultdict(float)
        label: dict[int, str] = {}   # process name: its main thread's, else its busiest thread's
        for pid, t in sorted(run.items(), key=lambda kv: -kv[1]):
            tg = self.tgid.get(pid, pid)
            procs[tg] += t
            label.setdefault(tg, self.comm.get(tg) or self.comm.get(pid, "?"))
        worst = sorted(((max(x for _, x in v), pid) for pid, v in self.lat.items() if v), reverse=True)[:top]
        return {
            "span_s": round(span, 6),
            "events": dict(self.events),
            "ctxsw_per_s": round(self.ctxsw / span, 1) if span else None,
            "cpu_busy_pct": {cpu: round(100 * (1 - idle[cpu] / span), 1) if span else None
                             for cpu in sorted(set(self.cur) | set(idle))},
            "top_tasks": tasks,
            "top_processes": [{"tgid": tg, "comm": label[tg], "cpu_ms": round(t * 1e3, 3),
                               "cpu_pct": round(100 * t / span, 2) if span else 0.0}
                              for tg, t in sorted(procs.items(), key=lambda kv: -kv[1])[:top]],
            "worst_wakeup_latency_us": [{"pid": pid, "comm": self.comm.get(pid, "?"), "max": round(m * 1e6, 1)}
                                        for m, pid in worst],
            "wakeup_us": self._us(sorted(p for v in self.lat.values() for p in v)),   # all tasks
            "irqs": [{"name": n, "count": c, "total_ms": round(t * 1e3, 3), "max_us": round(mx * 1e6, 1),
                      "dist": self._us(self.irq_times[n])}
                     for n, (c, t, mx) in sorted(self.irqs.items(), key=lambda kv: -kv[1][1])[:top]],
        }

    @staticmethod
    def _us(pts: list[tuple[float, float]]) -> dict | None:
        """Distribution in us of [(time, seconds)], with the samples. To the ns: the differences of board times
        (~1e6 s) carry float noise of ~0.2 ns."""
        us = [(t, round(x * 1e6, 3)) for t, x in pts]
        return keep(distribution((x for _, x in us), "us"), us, "ftrace")


ENTRIES_RE = re.compile(r"^# entries-in-buffer/entries-written: (\d+)/(\d+)\s+#P:(\d+)")


def kernel_summary(path: Path, buffer_mb: float | None = None) -> dict:
    """Scheduler statistics of a recorded trace. When the ring buffer overflowed (entries written > entries kept),
    the oldest events are gone and each CPU's data starts at a different time ("CPU N buffer started"): the
    statistics then cover only the window that every CPU has, and `lost` says what a complete trace needs."""
    kept = written = last_start = None
    with open(path, errors="replace") as f:   # first pass: header and where the last CPU's data starts
        for i, line in enumerate(f):
            if line.startswith("##### CPU") and "buffer started" in line:
                last_start = i
            elif kept is None and (m := ENTRIES_RE.match(line)):
                kept, written = int(m[1]), int(m[2])
    st = SchedStats()
    pending = False
    with open(path, errors="replace") as f:
        for i, line in enumerate(f):
            if i == last_start:
                pending = True
                continue
            ts = st.feed(line)
            if pending and ts is not None:   # the common window starts here; running tasks carry over
                st.reset(ts)
                pending = False
    s = st.summary()
    if written and kept is not None and written > kept:
        s["lost"] = {"kept": kept, "written": written, "kept_pct": round(100 * kept / written, 1),
                     "window": "common to all CPUs" if last_start is not None else "all events"}
        if buffer_mb:   # the same load needs about written/kept times the buffer
            s["lost"]["buffer_mb_needed"] = int(buffer_mb * written / kept * 1.1) + 1
    return s


def buffer_mb(a) -> int:
    """Ring buffer per CPU for a recording: --buffer-mb, else growing with --duration (8-32 MB). The full SAM stack
    writes ~300 000 events/s with the default presets, ~50 MB per CPU for 30 s; the report says what was lost."""
    if getattr(a, "buffer_mb", None):
        return a.buffer_mb
    return 16 if not a.duration else min(32, max(8, a.duration))


def _helper_cmd(board, a) -> tuple[list[str], str]:
    """Copies jxb-ftrace.sh to the board and returns the root prefix that runs it (sudo, docker or as is), with the
    ring buffer size (env: sudo resets the environment, but runs env with its arguments)."""
    root = _trace_root(board)
    helper = f"{root}/jxb-ftrace.sh"
    board.ssh(f"mkdir -p {q(root)}")
    J.sh(["rsync", "-a", "-e", shlex.join(["ssh", *board.ssh_opts]), str(J.REPO / "tools/board/jxb-ftrace.sh"),
          f"{board.target}:{helper}"])
    buf = f"JXB_FTRACE_BUFFER_KB={buffer_mb(a) * 1024}"
    mode = a.root or board.cfg.get("trace_root", "sudo")
    if mode == "sudo":
        return ["sudo", "-p", f"[jxb] sudo password for %u on {board.name} (kernel tracing): ", "env", buf, "sh"], helper
    if mode == "docker":   # a privileged container: for users in the board's docker group
        image = board.cfg.get("trace_image")
        if not image:
            J.fail('--root docker needs trace_image = "<image with /bin/sh>" for the board in boards.toml')
        return ["docker", "run", "--rm", "-i", "--privileged", "-v", "/sys/kernel/tracing:/sys/kernel/tracing",
                "-v", f"{root}:{root}", "-e", buf, "--entrypoint", "sh", image], helper
    return ["env", buf, "sh"], helper


def _expand_events(spec: str) -> list[str]:
    out: list[str] = []
    for tok in filter(None, (t.strip() for t in spec.split(","))):
        out += [e for e in KERNEL_EVENTS.get(tok, [tok]) if e not in out]
    return out


def _live_top(board, a, remote_cmd: list[str]) -> int:
    """Live scheduler view from trace_pipe: one statistics window per second of trace time."""
    proc = subprocess.Popen(["ssh", *board.ssh_opts, "-tt", board.target, shlex.join(remote_cmd)],
                            stdout=subprocess.PIPE)   # stdin stays the terminal: sudo's password prompt
    raw = _tty()   # ssh -tt puts the local terminal in raw mode: lines need \r\n
    nl = "\r\n" if raw else "\n"
    st, buf, window = SchedStats(), b"", None
    try:
        while chunk := os.read(proc.stdout.fileno(), 65536):
            buf += chunk
            *lines, buf = buf.split(b"\n")
            if b"password" in buf:   # prompt without newline
                sys.stdout.write(buf.decode(errors="replace"))
                sys.stdout.flush()
                buf = b""
            for raw_line in lines:
                line = raw_line.decode(errors="replace").rstrip("\r")
                ts = st.feed(line)
                if ts is None:
                    if line and not line.startswith("#"):
                        sys.stdout.write(line + nl)
                    continue
                window = ts if window is None else window
                if ts - window >= 1.0:
                    s = st.summary(top=12)
                    if a.json:
                        sys.stdout.write(json.dumps(s) + nl)
                    else:
                        sys.stdout.write(("\033[2J\033[H" if raw else "") + format_kernel(s, live=True)
                                         .replace("\n", nl) + nl)
                    sys.stdout.flush()
                    st.reset(ts)
                    window = ts
    except KeyboardInterrupt:
        proc.terminate()
    return proc.wait()


def cmd_kernel(p, a) -> None:
    board = J.Board(a.name, p)
    events = _expand_events(a.events)
    prefix, helper = _helper_cmd(board, a)
    if a.live:
        stream = prefix + [helper, "stream", *events]
        if a.top:
            rc = _live_top(board, a, stream)
        else:
            rc = J.sh(["ssh", *board.ssh_opts, "-tt", board.target, shlex.join(stream)], check=False).returncode
        sys.exit(0 if rc in (0, 130) else rc)
    local, remote = _new_trace(board, "kernel", a.label)
    out = f"{remote}/kernel.ftrace.txt"
    record = shlex.join(prefix + [helper, "record", str(a.duration), out, *events])
    if a.cmd:
        # Recorder in the background, workload in the foreground. sudo asks first (-v), the background sudo then
        # uses the cached credentials of this terminal. SIGTERM ends the recording early once the workload exits.
        ws = Path(a.ws or Path.cwd()).resolve()
        auth = shlex.join(prefix[:3] + ["-v"]) + " && " if prefix[0] == "sudo" else ""
        bg = record.replace("sudo -p", "sudo -n -p", 1) if prefix[0] == "sudo" else record
        workload = J.board_exec(p, board, J.board_env_script(p, board, ws)
                                + shlex.join(J.board_launch_args(board, ws, a.cmd)), tty=True)
        command = (f"{auth}{{ {bg} & JXB_FT=$!; sleep 1; {workload}; "
                   "rc=$?; kill -TERM $JXB_FT 2>/dev/null; wait $JXB_FT; (exit $rc); }")   # no exit: cleanups follow
    else:
        command = record
    if a.tegrastats:
        command = _with_tegrastats(f"{remote}/tegrastats.log", a.interval, command)
    J.info(f"kernel trace on {board.name}: {', '.join(events)}"
           + (f" for {a.duration} s" if a.duration else " until Ctrl-C"))
    started, t0 = _now(), time.time()
    rc = board.ssh(locked(board, f"jxb trace kernel {local.name}", with_board_state(remote, command), a), tty=True,
                   check=False)
    if rc == 77:
        board.ssh(f"rm -rf {q(remote)}", check=False)
        J.fail("kernel tracing needs root on the board: run in a terminal (sudo asks for your password), or use "
               "--root docker (docker group) / --root none (tracefs made accessible), see docs/workflows.md")
    _save(board, p, a, "kernel", local, remote, started, time.time() - t0, rc, events=events,
          interval_ms=a.interval if a.tegrastats else None, duration_s=a.duration or None, buffer_mb=buffer_mb(a))


# ------------------------------------------------------------------------------------------- benchmark
BENCH_BACKENDS = "ort-cpu,ort-cuda,ort-trt,ort-trt-fp16,ort-trt-int8,trtexec-fp32,trtexec-fp16,trtexec-int8"


def cmd_bench(p, a) -> None:
    """Inference benchmark matrix (tools/board/jxb_bench.sh): ONNX Runtime with the CPU, CUDA and TensorRT EPs (jxb's
    build, from the profile's test stage) and native TensorRT engines (trtexec), fp32/fp16 and INT8 for Q/DQ models.
    The engines stay on the board in <base>/bench/engines."""
    board = J.Board(a.name, p)
    stage = J.REPO / ".work/tests" / p.name / "stage"
    if not (stage / "bin/ort_bench").is_file():
        J.fail(f"no ort_bench for {p.name} yet: run jxb --profile {p.name} test")
    models = [Path(m).resolve() for m in a.models]
    missing = [str(m) for m in models if not m.is_file()]
    if missing:
        J.fail(f"not found: {', '.join(missing)}")
    # unique names from the model's directory and file (models/S0_fp32_ref/best.onnx -> S0_fp32_ref-best)
    names = [f"{m.parent.name}-{m.stem}" for m in models]
    local, remote = _new_trace(board, "bench", a.label)
    root = f"{board.base}/bench"
    e = shlex.join(["ssh", *board.ssh_opts])
    board.ssh(f"mkdir -p {q(root)}/models {q(root)}/ort_bench/bin {q(root)}/ort_bench/lib {q(remote)}")
    J.sh(["rsync", "-a", "-e", e, str(stage / "bin/ort_bench"), f"{board.target}:{root}/ort_bench/bin/"])
    J.sh(["rsync", "-a", "-e", e, *map(str, sorted((stage / "lib").glob("libonnxruntime*"))),
          f"{board.target}:{root}/ort_bench/lib/"])
    J.sh(["rsync", "-a", "-e", e, str(J.REPO / "tools/board/jxb_bench.sh"), f"{board.target}:{root}/"])
    for m, n in zip(models, names):
        J.sh(["rsync", "-a", "-e", e, str(m), f"{board.target}:{root}/models/{n}.onnx"])
    backends = " ".join(b.strip() for b in a.backends.split(","))
    run = (f"JXB_BENCH_BACKENDS={q(backends)} JXB_BENCH_ITERS={a.iters} bash {q(root)}/jxb_bench.sh {q(remote)} "
           f"{q(root)}/engines {q(root)}/ort_bench {q(board.cfg.get('trt_cache', f'/home/{board.user}/jxb/trt_cache'))} "
           + " ".join(q(f"{root}/models/{n}.onnx") for n in names))
    command = _with_tegrastats(f"{remote}/tegrastats.log", a.interval, run)
    J.info(f"benchmark on {board.name}: {len(models)} model(s) x {backends} (engines are built on the first run)")
    started, t0 = _now(), time.time()
    rc = board.ssh(locked(board, f"jxb trace bench {local.name}", with_board_state(remote, command), a), check=False)
    _save(board, p, a, "bench", local, remote, started, time.time() - t0, rc, models=names, backends=backends,
          interval_ms=a.interval)


def bench_summary(results: Path) -> dict:
    rows = [json.loads(l) for l in results.read_text().splitlines() if l.startswith("{")]
    by_model: dict[str, list] = defaultdict(list)
    for r in rows:
        by_model[r["model"]].append(r)
    for model_rows in by_model.values():   # speedup against ONNX Runtime's CUDA EP (fp32), the "no TensorRT" path
        base = next((r.get("p50_ms") for r in model_rows if r["backend"] == "ort-cuda" and r.get("p50_ms")), None)
        for r in model_rows:
            if base and r.get("p50_ms"):
                r["speedup_vs_ort_cuda"] = round(base / r["p50_ms"], 2)
    return {"runs": len(rows), "errors": [r for r in rows if "error" in r],
            "models": {m: sorted(rs, key=lambda r: r.get("p50_ms") or 1e9) for m, rs in by_model.items()}}


# ------------------------------------------------------------------------------- launch session analysis
# helpers of the recording itself, left out of the per-process view
MONITOR_COMMS = {"sleep", "cat", "cut", "tegrastats", "timeout", "tee", "bash", "sh", "ssh", "sshd", "docker",
                 "docker-init", "containerd-shim", "tini", "getconf"}


def procstat_summary(log: Path, sysconf: Path, top: int = 15) -> dict:
    """Per-process CPU (100 % = one core) and RSS from the 1 s /proc/<pid>/stat samples of `jxb launch --monitor`;
    `session` are the processes of the launch: descendants of the session's shell (R) or of its runtime container's
    init (C), for older recordings the processes started during the recording."""
    tck, page = 100, 4096
    if sysconf.exists():
        vals = sysconf.read_text().split()
        tck, page = int(vals[0]), int(vals[1])
    samples: list[tuple[float, dict]] = []
    roots: set[int] = set()
    for line in log.read_text(errors="replace").splitlines():
        if line.startswith("T "):
            samples.append((float(line[2:]), {}))
            continue
        if line[:2] in ("R ", "C ") and line[2:].strip().isdigit():
            roots.add(int(line[2:]))
            continue
        lp, rp = line.find("("), line.rfind(")")
        if not samples or lp < 1 or rp < lp:
            continue
        f = line[rp + 2:].split()
        if len(f) < 22:
            continue
        # fields after the comm: state ppid ... utime(14) stime(15) ... starttime(22) vsize rss(24)
        samples[-1][1][int(line[:lp])] = (line[lp + 1:rp], int(f[1]), int(f[11]) + int(f[12]), int(f[21]),
                                          int(f[19]))
    if len(samples) < 2:
        return {"samples": len(samples)}
    t0 = samples[0][0]
    series: dict[int, list] = defaultdict(list)
    meta: dict[int, tuple] = {}
    for t, procs in samples:
        for pid, (comm, ppid, ticks, rss, start) in procs.items():
            series[pid].append((t, ticks, rss))
            meta[pid] = (comm, ppid, start)

    def ours(pid: int) -> bool:
        if not roots:
            return meta[pid][2] / tck >= t0 - 1.0
        for _ in range(64):
            if pid in roots:
                return True
            if pid not in meta or pid <= 1:
                return False
            pid = meta[pid][1]
        return False

    rows = []
    span = samples[-1][0] - t0
    for pid, s in series.items():
        if len(s) < 2 or s[-1][0] <= s[0][0]:
            continue
        cpu = [100 * (k2 - k1) / tck / (t2 - t1) for (t1, k1, _), (t2, k2, _) in zip(s, s[1:]) if t2 > t1]
        comm, ppid, start = meta[pid]
        rows.append({"pid": pid, "ppid": ppid, "comm": comm, "session": ours(pid),
                     # share: CPU time over the whole recording (short-lived processes don't inflate totals);
                     # mean: while the process was alive
                     "cpu_share_pct": round(100 * (s[-1][1] - s[0][1]) / tck / span, 1),
                     "cpu_mean_pct": round(100 * (s[-1][1] - s[0][1]) / tck / (s[-1][0] - s[0][0]), 1),
                     "cpu_max_pct": round(max(cpu), 1) if cpu else 0.0,
                     "rss_max_mb": round(max(r for _, _, r in s) * page / 2 ** 20, 1),
                     "alive_s": round(s[-1][0] - s[0][0], 1),
                     "series": [[round(t - t0, 1), round(c, 1), round(r * page / 2 ** 20, 1)]
                                for (t, _, r), c in zip(s[1:], cpu)]})
    rows.sort(key=lambda r: -r["cpu_share_pct"])
    session = [r for r in rows if r["session"] and r["comm"] not in MONITOR_COMMS]
    keep = {id(r) for r in session[:top]} | {id(r) for r in rows[:top]}
    for r in rows:
        if id(r) not in keep:
            r.pop("series")   # time series only for the interesting processes
    return {"samples": len(samples), "duration_s": round(span, 1),
            "session_cpu_pct": round(sum(r["cpu_share_pct"] for r in session), 1),
            # the recording's own tools (sampler shell, tegrastats; the 1 s `cat` runs are too short to see)
            "monitor_cpu_pct": round(sum(r["cpu_share_pct"] for r in rows
                                         if r["session"] and r["comm"] in MONITOR_COMMS), 1),
            "session_rss_mb": round(sum(r["rss_max_mb"] for r in session), 1),
            "session": session[:top], "top": [r for r in rows if not r["session"]][:top]}


def meminfo_summary(log: Path) -> dict | None:
    """The system memory counters ("M" lines of `jxb launch --monitor`) over time, in MB, with their linear trend:
    memory growth that no process's RSS shows (page cache, shared memory, kernel or driver allocations)."""
    t, rows = None, []
    for line in log.read_text(errors="replace").splitlines():
        if line.startswith("T "):
            t = float(line[2:])
            rows.append({"t": t})
        elif line.startswith("M ") and rows:
            key, _, value = line[2:].partition(":")
            if value.split()[:1] and value.split()[0].isdigit():
                rows[-1][key.strip()] = int(value.split()[0]) / 1024
    rows = [r for r in rows if len(r) > 1]
    if len(rows) < 3:
        return None
    t0 = rows[0]["t"]
    keys = sorted({k for r in rows for k in r if k != "t"})
    with open(log.with_name("meminfo.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["t_s", *keys])
        w.writeheader()
        for r in rows:
            w.writerow({"t_s": round(r["t"] - t0, 1), **{k: round(r[k], 1) for k in keys if k in r}})
    out = {"samples": len(rows), "duration_s": round(rows[-1]["t"] - t0, 1), "csv": "meminfo.csv", "keys": {}}
    for k in keys:
        pts = [(r["t"] - t0, r[k]) for r in rows if k in r]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        slope = statistics.linear_regression(xs, ys).slope * 60 if len(set(xs)) > 1 and len(set(ys)) > 1 else 0.0
        out["keys"][k] = {"first_mb": round(ys[0], 1), "last_mb": round(ys[-1], 1), "min_mb": round(min(ys), 1),
                          "max_mb": round(max(ys), 1), "slope_mb_min": round(slope, 1)}
    return out


def rates_summary(log: Path, skip: int = 3) -> dict:
    """Per-second message rates of `jxb launch --rates` (jxb_rate_probe.py JSON lines) per topic; the first
    `skip` reports of a topic (discovery, start-up) and its last one (the second in which the stack stops) are left
    out."""
    series: dict[str, list[dict]] = defaultdict(list)
    for line in log.read_text(errors="replace").splitlines():
        if line.startswith('{"probe"'):
            r = json.loads(line)
            series[r["probe"]].append(r)
    out = {}
    for topic, reps in series.items():
        kept = reps[skip:-1] or reps
        v = sorted(r["hz"] for r in kept)
        med = statistics.median(v)
        out[topic] = {"reports": len(reps), "median_hz": round(med, 2),
                      "mean_hz": round(statistics.fmean(v), 2), "p10_hz": _pct(v, 0.1), "p90_hz": _pct(v, 0.9),
                      "min_hz": v[0], "max_hz": v[-1],
                      "dist": keep(distribution(v, "Hz"), [(r["t"], r["hz"]) for r in kept], "board")}
        if med > 0:   # drops: seconds below 90 % of the median rate (F93)
            out[topic]["dist"]["tail"] = tail_summary([(r["t"], r["hz"]) for r in kept], below=0.9 * med)
        gaps = [(r["t"], us / 1e3) for r in kept for us in r.get("dt_us", [])]
        if gaps:   # message intervals as the probe received them (their times: the report's second)
            out[topic]["jitter"] = jitter_summary([g for _, g in gaps], times=[t for t, _ in gaps], clock="board")
    return out


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def launch_log_summary(log: Path) -> dict:
    """Processes started, finished and died (before or during shutdown), errors and warnings of a ros2 launch log."""
    text = _ANSI.sub("", log.read_text(errors="replace"))
    stop = min((m.start() for m in re.finditer(r"user interrupted with ctrl-c|signal_handler\(sig", text)),
               default=len(text))
    started = re.findall(r"\[INFO\] \[([^\]]+)\]: process started with pid \[(\d+)\]", text)
    died = [{"process": n, "pid": int(pid), "exit": int(code), "during_shutdown": m.start() > stop}
            for m in re.finditer(r"\[ERROR\] \[([^\]]+)\]: process has died \[pid (\d+), exit code (-?\d+)", text)
            for n, pid, code in [m.groups()]]
    lines = text.splitlines()
    errors = [l for l in lines if "[ERROR]" in l and "process has died" not in l]
    return {"processes": [n for n, _ in started],
            "finished_cleanly": len(re.findall(r"process has finished cleanly", text)),
            "died": died, "crashed": [d for d in died if not d["during_shutdown"]],
            "errors": len(errors), "warnings": sum("[WARN" in l for l in lines), "first_errors": errors[:8],
            "lines": len(lines)}


def bag_summary(meta: Path) -> dict:
    """Topics, message counts and rates from a rosbag2 metadata.yaml (no YAML library needed)."""
    text = meta.read_text(errors="replace")
    m = re.search(r"duration:\s*\n\s*nanoseconds:\s*(\d+)", text)
    duration = int(m[1]) / 1e9 if m else 0.0
    topics, cur = [], {}
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("name:"):
            cur = {"name": s.split(":", 1)[1].strip()}
        elif s.startswith("type:") and "name" in cur and "type" not in cur:
            cur["type"] = s.split(":", 1)[1].strip()
        elif s.startswith("message_count:") and "name" in cur:
            n = int(s.split(":", 1)[1])
            topics.append({"topic": cur["name"], "type": cur.get("type"), "messages": n,
                           "hz": round(n / duration, 2) if duration else None})
            cur = {}
    series = {}
    for f in sorted((meta.parent / "csv").glob("*.csv")):   # from tools/board/jxb_bag_csv.py
        with open(f) as fh:
            rows = list(csv.DictReader(fh))
        for col in ("value", "latency_ms"):
            pts = [(int(r["t_ns"]) / 1e9, float(r[col])) for r in rows if r.get(col) not in (None, "", "None")]
            d = keep(distribution((v for _, v in pts), "ms" if col == "latency_ms" else None), pts, "board")
            if d:
                d["tail"] = tail_summary([(t, v) for t, v in pts if math.isfinite(v)])
                series[f"/{f.stem.replace('__', '/')}:{col}"] = d
    return {"duration_s": round(duration, 2), "messages": sum(t["messages"] for t in topics),
            "topics": sorted(topics, key=lambda t: t["topic"]), "series": series}


# ------------------------------------------------------------------------------------------ remote GUI
def cmd_gui(p, a) -> None:
    """The board's own Nsight Systems/Compute GUI as a window on this desktop (SSH X11 forwarding): it profiles
    live on the board, nothing to install on the host. Trusted forwarding (-Y), since hosts often lack xauth."""
    if not os.environ.get("DISPLAY"):
        J.fail("no X display on this host (DISPLAY is unset; on Wayland, XWayland provides one)")
    board = J.Board(a.name, p)
    ws = Path(a.ws or Path.cwd()).resolve()
    tool = board.cfg.get(f"{a.tool}_ui", f"/usr/local/cuda/bin/{a.tool}-ui")
    script = J.board_env_script(p, board, ws) + shlex.join([tool, *a.cmd])
    J.info(f"{Path(tool).name} on {board.name}, displayed here")
    sys.exit(J.sh(["ssh", *board.ssh_opts, "-Y", board.target, f"bash -lc {q(script)}"], check=False).returncode)


# --------------------------------------------------------------------------------------- report / list
# --------------------------------------------------------------------------------------------- ROS 2 trace
# babeltrace --clock-seconds --no-delta: "[1209925.940334512] nano-001 ros2:callback_start: { cpu_id = 3 },
# { vpid = 623999, vtid = 623999, procname = "throttle" }, { callback = 0xAAAB0789A7C0, is_intra_process = 0 }"
ROS_LINE_RE = re.compile(r"^\[(?P<ts>\d+\.\d+)\] \S+ ros2:(?P<event>\w+): (?P<rest>.*)$")
ROS_FIELD_RE = re.compile(r'(\w+) = ("(?:[^"\\]|\\.)*"|[^,}\s]+)')


def _ros_value(v: str):
    if v.startswith('"'):
        return v[1:-1].replace('\\"', '"')
    try:
        return int(v)
    except ValueError:
        return v


def _short_symbol(sym: str | None, width: int = 70) -> str:
    if not sym:
        return "?"
    s = re.sub(r"\s+", " ", sym.replace("std::", ""))
    return s if len(s) <= width else s[:width - 3] + "..."


class RosTrace:
    """ROS 2 tracepoints (babeltrace text): what each callback serves (from the init events of nodes, subscriptions,
    timers, services, publishers), the callbacks' execution intervals per thread, the times of the publishes per
    publisher and the transport latency of taken messages (DDS source timestamp to take). Init events are only
    recorded when tracing starts before the nodes do (jxb launch --ros-trace)."""

    def __init__(self, path: Path):
        self.nodes, self.symbols, self.cb_info, self.topics_pub, self.rmw_sub_topic = {}, {}, {}, {}, {}
        self.pub_node, self.timer_period = {}, {}         # publisher -> node handle; timer callback -> period (ns)
        subs, sub_objs, timers, timer_node, services = {}, {}, {}, {}, {}
        self.intervals: list[tuple] = []                  # (start, end, vtid, procname, callback)
        self.publishes: dict[str, int] = defaultdict(int)
        self.pub_times: dict = defaultdict(list)          # publisher handle -> publish times (s)
        self.latency: dict[str, list[tuple[float, float]]] = defaultdict(list)   # topic -> (take time, latency s)
        self.events = 0
        self.t0 = self.t1 = None
        open_cb: dict[tuple, float] = {}
        with open(path, errors="replace") as f:
            for line in f:
                m = ROS_LINE_RE.match(line)
                if not m:
                    continue
                ts, ev = float(m["ts"]), m["event"]
                fl = {k: _ros_value(v) for k, v in ROS_FIELD_RE.findall(m["rest"])}
                self.events += 1
                self.t0 = ts if self.t0 is None else self.t0
                self.t1 = ts
                if ev == "callback_start":
                    open_cb[(fl.get("vtid"), fl.get("callback"))] = ts
                elif ev == "callback_end":
                    start = open_cb.pop((fl.get("vtid"), fl.get("callback")), None)
                    if start is not None:
                        self.intervals.append((start, ts, fl.get("vtid"), fl.get("procname"), fl.get("callback")))
                elif ev == "rcl_publish":
                    self.publishes[self.topics_pub.get(fl.get("publisher_handle"), "?")] += 1
                    self.pub_times[fl.get("publisher_handle")].append(ts)
                elif ev == "rmw_take":
                    src = fl.get("source_timestamp")
                    topic = self.rmw_sub_topic.get(fl.get("rmw_subscription_handle"))
                    if fl.get("taken") == 1 and isinstance(src, int) and src > 0 and topic:
                        self.latency[topic].append((ts, ts - src / 1e9))
                elif ev == "rcl_node_init":
                    ns = str(fl.get("namespace", "/")).rstrip("/")
                    self.nodes[fl.get("node_handle")] = f"{ns}/{fl.get('node_name')}"
                elif ev == "rcl_subscription_init":
                    subs[fl.get("subscription_handle")] = (fl.get("node_handle"), fl.get("topic_name"))
                    self.rmw_sub_topic[fl.get("rmw_subscription_handle")] = fl.get("topic_name")
                elif ev == "rclcpp_subscription_init":
                    sub_objs[fl.get("subscription")] = fl.get("subscription_handle")
                elif ev == "rclcpp_subscription_callback_added":
                    node, topic = subs.get(sub_objs.get(fl.get("subscription")), (None, None))
                    self.cb_info[fl.get("callback")] = ("subscription", topic, node)
                elif ev == "rcl_timer_init":
                    timers[fl.get("timer_handle")] = fl.get("period")
                elif ev == "rclcpp_timer_link_node":
                    timer_node[fl.get("timer_handle")] = fl.get("node_handle")
                elif ev == "rclcpp_timer_callback_added":
                    period = timers.get(fl.get("timer_handle"))
                    what = f"timer {period / 1e6:g} ms" if isinstance(period, int) else "timer"
                    self.cb_info[fl.get("callback")] = ("timer", what, fl.get("timer_handle"))
                    if isinstance(period, int) and period > 0:
                        self.timer_period[fl.get("callback")] = period
                elif ev == "rcl_service_init":
                    services[fl.get("service_handle")] = (fl.get("node_handle"), fl.get("service_name"))
                elif ev == "rclcpp_service_callback_added":
                    node, name = services.get(fl.get("service_handle"), (None, None))
                    self.cb_info[fl.get("callback")] = ("service", name, node)
                elif ev == "rcl_publisher_init":
                    self.topics_pub[fl.get("publisher_handle")] = fl.get("topic_name")
                    self.pub_node[fl.get("publisher_handle")] = fl.get("node_handle")
                elif ev == "rclcpp_callback_register":
                    self.symbols[fl.get("callback")] = fl.get("symbol")
        # timers know their node only after rclcpp_timer_link_node, which follows the callback registration
        for cb, (kind, what, ref) in list(self.cb_info.items()):
            if kind == "timer":
                self.cb_info[cb] = (kind, what, timer_node.get(ref))

    def label(self, cb) -> str:
        kind, what, _ = self.cb_info.get(cb, (None, None, None))
        if kind == "subscription":
            return f"sub {what}"
        if kind == "service":
            return f"srv {what}"
        return what or _short_symbol(self.symbols.get(cb), 40)

    def node(self, cb) -> str | None:
        return self.nodes.get(self.cb_info.get(cb, (None, None, None))[2])


def ros_summary(path: Path, top: int = 25) -> dict:
    """Callback durations per callback (what it serves, node, symbol), with their outliers; publish rates and take
    latency per topic; the jitter of every timer (intervals between its runs against its period) and of every
    publisher (intervals between its publishes); and the events LTTng had to discard (babeltrace's warnings in
    ros2.log)."""
    rt = RosTrace(path)
    span = (rt.t1 - rt.t0) if rt.t0 is not None else 0.0
    by_cb: dict = defaultdict(list)   # callback -> [(start, duration s)]
    procs: dict = {}
    for start, end, _, proc, cb in rt.intervals:
        by_cb[cb].append((start, end - start))
        procs[cb] = proc
    for runs in by_cb.values():
        runs.sort()
    rows = []
    for cb, runs in sorted(by_cb.items(), key=lambda kv: -sum(d for _, d in kv[1]))[:top]:
        ds = sorted(d for _, d in runs)
        dist = keep(distribution((x * 1e3 for x in ds), "ms"), [(t, d * 1e3) for t, d in runs], "board")
        dist["tail"] = tail_summary([(t, d * 1e3) for t, d in runs])
        rows.append({"callback": str(cb), "what": rt.label(cb), "node": rt.node(cb), "process": procs.get(cb),
                     "symbol": rt.symbols.get(cb), "n": len(ds), "mean_ms": round(statistics.fmean(ds) * 1e3, 3),
                     "p50_ms": round(_pct(ds, 0.5) * 1e3, 3), "p99_ms": round(_pct(ds, 0.99) * 1e3, 3),
                     "max_ms": round(ds[-1] * 1e3, 3), "total_ms": round(sum(ds) * 1e3, 1),
                     "busy_pct": round(100 * sum(ds) / span, 2) if span else None, "dist": dist})
    topics = []
    for topic in sorted(set(rt.publishes) | set(rt.latency)):
        pts = rt.latency.get(topic, [])
        lat = sorted(x for _, x in pts)
        dist = keep(distribution((x * 1e3 for x in lat), "ms"), [(t, x * 1e3) for t, x in pts], "board")
        if dist:
            dist["tail"] = tail_summary([(t, x * 1e3) for t, x in pts])
        topics.append({"topic": topic, "publish_hz": round(rt.publishes.get(topic, 0) / span, 2) if span else None,
                       "takes": len(lat), "latency_p50_ms": round(_pct(lat, 0.5) * 1e3, 3) if lat else None,
                       "latency_p99_ms": round(_pct(lat, 0.99) * 1e3, 3) if lat else None, "latency": dist})
    # jitter: a timer's runs start one period apart (rclcpp skips the periods it missed); a publisher's publishes
    def jitter(times: list[float], period_ms: float | None = None) -> dict:
        times = sorted(times)
        return jitter_summary(gaps_ms(times), period_ms, times[1:], "board") or {}
    timers = [{"callback": str(cb), "node": rt.node(cb), "what": rt.label(cb), "runs": len(by_cb[cb]),
               **jitter([t for t, _ in by_cb[cb]], period / 1e6)}
              for cb, period in rt.timer_period.items() if len(by_cb.get(cb, [])) >= 3]
    publishers = [{"topic": rt.topics_pub.get(h, "?"), "node": rt.nodes.get(rt.pub_node.get(h)),
                   "publishes": len(ts), "hz": round(len(ts) / span, 2) if span else None, **jitter(ts)}
                  for h, ts in rt.pub_times.items() if len(ts) >= 3]
    log = path.with_name("ros2.log")
    discarded = sum(int(n) for n in re.findall(r"discarded (\d+) events", log.read_text(errors="replace"))) \
        if log.exists() else 0
    return {"span_s": round(span, 3), "events": rt.events, "callbacks_run": len(rt.intervals),
            "nodes": sorted(set(rt.nodes.values())), "callbacks": rows, "topics": topics,
            "timers": sorted(timers, key=lambda r: (str(r["node"]), r["what"])),
            "publishers": sorted(publishers, key=lambda r: (str(r["topic"]), str(r["node"]))),
            "discarded_events": discarded, "file": path.name}


def format_ros(r: dict) -> list[str]:
    lines = [f"ROS 2 trace: {r['callbacks_run']} callbacks in {r['span_s']:.1f} s, {len(r['nodes'])} nodes, "
             f"{r['events']} events" + (f"; !! LTTng discarded {r['discarded_events']} events" if r["discarded_events"]
                                         else "")]
    if r["callbacks"]:
        lines.append("  callback durations, ms")
        lines += dist_table([[_num(c["n"]), *_stats(c["dist"], "mean", "p50", "p95", "p99", "max"),
                              _num(c["busy_pct"]), str(c["node"]), str(c["what"])] for c in r["callbacks"][:15]],
                            ["n", "mean", "p50", "p95", "p99", "max", "busy%"], ["node", "callback"])
    shown = [t for t in r["topics"] if t["takes"] or t["publish_hz"]][:20]
    if shown:
        lines.append("  topics: publish rate, transport latency in ms (DDS source timestamp to take)")
        lines += dist_table([[_num(t["publish_hz"]), _num(t["takes"]),
                              *_stats(t["latency"], "p50", "p95", "p99", "max"), t["topic"]] for t in shown],
                            ["pub Hz", "takes", "p50", "p95", "p99", "max"], ["topic"])
    if r.get("timers"):
        lines.append("  timers: intervals between runs, ms (late: > 1.5 periods; missed: periods without a run)")
        lines += jitter_table([(t, [_num(t["period_ms"]), str(t["runs"])], [str(t["node"]), t["what"]])
                               for t in r["timers"]], ["period", "runs"], ["node", "timer"], missed=True)
    pubs = sorted((p for p in r.get("publishers", []) if p.get("interval")), key=lambda p: -(p["hz"] or 0))
    if pubs:
        lines.append("  publishers by rate: intervals between publishes, ms (late: > 1.5 x the median interval)")
        lines += jitter_table([(p, [_num(p["hz"]), str(p["publishes"])], [p["topic"], str(p["node"])])
                               for p in pubs[:24]], ["Hz", "n"], ["topic", "node"])
        if len(pubs) > 24:
            lines.append(f"  ... {len(pubs) - 24} more publishers in summary.json (ros.publishers)")
    return lines


def jitter_table(rows: list[tuple[dict, list[str], list[str]]], head: list[str], tail_head: list[str],
                 missed: bool = False) -> list[str]:
    """Intervals between events (jitter_summary) per row: (jitter, cells before the statistics, cells after them)."""
    return dist_table([[*pre, *_stats(j["interval"], "p1", "p50", "p99", "max"), _num(j["jitter_ms"]),
                        str(j["late"]), *([str(j["missed"])] if missed else []), *post] for j, pre, post in rows],
                      [*head, "p1", "p50", "p99", "max", "stdev", "late", *(["missed"] if missed else [])],
                      tail_head)


def _stats(d: dict | None, *keys: str) -> list[str]:
    return [_num(d[k]) if d else "-" for k in keys]


# ----------------------------------------------------------------------------------------------- board state
CPUFREQ_KEYS = {"scaling_governor": "governor", "scaling_min_freq": "min_mhz", "scaling_max_freq": "max_mhz",
                "scaling_cur_freq": "cur_mhz", "cpuinfo_min_freq": "hw_min_mhz", "cpuinfo_max_freq": "hw_max_mhz"}


def _int(v: str) -> int | None:
    try:
        return int(v)
    except ValueError:
        return None


def board_state(path: Path) -> dict | None:
    """A BOARD_STATE dump as power mode, CPU policies, devfreq devices, CPU idle states, GPU rail gating, fan and
    temperatures (clocks in MHz)."""
    if not path.exists():
        return None
    s: dict = {"nvpmodel": None, "cpu": {}, "devfreq": {}, "cpuidle": {"states": 0, "disabled": 0},
               "gpu_railgate": None, "fan": {}, "temp_c": {}}
    zones: dict[str, dict] = defaultdict(dict)
    for line in path.read_text(errors="replace").splitlines():
        key, sep, val = line.rpartition(":")   # sysfs paths may contain ":" (PCI), these values don't
        val = val.strip()
        if not sep:
            continue
        if key == "clock":
            try:
                wall, uptime = map(float, val.split())
                s["clock"] = {"wall_s": wall, "uptime_s": uptime}
            except ValueError:
                pass
        elif key == "nvpmodel":
            s["nvpmodel"] = val or None
        elif key == "nvfancontrol":
            s["fan"]["nvfancontrol"] = val or None
        elif m := re.search(r"/cpufreq/(policy\d+)/(\w+)$", key):
            if m[2] in CPUFREQ_KEYS:
                khz = _int(val)
                s["cpu"].setdefault(m[1], {})[CPUFREQ_KEYS[m[2]]] = (
                    val if m[2] == "scaling_governor" else None if khz is None else round(khz / 1000, 1))
        elif re.search(r"/cpuidle/state\d+/disable$", key):
            s["cpuidle"]["states"] += 1
            s["cpuidle"]["disabled"] += val != "0"
        elif m := re.search(r"/devfreq/([^/]+)/(governor|min_freq|max_freq|cur_freq)$", key):
            hz = _int(val)
            s["devfreq"].setdefault(m[1], {})[m[2].replace("_freq", "_mhz")] = (
                val if m[2] == "governor" else None if hz is None else round(hz / 1e6, 1))
        elif key.endswith("/railgate_enable"):
            s["gpu_railgate"] = val == "1"
        elif re.search(r"/pwm-fan[^/]*/hwmon/hwmon\d+/pwm\d+$", key) and _int(val) is not None:
            s["fan"].setdefault("pwm", []).append(_int(val))
        elif m := re.search(r"/(thermal_zone\d+)/(type|temp)$", key):
            zones[m[1]][m[2]] = val
    for z in zones.values():   # sensors that are off read as an error (no line) or as -256 C
        t = _int(z.get("temp", ""))
        if "type" in z and t is not None and t > -40000:
            s["temp_c"][z["type"].removesuffix("-thermal")] = round(t / 1000, 1)
    return s


def _devfreq_name(dev: str) -> str:
    return "GPU" if dev.endswith(".gpu") else "EMC" if dev == "bwmgr" else dev


def _mhz(v) -> str:
    return "?" if v is None else f"{v:g}"


def board_health(uptime_s: float, btime: int, crash_record: int | None) -> str:
    """Uptime and the last kernel crash, from /proc and the timestamps of the pstore records (both board clock):
    systemd-pstore archives a crash's records at the next boot with the crash's time, about two minutes before it."""
    d, rest = divmod(int(uptime_s), 86400)
    up = f"up {d} d {rest // 3600} h" if d else f"up {rest // 3600} h {rest % 3600 // 60} min"
    if crash_record is None:
        return f"{up}, no kernel crash recorded"
    if btime - 900 <= crash_record <= btime + 300:
        return (f"{up}; the last boot followed a kernel crash ({btime - crash_record} s before it; pstore holds the "
                "log, root-only; F85)")
    return f"{up}; last kernel crash record {(btime - crash_record) / 86400:.1f} days before the last boot"


def board_settings(st: dict) -> dict[str, str]:
    """The settings of a board state that someone can change (power mode, governors, clock limits, idle states,
    rail gating, fan control), for comparisons; not the current clocks or temperatures."""
    out = {"power mode": st.get("nvpmodel")}
    for pol, c in sorted(st.get("cpu", {}).items()):
        out[f"CPU {pol} governor"] = c.get("governor")
        out[f"CPU {pol} limits"] = f"{_mhz(c.get('min_mhz'))}-{_mhz(c.get('max_mhz'))} MHz"
    for dev, f in sorted(st.get("devfreq", {}).items()):
        out[f"{_devfreq_name(dev)} governor"] = f.get("governor")
        out[f"{_devfreq_name(dev)} limits"] = f"{_mhz(f.get('min_mhz'))}-{_mhz(f.get('max_mhz'))} MHz"
    ci = st.get("cpuidle") or {}
    if ci.get("states"):
        out["CPU idle states disabled"] = f"{ci['disabled']}/{ci['states']}"
    if st.get("gpu_railgate") is not None:
        out["GPU rail gating"] = "on" if st["gpu_railgate"] else "off"
    out["fan control"] = (st.get("fan") or {}).get("nvfancontrol")
    return {k: v for k, v in out.items() if v is not None}


def fixed_clocks(st: dict) -> list[str]:
    """Clocks held at one frequency (minimum = maximum, as jetson_clocks sets them) and disabled CPU idle states."""
    fixed = [f"CPU {pol} {_mhz(c['max_mhz'])} MHz" for pol, c in sorted(st.get("cpu", {}).items())
             if c.get("max_mhz") and c.get("min_mhz") == c["max_mhz"]]
    fixed += [f"{_devfreq_name(dev)} {_mhz(f['max_mhz'])} MHz" for dev, f in sorted(st.get("devfreq", {}).items())
              if f.get("max_mhz") and f.get("min_mhz") == f["max_mhz"]]
    ci = st.get("cpuidle") or {}
    if ci.get("disabled"):
        fixed.append(f"{ci['disabled']}/{ci['states']} CPU idle states disabled")
    return fixed


def board_state_summary(d: Path) -> dict | None:
    """Board state at the start and the end of a recording, its fixed clocks and what changed in between (someone
    ran jetson_clocks or nvpmodel during the recording)."""
    start, end = board_state(d / "board_state_start.txt"), board_state(d / "board_state_end.txt")
    if start is None and end is None:
        return None
    out = {"start": start, "end": end, "fixed": fixed_clocks(start or end)}
    if start and end:
        a, b = board_settings(start), board_settings(end)
        out["changed"] = [f"{k} {a.get(k, '-')} -> {b.get(k, '-')}" for k in sorted(a.keys() | b.keys())
                          if a.get(k) != b.get(k)]
    return out


def format_board_state(b: dict) -> list[str]:
    st = b["start"] or b["end"]
    cpu = st.get("cpu", {})
    parts = [f"power mode {st.get('nvpmodel') or '?'}"]
    if cpu:
        govs = "/".join(sorted({c.get("governor") or "?" for c in cpu.values()}))
        parts.append(f"CPU {govs} {'/'.join(sorted({_mhz(c.get('min_mhz')) for c in cpu.values()}))}-"
                     f"{'/'.join(sorted({_mhz(c.get('max_mhz')) for c in cpu.values()}))} MHz")
    for dev, f in sorted(st.get("devfreq", {}).items()):
        if _devfreq_name(dev) in ("GPU", "EMC"):
            parts.append(f"{_devfreq_name(dev)} {f.get('governor')} {_mhz(f.get('min_mhz'))}-{_mhz(f.get('max_mhz'))} "
                         f"MHz (at {_mhz(f.get('cur_mhz'))})")
    ci = st.get("cpuidle") or {}
    if ci.get("states"):
        parts.append("CPU idle states on" if not ci["disabled"] else f"{ci['disabled']}/{ci['states']} CPU idle "
                     "states off")
    if st.get("gpu_railgate") is not None:
        parts.append(f"GPU rail gating {'on' if st['gpu_railgate'] else 'off'}")
    if st.get("temp_c"):
        parts.append(f"hottest {max(st['temp_c'].values()):.1f}C")
    lines = [f"board at {'start' if b['start'] else 'end'}: " + ", ".join(parts)]
    if b["fixed"]:
        lines.append("  fixed clocks: " + ", ".join(b["fixed"]))
    if b.get("changed"):
        lines.append("  CHANGED during the recording: " + "; ".join(b["changed"]))
    if b["end"] is None:
        lines.append("  (no end state: the recording ended before it was taken)")
    return lines


def analyze(d: Path) -> dict:
    meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
    s: dict = {"trace": d.name, "dir": str(d), "meta": meta}
    bs = board_state_summary(d)
    if bs:
        s["board_state"] = bs
    if (d / "report.sqlite").exists():
        s["nsys"] = nsys_summary(d / "report.sqlite")
        s["nsys"]["report"] = "report.nsys-rep"
    elif (d / "report.nsys-rep").exists():
        s["nsys"] = {"error": "no SQLite export (nsys export failed on the board)", "report": "report.nsys-rep"}
    if (d / "tegrastats.log").exists():
        s["tegrastats"] = tegrastats_summary(d / "tegrastats.log", meta.get("interval_ms") or 500)
    if (d / "kernel.ftrace.txt").exists():
        s["kernel"] = kernel_summary(d / "kernel.ftrace.txt", meta.get("buffer_mb") or (8 if meta else None))
        s["kernel"]["file"] = "kernel.ftrace.txt"
    if (d / "results.jsonl").exists():
        s["bench"] = bench_summary(d / "results.jsonl")
    if (d / "launch.log").exists():
        s["launch"] = launch_log_summary(d / "launch.log")
    if (d / "procstat.log").exists():
        s["processes"] = procstat_summary(d / "procstat.log", d / "sysconf")
        mem = meminfo_summary(d / "procstat.log")
        if mem:
            s["meminfo"] = mem
    if (d / "rates.log").exists():
        s["rates"] = rates_summary(d / "rates.log")
    if (d / "ros2.txt").exists():
        s["ros"] = ros_summary(d / "ros2.txt")
    if (d / "memguard.log").exists():
        s["memguard"] = (d / "memguard.log").read_text(errors="replace").strip()
    if (d / "bag/metadata.yaml").exists():
        s["bag"] = bag_summary(d / "bag/metadata.yaml")
    helpers = sorted(d.glob("with*.log"))
    if helpers:
        s["helpers"] = {h.stem: _ANSI.sub("", h.read_text(errors="replace")).splitlines()[-3:] for h in helpers}
    save_samples(d, {name: x.pop("_samples") for name, x in distributions(s).items() if "_samples" in x})
    s = public(s)
    (d / "summary.json").write_text(to_json(s) + "\n")
    write_histograms(d, s)
    return s


def save_samples(d: Path, series: dict[str, dict]) -> None:
    """DIR/samples.json.gz: the raw values of every distribution of summary.json, by the names of distributions()
    ({"version": 1, "series": {NAME: {"clock", "t", "v"}}}, keep()), for the analysis image."""
    path = d / "samples.json.gz"
    if series:
        with gzip.open(path, "wt", compresslevel=6) as f:
            json.dump({"version": 1, "series": series}, f, separators=(",", ":"))
    elif path.exists():
        path.unlink()


def load_samples(d: Path) -> dict[str, dict]:
    """The raw values save_samples() wrote, by distribution name; {} for a recording analyzed before they existed."""
    path = d / "samples.json.gz"
    if not path.exists():
        return {}
    with gzip.open(path, "rt") as f:
        return json.load(f).get("series", {})


def _table(rows: list[dict], cols: list[tuple[str, str, str]], limit: int = 10) -> list[str]:
    """cols: (key, header, format) -> aligned text lines."""
    width = {k: len(format(0, f)) for k, _, f in cols if f}
    out = ["  " + "  ".join(f"{h:>{width[k]}}" if f else h for k, h, f in cols)]
    for r in rows[:limit]:
        out.append("  " + "  ".join((format(r[k], f) if r.get(k) is not None else f"{'-':>{width[k]}}") if f
                                    else str(r.get(k)) for k, _, f in cols))
    return out


def format_kernel(k: dict, live: bool = False) -> str:
    lines = [f"kernel: {k['span_s']:.2f} s, {k['ctxsw_per_s'] or 0:.0f} ctxsw/s, CPU busy "
             + " ".join(f"cpu{c} {v:.0f}%" for c, v in k["cpu_busy_pct"].items() if v is not None)]
    lost = k.get("lost")
    if lost:
        lines.append(f"  !! the ring buffer kept {lost['kept_pct']}% of the events ({lost['kept']} of {lost['written']}): "
                     f"statistics over the last {k['span_s']:.1f} s ({lost['window']}). For all of it: "
                     + (f"--buffer-mb {lost['buffer_mb_needed']}, " if lost.get("buffer_mb_needed") else "--buffer-mb, ")
                     + "fewer events (--events sched) or a shorter --duration")
    lines.append(f"  tasks by CPU time; wakeup latency (sched_wakeup to running) in {_unit('us')}")
    rows = [["", "", "", *_stats(k.get("wakeup_us"), "p50", "p95", "p99", "max"), "", "(all tasks)"]
            ] if k.get("wakeup_us") else []
    rows += [[f"{t['cpu_pct']:.2f}", str(t["switches"]), str(t["preempted"]),
              *_stats(t["wakeup_us"], "p50", "p95", "p99", "max"), str(t["pid"]), t["comm"]]
             for t in k["top_tasks"][:12 if live else 15]]
    lines += dist_table(rows, ["cpu%", "switches", "preempt", "p50", "p95", "p99", "max"], ["pid", "task"])
    if k["irqs"] and not live:
        lines.append(f"  IRQ and softirq handlers, durations in {_unit('us')}")
        lines += dist_table([[f"{i['total_ms']:.3f}", str(i["count"]), *_stats(i.get("dist"), "p50", "p99"),
                              _num(i["max_us"]), i["name"]] for i in k["irqs"]],
                            ["total ms", "count", "p50", "p99", "max"], ["handler"])
    return "\n".join(lines)


def format_summary(s: dict) -> str:
    """The text report of a summary; the histograms are in DIR/histograms.html (write_histograms)."""
    m = s.get("meta", {})
    lines = [f"{s['trace']}  board={m.get('board')} profile={m.get('profile')} rc={m.get('rc')} "
             f"wall={m.get('wall_s')} s", f"  command: {shlex.join(m.get('command') or []) or '-'}"]
    if s.get("board_state"):
        lines += format_board_state(s["board_state"])
    n = s.get("nsys")
    if n:
        if "error" in n:
            lines.append(f"nsys: {n['error']}")
        g = n.get("gpu")
        if g:
            lines.append(f"GPU: {g['kernel_launches']} kernel launches, {g['kernel_time_ms']:.1f} ms kernel time, "
                         f"busy {g['busy_pct']}% of {n['span_s']:.2f} s")
            lines.append(f"  kernels by GPU time; durations in {_unit('us')}")
            lines += dist_table([[f"{r['total_ms']:.2f}", f"{r['pct']:.1f}", str(r["count"]), _num(r["avg_us"]),
                                  *_stats(r.get("dist"), "p50", "p99"), _num(r["max_us"]), _short_symbol(r["name"], 60)]
                                 for r in g["top_kernels"][:10]],
                                ["total ms", "%", "count", "avg", "p50", "p99", "max"], ["kernel"])
        for mc in n.get("memcpy", []):
            lines.append(f"memcpy {mc['kind']}: {mc['count']}x, {mc['mb']:.1f} MB, {mc['total_ms']:.2f} ms")
        for key, title in (("cuda_api", "CUDA API calls"), ("nvtx", "NVTX ranges"), ("os_runtime", "OS runtime calls")):
            if n.get(key):
                lines.append(f"{title}, durations in {_unit('us')}:")
                lines += dist_table([[f"{r['total_ms']:.2f}", str(r["count"]), _num(r["avg_us"]),
                                      *_stats(r.get("dist"), "p50", "p99"), _num(r["max_us"]),
                                      _short_symbol(r["name"], 60)]
                                     for r in n[key][:8]], ["total ms", "count", "avg", "p50", "p99", "max"], ["name"])
        if n.get("cpu_samples"):
            lines.append("CPU samples (leaf functions):")
            lines += _table(n["cpu_samples"], [("samples", "samples", "7d"), ("function", "function", "")], 8)
        for e in n.get("errors", []):
            lines.append(f"  (skipped {e})")
    t = s.get("tegrastats")
    if t:
        mt = t["metrics"]

        def stat(k: str, scale: float = 1.0, unit: str = "") -> str:
            return f"{mt[k]['mean'] * scale:.1f}{unit} (max {mt[k]['max'] * scale:.1f}{unit})" if k in mt else "-"
        temps = [k for k in mt if k.startswith("temp_")]
        lines.append(f"tegrastats: {t['samples']} samples, {t['duration_s']:.1f} s; CPU {stat('cpu_avg_pct', unit='%')}"
                     f", GPU {stat('gpu_pct', unit='%')}, RAM {stat('ram_used_mb', 1 / 1024, 'G')}, "
                     f"VDD_IN {stat('power_vdd_in_mw', 1e-3, 'W')}"
                     + (f", energy {t['energy_j']} J" if "energy_j" in t else "")
                     + (f", hottest {max(mt[k]['max'] for k in temps):.1f}C" if temps else ""))
    be = s.get("bench")
    if be:
        for model, rows in be["models"].items():
            lines.append(f"{model}:")
            lines += _table(rows, [("p50_ms", "p50 ms", "8.2f"), ("p99_ms", "p99 ms", "8.2f"), ("fps", "FPS", "7.1f"),
                                   ("speedup_vs_ort_cuda", "x CUDA", "6.2f"), ("backend", "backend", "")], limit=12)
        for r in be["errors"]:
            lines.append(f"  FAILED {r['model']} {r['backend']}: {r['error']}")
    la = s.get("launch")
    if la:
        lines.append(f"launch ({m.get('mode', '?')}): {len(la['processes'])} processes started, "
                     f"{la['finished_cleanly']} finished cleanly, {len(la['crashed'])} crashed before shutdown, "
                     f"{la['errors']} error and {la['warnings']} warning lines")
        for c in la["crashed"]:
            lines.append(f"  CRASHED {c['process']} (pid {c['pid']}, exit code {c['exit']})")
        for e in la["first_errors"][:5]:
            lines.append(f"  {e[:160]}")
    pr = s.get("processes")
    if pr and pr.get("session"):
        lines.append(f"processes of the session: {pr['session_cpu_pct']}% CPU (100% = 1 core), "
                     f"{pr['session_rss_mb']} MB RSS, over {pr['duration_s']} s")
        lines += _table(pr["session"], [("cpu_share_pct", "cpu%", "6.1f"), ("cpu_mean_pct", "alive%", "6.1f"),
                                        ("cpu_max_pct", "max%", "6.1f"), ("rss_max_mb", "RSS MB", "7.1f"),
                                        ("alive_s", "alive s", "7.1f"), ("pid", "pid", "7d"),
                                        ("comm", "process", "")], limit=12)
    mi = s.get("meminfo")
    if mi:
        def trend(k: str) -> str:
            v = mi["keys"].get(k)
            return f"{k} {v['first_mb']:.0f} -> {v['last_mb']:.0f} MB ({v['slope_mb_min']:+.0f} MB/min)" if v else ""
        lines.append("memory: " + ", ".join(x for x in map(trend, ("MemAvailable", "Cached", "Shmem", "Slab",
                                                                    "SUnreclaim")) if x))
        nvmap = [trend(k) for k in mi["keys"] if k.startswith("NvMap")]
        if nvmap:
            lines.append("  " + ", ".join(nvmap))
    if s.get("memguard"):
        lines.append(f"  {s['memguard']}")
    if s.get("ros"):
        lines += format_ros(s["ros"])
    if s.get("rates"):
        lines.append("rates of --rates topics, Hz per second")
        lines += _grid(["median", "p10", "p90", "min", "max", "reports", "topic"],
                       [[_num(r["median_hz"]), _num(r["p10_hz"]), _num(r["p90_hz"]), _num(r["min_hz"]),
                         _num(r["max_hz"]), str(r["reports"]), topic]
                        for topic, r in s["rates"].items()], "rrrrrrl")
        probed = [(r["jitter"], [], [topic]) for topic, r in s["rates"].items() if r.get("jitter")]
        if probed:
            lines.append("  message intervals at the probe, ms (they include the probe's own scheduling and bursts of "
                         "delivery; late: > 1.5 x the median; lost messages show as drops in the rate)")
            lines += jitter_table(probed, [], ["topic"])
    b = s.get("bag")
    if b:
        lines.append(f"bag: {b['messages']} messages in {b['duration_s']} s")
        lines += _table(b["topics"], [("hz", "Hz", "8.2f"), ("messages", "msgs", "7d"), ("topic", "topic", "")],
                        limit=20)
        if b.get("series"):
            lines.append("  numeric topics: the value, or the latency in ms from header.stamp to recording")
            rows = [[str(v["n"]), *_stats(v, "mean", "p50", "p95", "p99", "min", "max"),
                     k + (f" ({v['nonfinite']} NaN/inf left out)" if v.get("nonfinite") else "")]
                    for k, v in list(b["series"].items())[:20]]
            lines += _grid(["n", "mean", "p50", "p95", "p99", "min", "max", "topic:field"], rows, "rrrrrrrl")
    lines += format_tails(s)
    for name, tail in (s.get("helpers") or {}).items():
        lines.append(f"{name}: {' | '.join(t.strip()[:100] for t in tail)}")
    k = s.get("kernel")
    if k:
        lines.append(format_kernel(k))
        lines.append(f"  open {s['dir']}/kernel.ftrace.txt in https://ui.perfetto.dev for the timeline")
    if n and n.get("report"):
        lines.append(f"  Nsight Systems GUI: {s['dir']}/{n['report']}")
    if s.get("dir") and distributions(s):
        lines.append(f"  histograms: {s['dir']}/histograms.html (open in a browser)")
    return "\n".join(lines)


def _all_traces() -> list[Path]:
    return sorted((d for d in (J.REPO / "traces").glob("*/*") if d.is_dir() and d.parent.name != "compare"),
                  key=lambda d: d.name)


def cmd_report(p, a) -> None:
    target = a.target or "latest"
    if Path(target).is_dir():
        d = Path(target).resolve()
    else:
        pool = _all_traces() if target == "latest" else sorted((J.REPO / "traces" / target).glob("*"))
        if not pool:
            J.fail(f"no traces for {target} (see: jxb trace list)")
        d = pool[-1]
    s = analyze(d)
    print(to_json(s) if a.json else format_summary(s))


def _resolve(target: str | None) -> Path:
    """A trace directory from DIR, a board name (its latest recording) or `latest`."""
    target = target or "latest"
    if Path(target).is_dir():
        return Path(target).resolve()
    pool = _all_traces() if target == "latest" else sorted((J.REPO / "traces" / target).glob("*"))
    if not pool:
        J.fail(f"no traces for {target} (see: jxb trace list)")
    return pool[-1]


def cmd_plot(p, a) -> None:
    """Plots + report.md per recording (toolchain/jxb_plot.py, matplotlib in the dev container)."""
    dirs = [_resolve(t) for t in (a.targets or ["latest"])]
    for d in dirs:
        analyze(d)
    rc = J.in_container(p, shlex.join(["python3", "/opt/jxb/toolchain/jxb_plot.py", *map(str, dirs)]),
                        cwd=str(J.REPO))
    sys.exit(rc)


def timeline(dirs: list[Path], out: Path | None = None) -> Path:
    """Perfetto timeline of recordings (jxb_perfetto.py): DIR/perfetto.json for one, traces/compare/<stamp>/ for
    several (e.g. the boards of one `jxb trace ... NAME,NAME` run)."""
    import jxb_perfetto   # imports this module
    for d in dirs:
        analyze(d)
    if out is None:
        out = (dirs[0] if len(dirs) == 1 else
               J.REPO / "traces" / "compare" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")) / "perfetto.json"
    for d, c in jxb_perfetto.export(dirs, out).items():
        print(f"  {Path(d).parent.name}/{Path(d).name}: from +{c['starts_at_s']} s, {', '.join(c['contains']) or 'no data'}"
              + ("" if c["board_clock_mapped"] else " (no board clock: placed by its host start time, to the second)"))
    J.info(f"timeline: {out} (open https://ui.perfetto.dev and drop the file in)")
    return out


def cmd_perfetto(p, a) -> None:
    timeline([_resolve(t) for t in (a.targets or ["latest"])], Path(a.out).resolve() if a.out else None)


def cmd_compare(p, a) -> None:
    """Several recordings side by side (e.g. native vs container, ONNX Runtime vs TensorRT): traces/compare/<name>/."""
    dirs = [_resolve(t) for t in a.targets]
    sums = [analyze(d) for d in dirs]
    labels, samples = recording_labels(sums), [load_samples(d) for d in dirs]
    print("\n".join(format_compare(sums, labels, a.hist, samples)))
    out = J.REPO / "traces" / "compare" / (a.name or dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    chosen = compare_selection([distributions(s) for s in sums], a.hist)[0]
    if chosen:
        J.info(f"histograms: {write_compare_histograms(out, sums, labels, chosen, samples)} (open in a browser)")
    rc = J.in_container(p, shlex.join(["python3", "/opt/jxb/toolchain/jxb_plot.py", "--compare", str(out),
                                       *(["--hist", *a.hist] if a.hist is not None else []), "--",
                                       *map(str, dirs)]), cwd=str(J.REPO))
    sys.exit(rc)


def cmd_list(p, a) -> None:
    rows = []
    for d in _all_traces():
        meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
        rows.append({"dir": str(d), "board": d.parent.name, "trace": d.name, "kind": meta.get("kind"),
                     "label": meta.get("label"), "command": meta.get("command"), "wall_s": meta.get("wall_s"),
                     "rc": meta.get("rc")})
    if a.json:
        print(json.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"{r['board']:12} {r['trace']:44} {str(r['wall_s']):>8} s  rc={r['rc']}  "
              f"{shlex.join(r['command'] or [])[:60]}")


# --------------------------------------------------------------------------------------------- parser
def register(sub, jxb) -> None:
    global J
    J = jxb
    t = sub.add_parser("trace", help="profile/trace on a board, analyze on the host",
                       description=__doc__, formatter_class=jxb.argparse.RawDescriptionHelpFormatter)
    ts = t.add_subparsers(dest="trace_cmd", required=True)

    def recording(name: str, help: str, fn) -> object:
        s = ts.add_parser(name, help=help)
        s.add_argument("name", help="board (boards.toml)")
        s.add_argument("--ws", help="workspace whose deployed install is sourced (default: current directory)")
        s.add_argument("--label", help="suffix of the trace directory")
        s.add_argument("--json", action="store_true", help="print summary.json instead of the text report")
        s.add_argument("--keep", action="store_true", help="keep the raw files on the board")
        s.add_argument("--interval", type=int, default=500, help="tegrastats interval in ms (default 500)")
        s.add_argument("--no-lock", action="store_true", help="don't wait for the board's measurement lock")
        s.set_defaults(fn=fn, cmd=[])
        return s

    s = recording("nsys", "Nsight Systems: jxb trace nsys NAME [options] -- CMD ...", cmd_nsys)
    s.add_argument("--duration", type=int, help="stop after S seconds (default: when CMD exits, or Ctrl-C)")
    s.add_argument("--delay", type=int, help="start collecting after S seconds")
    s.add_argument("--trace", default=NSYS_TRACE, help=f"APIs to trace (nsys --trace, default {NSYS_TRACE})")
    s.add_argument("--sample", choices=["process-tree", "none"], default="process-tree",
                   help="CPU sampling and context switches of the process tree")
    s.add_argument("--tegrastats", action="store_true", help="record tegrastats alongside")
    s.add_argument("--nsys-arg", action="append", default=[], help="extra nsys profile arguments (repeatable)")
    s = recording("tegrastats", "load, clocks, memory, temperatures, power [-- CMD ...]", cmd_tegrastats)
    s.add_argument("--duration", type=int, help="seconds (default 10 without CMD)")
    s.add_argument("--live", action="store_true", help="stream to the terminal instead of recording")
    s = recording("kernel", "ftrace: scheduler, IRQs, CPU frequency [-- CMD ...] (root on the board)", cmd_kernel)
    s.add_argument("--events", default="sched,irq,power",
                   help=f"comma list of presets ({', '.join(KERNEL_EVENTS)}) or tracefs events (sched/sched_switch)")
    s.add_argument("--duration", type=int, default=10, help="seconds, 0 = until Ctrl-C (default 10)")
    s.add_argument("--live", action="store_true", help="stream trace_pipe to the terminal")
    s.add_argument("--top", action="store_true", help="with --live: per-second scheduler statistics")
    s.add_argument("--root", choices=["sudo", "docker", "none"],
                   help="how to get root for tracefs (default: boards.toml trace_root, else sudo)")
    s.add_argument("--tegrastats", action="store_true", help="record tegrastats alongside")
    s.add_argument("--buffer-mb", type=int, help="ring buffer per CPU in MB (default: the duration in s, 8-32; the "
                   "report says when events were lost and what would have kept them)")
    s = recording("ros", "ROS 2 callbacks, topics and executors with LTTng, no root [-- CMD ...]", cmd_ros)
    s.add_argument("--duration", type=int, help="seconds (default: while CMD runs; without CMD 10)")
    s.add_argument("--tegrastats", action="store_true", help="record tegrastats alongside")
    s = ts.add_parser("bench", help="inference benchmark matrix: ONNX Runtime EPs and TensorRT engines")
    s.add_argument("name", help="board (boards.toml)")
    s.add_argument("--models", nargs="+", required=True, metavar="ONNX", help="models to benchmark")
    s.add_argument("--backends", default=BENCH_BACKENDS, help=f"comma list (default {BENCH_BACKENDS})")
    s.add_argument("--iters", type=int, default=200, help="timed iterations per run (CPU: 10)")
    s.add_argument("--interval", type=int, default=500, help="tegrastats interval in ms (default 500)")
    s.add_argument("--label", help="suffix of the trace directory")
    s.add_argument("--json", action="store_true", help="print summary.json instead of the text report")
    s.add_argument("--keep", action="store_true", help="keep the raw results on the board")
    s.add_argument("--no-lock", action="store_true", help="don't wait for the board's measurement lock")
    s.set_defaults(fn=cmd_bench, cmd=[])
    s = ts.add_parser("gui", help="the board's Nsight GUI as a window here (X11 over SSH) [-- ARGS ...]")
    s.add_argument("name", help="board (boards.toml)")
    s.add_argument("--ws", help="workspace whose deployed install is sourced (default: current directory)")
    s.add_argument("--tool", choices=["nsys", "ncu"], default="nsys", help="Nsight Systems or Nsight Compute")
    s.set_defaults(fn=cmd_gui, cmd=[])
    s = ts.add_parser("report", help="analyze a recording: [DIR|BOARD|latest]")
    s.add_argument("target", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_report)
    s = ts.add_parser("plot", help="plots and report.md for recordings: [DIR|BOARD|latest ...]")
    s.add_argument("targets", nargs="*")
    s.set_defaults(fn=cmd_plot)
    s = ts.add_parser("compare", help="recordings side by side: DIR ... (traces/compare/<name>/)")
    s.add_argument("targets", nargs="+")
    s.add_argument("--name", help="name of the comparison (default: timestamp)")
    s.add_argument("--hist", nargs="*", metavar="PATTERN",
                   help="compare the distributions whose name contains PATTERN (all without; default: a few of each "
                   "source)")
    s.set_defaults(fn=cmd_compare)
    s = ts.add_parser("perfetto", help="one Perfetto timeline of recordings: [DIR|BOARD|latest ...]")
    s.add_argument("targets", nargs="*")
    s.add_argument("--out", help="JSON file (default: DIR/perfetto.json, several: traces/compare/<stamp>/)")
    s.set_defaults(fn=cmd_perfetto)
    s = ts.add_parser("list", help="recordings in traces/")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)
