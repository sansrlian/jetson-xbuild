"""Offline tests of jxb trace's parsers and analysis (no board needed): python3 -m unittest discover -s tests/trace"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "toolchain"))
import jxb_trace  # noqa: E402

# recorded on nano-lab (JetPack 7.2.1, 25 W)
TEGRASTATS = [
    "01-14-1970 05:52:54 RAM 1808/7486MB (lfb 45x4MB) CPU [8%@1344,5%@1344,8%@1344,2%@1344,0%@1344,1%@1344] "
    "GR3D_FREQ 0% cpu@49.437C/49.437C soc2@48.281C/48.281C soc0@49.125C/49.125C gpu@49.156C/49.156C "
    "tj@49.781C/49.781C soc1@49.781C/49.781C VDD_IN 5184mW/5184mW/5184mW VDD_CPU_GPU_CV 1203mW/1203mW/1203mW "
    "VDD_SOC 1404mW/1404mW/1404mW",
    "01-14-1970 05:52:55 RAM 1810/7486MB (lfb 45x4MB) CPU [60%@1344,5%@1344,off,2%@1344,0%@1344,1%@1344] "
    "EMC_FREQ 12%@3199 GR3D_FREQ 87%@[918] cpu@50.0C/50.0C tj@52.5C/52.5C VDD_IN 8000mW/6592mW/8000mW",
]

# ftrace text as `cat trace` prints it with record-tgid (PREEMPT_RT flag column)
FTRACE = """\
# tracer: nop
#
#           TASK-PID     TGID     CPU#  |||||  TIMESTAMP  FUNCTION
#              | |         |        |   |||||     |         |
          <idle>-0       (-------) [000] d..2.  1000.000000: sched_switch: prev_comm=swapper/0 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=detector next_pid=2001 next_prio=120
        detector-2001    (   2000) [000] d..2.  1000.004000: sched_switch: prev_comm=detector prev_pid=2001 prev_prio=120 prev_state=S ==> next_comm=swapper/0 next_pid=0 next_prio=120
          <idle>-0       (-------) [000] dNh2.  1000.005000: sched_wakeup: comm=detector pid=2001 prio=120 target_cpu=000
          <idle>-0       (-------) [000] d..2.  1000.005050: sched_switch: prev_comm=swapper/0 prev_pid=0 prev_prio=120 prev_state=R ==> next_comm=detector next_pid=2001 next_prio=120
          <idle>-0       (-------) [001] d.h1.  1000.006000: irq_handler_entry: irq=24 name=eth0
          <idle>-0       (-------) [001] d.h1.  1000.006010: irq_handler_exit: irq=24 ret=handled
          <idle>-0       (-------) [001] ..s1.  1000.006020: softirq_entry: vec=3 [action=NET_RX]
          <idle>-0       (-------) [001] ..s1.  1000.006050: softirq_exit: vec=3 [action=NET_RX]
     kworker/1:2-77      (     77) [001] d..2.  1000.007000: sched_switch: prev_comm=kworker/1:2 prev_pid=77 prev_prio=120 prev_state=I ==> next_comm=rcu_preempt next_pid=15 next_prio=98
        detector-2001    (   2000) [000] d..2.  1000.009050: sched_switch: prev_comm=detector prev_pid=2001 prev_prio=120 prev_state=R+ ==> next_comm=ros2 run next_pid=2002 next_prio=120
        ros2 run-2002    (   2000) [000] d..2.  1000.010000: sched_switch: prev_comm=ros2 run prev_pid=2002 prev_prio=120 prev_state=S ==> next_comm=swapper/0 next_pid=0 next_prio=120
"""


class TegrastatsTest(unittest.TestCase):
    def test_line(self):
        s = jxb_trace.parse_tegrastats(TEGRASTATS[0])
        self.assertEqual((s["ram_used_mb"], s["ram_total_mb"]), (1808, 7486))
        self.assertEqual((s["cpu_avg_pct"], s["cpu_max_pct"], s["cpu_mhz"], s["cpu_online"]), (4.0, 8, 1344, 6))
        self.assertEqual(s["gpu_pct"], 0)
        self.assertNotIn("gpu_mhz", s)
        self.assertAlmostEqual(s["temp_tj_c"], 49.781)
        self.assertEqual((s["power_vdd_in_mw"], s["power_vdd_cpu_gpu_cv_mw"], s["power_vdd_soc_mw"]),
                         (5184, 1203, 1404))

    def test_offline_core_gpu_clock_emc(self):
        s = jxb_trace.parse_tegrastats(TEGRASTATS[1])
        self.assertEqual((s["cpu_online"], s["cpu_max_pct"]), (5, 60))
        self.assertEqual((s["gpu_pct"], s["gpu_mhz"], s["emc_pct"]), (87, 918, 12))
        self.assertIsNone(jxb_trace.parse_tegrastats("no tegrastats here"))

    def test_summary(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "tegrastats.log"
            log.write_text("\n".join(TEGRASTATS) + "\n")
            t = jxb_trace.tegrastats_summary(log, 500)
            self.assertEqual(t["samples"], 2)
            self.assertEqual(t["metrics"]["power_vdd_in_mw"]["max"], 8000)
            self.assertEqual(t["energy_j"], round((5184 + 8000) * 0.5 / 1000, 2))
            self.assertTrue((Path(d) / "tegrastats.csv").read_text().startswith("t_s,"))


class KernelTest(unittest.TestCase):
    def summary(self):
        st = jxb_trace.SchedStats()
        for line in FTRACE.splitlines():
            st.feed(line)
        return st.summary()

    def test_tasks(self):
        k = self.summary()
        tasks = {t["comm"]: t for t in k["top_tasks"]}
        self.assertAlmostEqual(tasks["detector"]["cpu_ms"], 8.0, places=3)
        self.assertEqual(tasks["detector"]["switches"], 2)
        self.assertEqual(tasks["detector"]["preempted"], 1)
        self.assertAlmostEqual(tasks["detector"]["wakeup_us"]["max"], 50.0, places=1)
        self.assertEqual((tasks["detector"]["wakeup_us"]["unit"], tasks["detector"]["wakeup_us"]["n"]), ("us", 1))
        self.assertEqual(k["wakeup_us"]["n"], 1)                     # all tasks: one wakeup in the fixture
        self.assertAlmostEqual(tasks["ros2 run"]["cpu_ms"], 0.95, places=3)   # comm with a space
        self.assertEqual(tasks["detector"]["tgid"], 2000)

    def test_cpus_irqs_processes(self):
        k = self.summary()
        self.assertAlmostEqual(k["span_s"], 0.01, places=6)
        self.assertAlmostEqual(k["cpu_busy_pct"][0], 89.5, places=1)
        irqs = {i["name"]: i for i in k["irqs"]}
        self.assertAlmostEqual(irqs["irq24 eth0"]["max_us"], 10.0, places=1)
        self.assertAlmostEqual(irqs["softirq NET_RX"]["max_us"], 30.0, places=1)
        self.assertEqual(irqs["irq24 eth0"]["dist"]["p50"], 10.0)      # rounded to the ns: no float noise
        text = jxb_trace.format_kernel(k)
        self.assertIn("(all tasks)", text)
        self.assertIn("IRQ and softirq handlers", text)
        proc = k["top_processes"][0]
        self.assertEqual((proc["tgid"], proc["comm"]), (2000, "detector"))
        self.assertAlmostEqual(proc["cpu_ms"], 8.95, places=3)

    def test_events(self):
        self.assertEqual(jxb_trace._expand_events("sched,irq/irq_handler_entry,irq")[:2],
                         ["sched/sched_switch", "sched/sched_wakeup"])
        self.assertEqual(jxb_trace._expand_events("irq,irq").count("irq/irq_handler_entry"), 1)

    def test_ring_buffer_overflow(self):
        # the buffer kept 11 of 44 events; CPU 1's data starts after CPU 0's: statistics from that marker on
        head, events = FTRACE.split("\n", 4)[:4], FTRACE.split("\n", 4)[4]
        lines = events.splitlines()
        text = "\n".join([head[0], "#", "# entries-in-buffer/entries-written: 11/44   #P:6", *head[1:],
                          *lines[:4], "##### CPU 1 buffer started ####", *lines[4:]]) + "\n"
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "kernel.ftrace.txt"
            f.write_text(text)
            k = jxb_trace.kernel_summary(f, buffer_mb=8)
        self.assertEqual(k["lost"]["kept_pct"], 25.0)
        self.assertEqual(k["lost"]["buffer_mb_needed"], 36)       # 8 MB * 44/11 * 1.1, rounded up
        self.assertEqual(k["lost"]["window"], "common to all CPUs")
        self.assertAlmostEqual(k["span_s"], 1000.010000 - 1000.006000, places=6)   # from the marker on
        self.assertIn("ring buffer kept 25.0%", jxb_trace.format_kernel(k))
        self.assertIn("--buffer-mb 36", jxb_trace.format_kernel(k))
        with tempfile.TemporaryDirectory() as d:   # nothing lost: no `lost`, all events
            f = Path(d) / "kernel.ftrace.txt"
            f.write_text(FTRACE)
            k = jxb_trace.kernel_summary(f, buffer_mb=8)
        self.assertNotIn("lost", k)
        self.assertAlmostEqual(k["span_s"], 0.01, places=6)


class NsysTest(unittest.TestCase):
    def test_sqlite(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "report.sqlite"
            con = sqlite3.connect(db)
            con.executescript("""
                CREATE TABLE StringIds (id INTEGER PRIMARY KEY, value TEXT);
                INSERT INTO StringIds VALUES (1, 'conv'), (2, 'gemm'), (3, 'cudaLaunchKernel'), (4, 'infer'),
                                             (5, 'pthread_cond_wait');
                CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (start INT, end INT, shortName INT, demangledName INT);
                INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (0, 1000000, 1, 1), (500000, 1500000, 2, 2),
                                                              (3000000, 4000000, 1, 1);
                CREATE TABLE CUPTI_ACTIVITY_KIND_MEMCPY (start INT, end INT, copyKind INT, bytes INT);
                INSERT INTO CUPTI_ACTIVITY_KIND_MEMCPY VALUES (0, 100000, 1, 7000000);
                CREATE TABLE CUPTI_ACTIVITY_KIND_RUNTIME (start INT, end INT, nameId INT);
                INSERT INTO CUPTI_ACTIVITY_KIND_RUNTIME VALUES (0, 10000, 3), (20000, 40000, 3);
                CREATE TABLE NVTX_EVENTS (start INT, end INT, text TEXT, textId INT);
                INSERT INTO NVTX_EVENTS VALUES (0, 2000000, NULL, 4), (100, NULL, 'mark', NULL);
                CREATE TABLE OSRT_API (start INT, end INT, nameId INT);
                INSERT INTO OSRT_API VALUES (0, 10000000, 5);
            """)
            con.close()
            n = jxb_trace.nsys_summary(db)
            self.assertEqual(n["span_s"], 0.01)
            self.assertEqual(n["gpu"]["kernel_launches"], 3)
            self.assertEqual(n["gpu"]["busy_ms"], 2.5)            # union of overlapping kernels
            self.assertEqual(n["gpu"]["top_kernels"][0]["name"], "conv")
            self.assertEqual(n["memcpy"][0]["kind"], "HtoD")
            self.assertEqual(n["cuda_api"][0]["count"], 2)
            self.assertEqual([r["name"] for r in n["nvtx"]], ["infer"])
            self.assertEqual(n["os_runtime"][0]["name"], "pthread_cond_wait")
            conv = n["gpu"]["top_kernels"][0]["dist"]            # durations in us
            self.assertEqual((conv["unit"], conv["n"], conv["min"], conv["max"]), ("us", 2, 1000.0, 1000.0))
            api = n["cuda_api"][0]["dist"]
            self.assertEqual((api["n"], api["min"], api["max"]), (2, 10.0, 20.0))
            self.assertEqual((n["nvtx"][0]["dist"]["n"], n["nvtx"][0]["dist"]["p50"]), (1, 2000.0))
            self.assertEqual(n["os_runtime"][0]["dist"]["max"], 10000.0)
            self.assertNotIn("errors", n)
            json.dumps(n)
            text = jxb_trace.format_summary({"trace": "t", "nsys": n})
            self.assertIn("kernels by GPU time; durations in", text)
            self.assertIn("NVTX ranges, durations in", text)

    def test_union(self):
        self.assertEqual(jxb_trace._union_ns([(0, 10), (5, 20), (30, 40)]), 30)
        self.assertEqual(jxb_trace._union_ns([]), 0)


class RatesTest(unittest.TestCase):
    def test_rates(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "rates.log"
            # the last report: the second in which the stack stopped
            rows = [{"probe": "/img", "t": i, "hz": hz, "n": int(hz)}
                    for i, hz in enumerate([3, 10, 20, 24, 23, 25, 22, 9])]
            log.write_text("starting\n" + "\n".join(json.dumps(r) for r in rows) + "\n")
            r = jxb_trace.rates_summary(log)["/img"]
            self.assertEqual(r["reports"], 8)
            self.assertEqual(r["median_hz"], 23.5)       # first three reports and the last one skipped
            self.assertEqual((r["min_hz"], r["max_hz"]), (22, 25))
            self.assertEqual((r["dist"]["n"], r["dist"]["unit"], sum(r["dist"]["hist"]["counts"])), (4, "Hz", 4))
            self.assertNotIn("jitter", r)                                 # probes before 2026-12: no intervals

    def test_intervals_and_drops(self):
        # jxb_rate_probe.py since 2026-12: the intervals of each second's messages (us); a 30 Hz topic that stalls
        hz = [10, 30, 30] + [30] * 12 + [20, 0, 30] + [30] * 2 + [12]
        dt = {15: [33333] * 19 + [66667], 16: [], 17: [100000] + [33333] * 29}   # a gap, a second without any
        rows = [{"probe": "/cam", "t": 100.0 + i, "hz": h, "n": h, "dt_us": dt.get(i, [33333] * h)}
                for i, h in enumerate(hz)]
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "rates.log"
            log.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n")
            r = jxb_trace.rates_summary(log)["/cam"]
        tail = r["dist"]["tail"]                                        # seconds below 90 % of 30 Hz
        self.assertEqual((tail["below"], tail["outliers"], tail["longest_run"], tail["warmup"]), (27.0, 2, 2, 0))
        self.assertEqual(tail["worst"][0], [13.0, 0.0])                 # 0 Hz, 13 s after the first kept report
        j = r["jitter"]
        self.assertEqual((j["period_ms"], j["nominal"], j["late"]), (33.333, False, 2))   # 66.7 and 100 ms
        self.assertIsNone(j["missed"])                                  # no nominal period: drops show in the rate
        self.assertEqual(j["interval"]["unit"], "ms")


# BOARD_STATE on nano-lab (25 W), shortened to two CPUs' idle states and three devfreq devices
BOARD_STATE = """\
nvpmodel:25W
nvfancontrol:active
/sys/devices/system/cpu/cpufreq/policy0/scaling_governor:performance
/sys/devices/system/cpu/cpufreq/policy4/scaling_governor:performance
/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq:729600
/sys/devices/system/cpu/cpufreq/policy4/scaling_min_freq:729600
/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq:1344000
/sys/devices/system/cpu/cpufreq/policy4/scaling_max_freq:1344000
/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq:1344000
/sys/devices/system/cpu/cpufreq/policy4/scaling_cur_freq:1344000
/sys/devices/system/cpu/cpufreq/policy0/cpuinfo_min_freq:115200
/sys/devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq:1728000
/sys/devices/system/cpu/cpu0/cpuidle/state0/disable:0
/sys/devices/system/cpu/cpu0/cpuidle/state1/disable:0
/sys/devices/system/cpu/cpu1/cpuidle/state0/disable:0
/sys/devices/system/cpu/cpu1/cpuidle/state1/disable:0
/sys/class/devfreq/15340000.vic/governor:performance
/sys/class/devfreq/17000000.gpu/governor:performance
/sys/class/devfreq/bwmgr/governor:bpmp-bwmgr
/sys/class/devfreq/15340000.vic/min_freq:115200000
/sys/class/devfreq/17000000.gpu/min_freq:306000000
/sys/class/devfreq/bwmgr/min_freq:204000000
/sys/class/devfreq/15340000.vic/max_freq:435200000
/sys/class/devfreq/17000000.gpu/max_freq:918000000
/sys/class/devfreq/bwmgr/max_freq:3199000000
/sys/class/devfreq/15340000.vic/cur_freq:435200000
/sys/class/devfreq/17000000.gpu/cur_freq:918000000
/sys/class/devfreq/bwmgr/cur_freq:2133000000
/sys/devices/platform/gpu.0/railgate_enable:0
/sys/devices/platform/pwm-fan/hwmon/hwmon0/pwm1:71
/sys/class/thermal/thermal_zone0/type:cpu-thermal
/sys/class/thermal/thermal_zone2/type:cv0-thermal
/sys/class/thermal/thermal_zone8/type:tj-thermal
/sys/class/thermal/thermal_zone0/temp:48781
/sys/class/thermal/thermal_zone8/temp:49250
"""


def jetson_clocks(state: str) -> str:
    """What jetson_clocks does to BOARD_STATE: minimum = maximum for CPUs and devfreq devices, idle states off."""
    lines = [line.split(":", 1) for line in state.splitlines()]
    top = {path.rsplit("/", 1)[0]: v for path, v in lines if path.endswith(("/scaling_max_freq", "/max_freq"))}
    out = []
    for path, v in lines:
        if path.endswith(("/scaling_min_freq", "/min_freq")):
            v = top[path.rsplit("/", 1)[0]]
        elif "/cpuidle/" in path:
            v = "1"
        out.append(f"{path}:{v}")
    return "\n".join(out) + "\n"


class BoardStateTest(unittest.TestCase):
    def test_parse(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "board_state_start.txt"
            f.write_text(BOARD_STATE)
            s = jxb_trace.board_state(f)
        self.assertEqual(s["nvpmodel"], "25W")
        self.assertEqual(s["cpu"]["policy0"], {"governor": "performance", "min_mhz": 729.6, "max_mhz": 1344.0,
                                               "cur_mhz": 1344.0, "hw_min_mhz": 115.2, "hw_max_mhz": 1728.0})
        self.assertEqual(s["devfreq"]["bwmgr"], {"governor": "bpmp-bwmgr", "min_mhz": 204.0, "max_mhz": 3199.0,
                                                 "cur_mhz": 2133.0})
        self.assertEqual(s["devfreq"]["17000000.gpu"]["max_mhz"], 918.0)
        self.assertEqual(s["cpuidle"], {"states": 4, "disabled": 0})
        self.assertIs(s["gpu_railgate"], False)
        self.assertEqual(s["fan"], {"nvfancontrol": "active", "pwm": [71]})
        self.assertEqual(s["temp_c"], {"cpu": 48.8, "tj": 49.2})   # cv0 has no reading
        self.assertEqual(jxb_trace.fixed_clocks(s), [])
        self.assertEqual(jxb_trace.board_settings(s)["EMC limits"], "204-3199 MHz")
        self.assertIsNone(jxb_trace.board_state(Path(d) / "missing.txt"))

    def test_jetson_clocks_during_recording(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "board_state_start.txt").write_text(BOARD_STATE)
            (Path(d) / "board_state_end.txt").write_text(jetson_clocks(BOARD_STATE))
            b = jxb_trace.board_state_summary(Path(d))
            self.assertEqual(b["fixed"], [])   # at the start
            self.assertEqual(jxb_trace.fixed_clocks(b["end"]),
                             ["CPU policy0 1344 MHz", "CPU policy4 1344 MHz", "15340000.vic 435.2 MHz",
                              "GPU 918 MHz", "EMC 3199 MHz", "4/4 CPU idle states disabled"])
            self.assertIn("EMC limits 204-3199 MHz -> 3199-3199 MHz", b["changed"])
            self.assertIn("CPU idle states disabled 0/4 -> 4/4", b["changed"])
            self.assertNotIn("power mode", " ".join(b["changed"]))
            text = "\n".join(jxb_trace.format_board_state(b))
            self.assertIn("power mode 25W, CPU performance 729.6-1344 MHz", text)
            self.assertIn("EMC bpmp-bwmgr 204-3199 MHz (at 2133)", text)
            self.assertIn("CHANGED during the recording", text)
            (Path(d) / "board_state_end.txt").unlink()
            (Path(d) / "board_state_start.txt").write_text(jetson_clocks(BOARD_STATE))
            b = jxb_trace.board_state_summary(Path(d))
            self.assertIn("EMC 3199 MHz", b["fixed"])
            self.assertNotIn("changed", b)
            self.assertIn("no end state", "\n".join(jxb_trace.format_board_state(b)))

    def test_health(self):
        # the third reset of F85: record at 1875937, boot at 1876066 (board clock)
        self.assertEqual(jxb_trace.board_health(94500, 1876066, 1875937),
                         "up 1 d 2 h; the last boot followed a kernel crash (129 s before it; pstore holds the log, "
                         "root-only; F85)")
        self.assertEqual(jxb_trace.board_health(3000, 1876066, None), "up 0 h 50 min, no kernel crash recorded")
        self.assertIn("8.0 days before the last boot", jxb_trace.board_health(3000, 1876066, 1876066 - 8 * 86400))

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_wrapper_keeps_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            remote = f"{d}/trace dir"
            rc = subprocess.run(["bash", "-c", jxb_trace.with_board_state(remote, "trap 'exit 9' EXIT; exit 3")],
                                timeout=30).returncode
            self.assertEqual(rc, 9)   # the command's own trap and exit stay in its subshell
            for name in ("board_state_start.txt", "board_state_end.txt"):
                self.assertIsNotNone(jxb_trace.board_state(Path(remote) / name))

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_wrapper_records_end_after_ctrl_c(self):
        # Ctrl-C in a terminal: SIGINT to the whole process group, the command dies of it
        with tempfile.TemporaryDirectory() as d:
            rc = subprocess.run(["bash", "-c", jxb_trace.with_board_state(d, "sh -c 'kill -INT 0; sleep 5'")],
                                start_new_session=True, timeout=30).returncode
            self.assertEqual(rc, 130)
            self.assertTrue((Path(d) / "board_state_end.txt").exists())


class TegrastatsIntervalTest(unittest.TestCase):
    def test_real_interval_from_stamps(self):
        # 130 samples every 506 ms (nominal 500 ms), stamped to the second like tegrastats does
        lines = []
        for i in range(130):
            t = 1209000 + i * 0.506
            stamp = jxb_trace.dt.datetime.fromtimestamp(int(t)).strftime("%m-%d-%Y %H:%M:%S")
            lines.append(f"{stamp} RAM 1800/7486MB CPU [10%@1344] GR3D_FREQ 0% VDD_IN 5000mW/5000mW/5000mW")
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "tegrastats.log"
            log.write_text("\n".join(lines) + "\n")
            s = jxb_trace.tegrastats_summary(log, 500)
        self.assertAlmostEqual(s["interval_real_ms"], 506, delta=1.5)
        self.assertAlmostEqual(s["energy_j"], 130 * 5.0 * 0.506, delta=0.5)   # 5 W over the real duration
        short = [None, 1.0, 1.5]   # too short to fit: the nominal interval stays
        self.assertEqual(jxb_trace.tegrastats_interval(short, 0.5), 0.5)


class PerfettoTest(unittest.TestCase):
    """A recording whose board clock is at 1970 (offset -1.8e9 s) lands on the host's time axis."""
    OFFSET = -1_800_000_000.0     # board - host
    BOARD_START = 1_200_000.0     # board wall clock at the start; its uptime then: 500 s
    HOST_START = BOARD_START - OFFSET

    def recording(self, d: Path) -> Path:
        r = d / "nano" / "20261109-120000-launch-x"
        (r / "bag/csv").mkdir(parents=True)
        (r / "meta.json").write_text(json.dumps({"board": "nano", "started": "2026-11-09T12:00:00+01:00",
                                                 "interval_ms": 500, "command": ["x"],
                                                 "clock": {"offset_s": self.OFFSET, "rtt_s": 0.003}}))
        (r / "board_state_start.txt").write_text(f"clock:{self.BOARD_START} 500.0\n" + BOARD_STATE)
        (r / "tegrastats.csv").write_text("t_s,cpu_avg_pct,gpu_pct,ram_used_mb,power_vdd_in_mw,temp_tj_c\n"
                                          "0.0,10,0,1800,5000,49.0\n0.5,20,50,1810,6000,49.5\n")
        (r / "procstat.log").write_text("R 1\nT 501.00\n")   # first sample 1 s after the start
        (r / "summary.json").write_text(json.dumps({"processes": {"session": [
            {"pid": 7, "comm": "detector", "series": [[0.0, 50.0, 100.0], [1.0, 60.0, 110.0]]}]}}))
        (r / "rates.log").write_text(json.dumps({"probe": "/img", "t": self.BOARD_START + 3, "hz": 30.0}) + "\n")
        (r / "bag/csv/inference.csv").write_text(f"t_ns,value\n{int((self.BOARD_START + 4) * 1e9)},11.5\n")
        con = sqlite3.connect(r / "report.sqlite")
        con.executescript(f"""
            CREATE TABLE TARGET_INFO_SESSION_START_TIME (utcEpochNs INT);
            INSERT INTO TARGET_INFO_SESSION_START_TIME VALUES ({int((self.BOARD_START + 2) * 1e9)});
            CREATE TABLE StringIds (id INT, value TEXT);
            INSERT INTO StringIds VALUES (1, 'conv');
            CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (start INT, end INT, shortName INT, streamId INT);
            INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (1000000, 1250000, 1, 7);
            CREATE TABLE NVTX_EVENTS (start INT, end INT, text TEXT, textId INT);
            INSERT INTO NVTX_EVENTS VALUES (0, 2000000, 'infer', NULL);
        """)
        con.close()
        return r

    def test_one_time_axis(self):
        import jxb_perfetto
        with tempfile.TemporaryDirectory() as d:
            rec = self.recording(Path(d))
            old = Path(d) / "nano" / "20261109-115959-tegrastats"   # no board clock: host start, to the second
            old.mkdir()
            (old / "meta.json").write_text(json.dumps({"board": "nano", "started": "2026-11-09T11:59:59+01:00"}))
            (old / "tegrastats.csv").write_text("t_s,cpu_avg_pct\n0.0,5\n")
            out = Path(d) / "t.json"
            contents = jxb_perfetto.export([rec, old], out)
            ev = json.loads(out.read_text())["traceEvents"]
        t0 = min(self.HOST_START, jxb_perfetto.dt.datetime.fromisoformat("2026-11-09T11:59:59+01:00").timestamp())

        def at(name: str) -> list[float]:   # seconds after the start of the recording
            return [round((e["ts"] / 1e6 + t0 - self.HOST_START), 3) for e in ev if e.get("name") == name
                    and e.get("pid") == 1]
        self.assertTrue(contents[str(rec)]["board_clock_mapped"])
        self.assertFalse(contents[str(old)]["board_clock_mapped"])
        self.assertEqual(at("CPU"), [0.5, 1.0])                     # first sample one interval after the start
        self.assertEqual(at("CPU detector (7)"), [1.0, 2.0])         # uptime 501 s = 1 s after the start
        self.assertEqual(at("rate /img"), [3.0])
        self.assertEqual(at("bag inference"), [4.0])
        self.assertEqual(at("conv"), [2.001])                        # nsys session start + 1 ms
        self.assertEqual(at("infer"), [2.0])
        kernel = next(e for e in ev if e.get("name") == "conv")
        self.assertEqual((kernel["dur"], kernel["tid"]), (250.0, 1007))
        self.assertIn("1 GPU kernels", contents[str(rec)]["contains"])
        self.assertEqual([e["args"]["name"] for e in ev if e.get("name") == "process_name"],
                         ["nano: 20261109-120000-launch-x", "nano: 20261109-115959-tegrastats"])


# babeltrace --clock-seconds --no-delta of ROS 2 tracepoints (format as recorded on nano-lab)
CTX = '{ cpu_id = 1 }, { vpid = 10, vtid = 10, procname = "detector" }'
ROS_TRACE = "\n".join(f"[{ts}] nano-001 ros2:{ev}: {ctx}, {{ {fields} }}" for ts, ev, fields, ctx in [
    ("1000.000100000", "rcl_node_init", 'node_handle = 0xA1, rmw_handle = 0xB1, node_name = "object_detection", '
                                        'namespace = "/"', CTX),
    ("1000.000200000", "rcl_subscription_init", 'subscription_handle = 0xC1, node_handle = 0xA1, '
     'rmw_subscription_handle = 0xD1, topic_name = "/camera/image", queue_depth = 10', CTX),
    ("1000.000300000", "rclcpp_subscription_init", "subscription_handle = 0xC1, subscription = 0xE1", CTX),
    ("1000.000400000", "rclcpp_subscription_callback_added", "subscription = 0xE1, callback = 0xF1", CTX),
    ("1000.000500000", "rclcpp_callback_register", 'callback = 0xF1, symbol = "std::_Bind<void (Detector::*(Detector*, '
     'std::_Placeholder<1>))(std::shared_ptr<sensor_msgs::msg::Image const> const&)>"', CTX),
    ("1000.000600000", "rcl_timer_init", "timer_handle = 0x71, period = 100000000", CTX),
    ("1000.000700000", "rclcpp_timer_callback_added", "timer_handle = 0x71, callback = 0xF2", CTX),
    ("1000.000800000", "rclcpp_timer_link_node", "timer_handle = 0x71, node_handle = 0xA1", CTX),
    ("1000.000900000", "rcl_publisher_init", 'publisher_handle = 0x91, node_handle = 0xA1, rmw_publisher_handle = 0x92, '
     'topic_name = "/detections", queue_depth = 10', CTX),
    ("1000.100000000", "rmw_take", "rmw_subscription_handle = 0xD1, message = 0x1, source_timestamp = 1000050000000, "
     "taken = 1", CTX),
    ("1000.100010000", "callback_start", "callback = 0xF1, is_intra_process = 0", CTX),
    ("1000.120010000", "rcl_publish", "publisher_handle = 0x91, message = 0x2", CTX),
    ("1000.122010000", "callback_end", "callback = 0xF1", CTX),
    ("1000.200000000", "callback_start", "callback = 0xF2, is_intra_process = 0", CTX.replace("vtid = 10", "vtid = 11")),
    ("1000.200500000", "callback_end", "callback = 0xF2", CTX.replace("vtid = 10", "vtid = 11")),
]) + "\n"


class RosTraceTest(unittest.TestCase):
    def test_summary(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "ros2.txt"
            f.write_text(ROS_TRACE)
            (Path(d) / "ros2.log").write_text("[warning] Tracer discarded 7 events between [a] and [b] in trace\n")
            r = jxb_trace.ros_summary(f)
        cbs = {c["what"]: c for c in r["callbacks"]}
        self.assertEqual(r["nodes"], ["/object_detection"])
        self.assertEqual((cbs["sub /camera/image"]["n"], cbs["sub /camera/image"]["mean_ms"]), (1, 22.0))
        self.assertEqual(cbs["sub /camera/image"]["node"], "/object_detection")
        self.assertIn("std::_Bind<void (Detector::*(Detector*,", cbs["sub /camera/image"]["symbol"])
        self.assertEqual((cbs["timer 100 ms"]["node"], cbs["timer 100 ms"]["mean_ms"]), ("/object_detection", 0.5))
        topics = {t["topic"]: t for t in r["topics"]}
        self.assertEqual(topics["/camera/image"]["latency_p50_ms"], 50.0)    # take 1000.1 s, source 1000.05 s
        self.assertEqual((topics["/camera/image"]["latency"]["unit"], topics["/camera/image"]["latency"]["max"]),
                         ("ms", 50.0))
        self.assertIsNone(topics["/detections"]["latency"])                 # published, never taken
        self.assertEqual(cbs["sub /camera/image"]["dist"]["p99"], 22.0)
        names = jxb_trace.distributions({"ros": r})
        self.assertIn("ros callback /object_detection sub /camera/image", names)
        self.assertIn("ros latency /camera/image", names)
        self.assertAlmostEqual(topics["/detections"]["publish_hz"], 1 / 0.2004, places=2)
        self.assertEqual(r["discarded_events"], 7)
        self.assertIn("LTTng discarded 7 events", "\n".join(jxb_trace.format_ros(r)))

    def test_timeline_slices(self):
        import jxb_perfetto
        with tempfile.TemporaryDirectory() as d:
            rec = Path(d) / "nano" / "20261110-120000-launch-x"
            rec.mkdir(parents=True)
            (rec / "meta.json").write_text(json.dumps({"board": "nano", "clock": {"offset_s": -1.0e9}}))
            (rec / "board_state_start.txt").write_text("clock:1000.0 50.0\n")
            (rec / "ros2.txt").write_text(ROS_TRACE)
            ev = json.loads((jxb_perfetto.export([rec], Path(d) / "t.json"), (Path(d) / "t.json").read_text())[1])
        cb = next(e for e in ev["traceEvents"] if e.get("name") == "sub /camera/image")
        self.assertAlmostEqual(cb["ts"], 100010.0, places=1)    # 0.10001 s after the recording's start, in us
        self.assertAlmostEqual(cb["dur"], 22000.0, places=1)
        self.assertIn("detector 10", [e["args"]["name"] for e in ev["traceEvents"] if e.get("name") == "thread_name"])


# Inference times as /object_detection/inference_time records them (ms): a slow first inference (warm-up), the bulk
# at 23-26 ms, one late outlier
INFERENCE_MS = [87.5] + [23.1 + 0.03 * (i % 97) for i in range(200)] + [106.3]


class HistogramTest(unittest.TestCase):
    def setUp(self):
        self.unicode = jxb_trace.UNICODE
        jxb_trace.UNICODE = True

    def tearDown(self):
        jxb_trace.UNICODE = self.unicode

    def test_distribution(self):
        d = jxb_trace.distribution(INFERENCE_MS, "ms")
        self.assertEqual((d["n"], d["unit"], d["min"], d["max"]), (202, "ms", 23.1, 106.3))
        self.assertEqual(d["p50"], sorted(INFERENCE_MS)[101])         # nearest rank, like _pct
        self.assertEqual(sum(d["hist"]["counts"]), 202)
        self.assertEqual(len(d["hist"]["counts"]), jxb_trace.HIST_BINS)
        self.assertEqual(d["hist"]["scale"], "log")                    # positive, max > 3 x min
        self.assertEqual(d["hist"]["counts"][-1], 1)                   # 106.3 in the last bin
        self.assertEqual(jxb_trace.distribution([-1.0, 0.0, 2.0])["hist"]["scale"], "linear")
        one = jxb_trace.distribution([5.0, 5.0])
        self.assertEqual((one["hist"]["counts"], one["stdev"]), ([2], 0.0))
        self.assertIsNone(jxb_trace.distribution([]))
        nan = jxb_trace.distribution([1.0, float("nan"), 2.0, float("inf")])   # a node that published NaN
        self.assertEqual((nan["n"], nan["max"], nan["nonfinite"]), (2, 2.0, 2))
        self.assertNotIn("nonfinite", jxb_trace.distribution([1.0]))
        self.assertIn("2 NaN/inf left out", jxb_trace.format_hist("bag x", nan)[0])

    def test_zero_durations(self):
        # ftrace counts in us: a 0 us handler stays on a log axis, in its first bin
        d = jxb_trace.distribution([0.0, 0.0, 1.0, 2.0, 50.0], "us")
        self.assertEqual((d["min"], d["hist"]["scale"], d["hist"]["lo"], d["hist"]["counts"][0]), (0.0, "log", 1.0, 3))
        self.assertEqual(jxb_trace.distribution([0.0, 1.0, 50.0])["hist"]["scale"], "linear")   # no unit: no
        short = jxb_trace.distribution([0.0, 1.0, 2.0], "us")         # linear from 0: the table's axis stays log
        self.assertEqual(jxb_trace.hist_axis([d, short]), ("log", 1.0, 50.0))

    def test_rebin_keeps_counts(self):
        d = jxb_trace.distribution(INFERENCE_MS, "ms")
        for axis in (("log", 10.0, 200.0), ("linear", 0.0, 120.0), ("log", 23.1, 106.3), ("linear", 30.0, 50.0)):
            cells = jxb_trace.rebin(d, axis, 24)
            self.assertAlmostEqual(sum(cells), 202, places=6)            # outside the axis: the edge cells
        cells = jxb_trace.rebin(d, ("linear", 0.0, 120.0), 24)          # 5 ms per cell
        self.assertAlmostEqual(cells[4] + cells[5], 200, places=6)      # the bulk, 20-30 ms
        point = jxb_trace.distribution([7.0])
        self.assertEqual(jxb_trace.rebin(point, ("linear", 0.0, 10.0), 10)[7], 1)

    def test_axis_and_ruler(self):
        d = jxb_trace.distribution(INFERENCE_MS, "ms")
        self.assertEqual(jxb_trace.hist_axis([d]), ("log", 20.0, 200.0))             # 1-2-5 bounds
        self.assertEqual(jxb_trace.hist_axis([d], zero=True)[:2], ("linear", 0.0))
        self.assertEqual(jxb_trace.hist_axis([d], snap=False), ("log", 23.1, 106.3))
        # labels start at their value; decades first, the set with a unit's 1
        self.assertEqual(jxb_trace.ruler(("log", 0.01, 1000.0), 24, "ms"), "10µs      1ms      100ms")
        self.assertEqual(jxb_trace.ruler(("log", 10.0, 200.0), 24, "ms"), "10ms  20ms   50ms 100ms ")
        self.assertEqual(jxb_trace.ruler(("linear", -0.5, 2.0), 24), "     0        1        2")
        self.assertEqual(jxb_trace.ruler(("log", 1.0, 1e5), 24, "us").split(), ["1µs", "100µs", "10ms"])

    def test_sparkline_and_ascii(self):
        self.assertEqual(jxb_trace.sparkline([0, 1, 4, 8, 0]), " ▁▄█ ")
        self.assertEqual(jxb_trace.sparkline([0.001, 100]), "▁█")        # any value at all shows
        jxb_trace.UNICODE = False
        self.assertEqual(jxb_trace.sparkline([0, 1, 4, 8, 0]), " .=@ ")
        text = "\n".join(jxb_trace.format_hist("bag x", jxb_trace.distribution(INFERENCE_MS, "us")))
        self.assertTrue(text.isascii())
        self.assertIn("bag x (us): n 202", text)                    # the unit in ASCII

    def test_detail(self):
        lines = jxb_trace.format_hist("bag /object_detection/inference_time:value",
                                      jxb_trace.distribution(INFERENCE_MS))
        self.assertIn("n 202, mean", lines[0])
        marks = {m: line for line in lines[1:] for m in line.split()[-2:] if m in ("p50", "p95", "p99", "max")}
        self.assertEqual(set(marks), {"p50", "p95", "p99", "max"})
        self.assertTrue(marks["max"].lstrip().startswith("["))
        self.assertIn("106.3]", marks["max"])                          # the last bin, closed
        self.assertTrue(any(line.strip() == "⋮" for line in lines))    # empty bins between bulk and outliers
        self.assertLessEqual(len(lines), 1 + 16)
        d = jxb_trace.distribution(INFERENCE_MS)
        for key in ("p50", "p95", "p99"):                              # each mark on the bin that holds it
            lo, hi = map(float, marks[key].split(")")[0].strip(" [").split(", "))
            self.assertTrue(lo <= d[key] < hi, (key, d[key], lo, hi))

    def test_tails(self):
        series = [(i * 0.2, v) for i, v in enumerate(INFERENCE_MS)]
        t = jxb_trace.tail_summary(series)
        self.assertEqual((t["n"], t["outliers"], t["warmup"], t["warmup_worst"]), (202, 2, 1, 87.5))
        self.assertEqual(t["worst"], [[40.2, 106.3], [0.0, 87.5]])      # largest first, s after the first value
        self.assertEqual((t["steady"]["n"], t["steady"]["max"]), (201, 106.3))
        self.assertLess(t["above"], 87.5)
        steady = jxb_trace.tail_summary([(i, 30.0) for i in range(20)])    # constant: no outlier at all
        self.assertEqual((steady["outliers"], steady["warmup"], steady["worst"]), (0, 0, []))
        self.assertIsNone(jxb_trace.tail_summary([(0, 1.0)] * 9))
        text = jxb_trace._tail_text(t, "ms")
        self.assertIn("2 of 202 (0.99 %) above", text)
        self.assertIn("warm-up: the first 1 (87.5 ms)", text)

    def test_jitter(self):
        j = jxb_trace.jitter_summary(jxb_trace.gaps_ms([0.0, 0.1, 0.2, 0.4, 0.5, 0.8]), 100.0)   # a 100 ms timer
        # 9 periods from 0 to 0.8 s, 6 runs: 3 without a run
        self.assertEqual((j["period_ms"], j["nominal"], j["late"], j["missed"]), (100.0, True, 2, 3))
        # late, then on schedule again (rclcpp keeps a timer's schedule): late but nothing missed
        late = jxb_trace.jitter_summary([100.0, 190.0, 10.0, 100.0], 100.0)
        self.assertEqual((late["late"], late["missed"]), (1, 0))
        self.assertEqual((j["interval"]["n"], j["interval"]["max"], j["spread_ms"]), (5, 300.0, 200.0))
        self.assertIsNone(jxb_trace.jitter_summary([5.0]))

    def test_numbers(self):
        self.assertEqual([jxb_trace._num(v) for v in (9999.6, 12345.6, 0.0401, 153.265, 0.0, 7)],
                         ["10000", "12346", "0.0401", "153.3", "0", "7"])

    def test_json_lists_on_one_line(self):
        obj = {"hist": {"counts": [1, 0, 2]}, "text": "a [\n 1,\n 2\n] b", "series": [[0.5, -1.0, 2e-05]], "e": []}
        text = jxb_trace.to_json(obj)
        self.assertIn('"counts": [1, 0, 2]', text)
        self.assertIn("[0.5, -1.0, 2e-05]", text)
        self.assertEqual(json.loads(text), obj)


# rosbag2 metadata.yaml (shortened) and the CSVs jxb_bag_csv.py writes
BAG_METADATA = """rosbag2_bagfile_information:
  version: 9
  storage_identifier: mcap
  duration:
    nanoseconds: 40000000000
  message_count: 1402
  topics_with_message_count:
    - topic_metadata:
        name: /object_detection/inference_time
        type: std_msgs/msg/Float32
        serialization_format: cdr
      message_count: 202
    - topic_metadata:
        name: /camera/color/camera_info
        type: sensor_msgs/msg/CameraInfo
        serialization_format: cdr
      message_count: 1200
"""


class BagTest(unittest.TestCase):
    def bag(self, d: Path) -> Path:
        (d / "bag/csv").mkdir(parents=True)
        (d / "bag/metadata.yaml").write_text(BAG_METADATA)
        (d / "bag/csv/object_detection__inference_time.csv").write_text(
            "t_ns,value,latency_ms\n" + "".join(f"{i * 200000000},{v},\n" for i, v in enumerate(INFERENCE_MS)))
        (d / "bag/csv/camera__color__camera_info.csv").write_text(
            "t_ns,value,latency_ms\n" + "".join(f"{i},,{1.0 + (i % 10) / 10}\n" for i in range(1200)))
        return d / "bag/metadata.yaml"

    def test_series(self):
        with tempfile.TemporaryDirectory() as d:
            b = jxb_trace.bag_summary(self.bag(Path(d)))
        inf = b["series"]["/object_detection/inference_time:value"]
        self.assertEqual((inf["n"], inf["unit"], inf["max"], inf["hist"]["scale"]), (202, None, 106.3, "log"))
        self.assertEqual((inf["tail"]["outliers"], inf["tail"]["warmup"]), (2, 1))   # warm-up 87.5, late 106.3
        self.assertEqual(inf["tail"]["worst"][0], [40.2, 106.3])            # 200 ms apart in the CSV
        cam = b["series"]["/camera/color/camera_info:latency_ms"]
        self.assertEqual((cam["n"], cam["unit"], cam["min"], cam["max"]), (1200, "ms", 1.0, 1.9))
        self.assertEqual(cam["hist"]["scale"], "linear")
        self.assertNotIn("/camera/color/camera_info:value", b["series"])
        self.assertEqual(inf["_samples"]["t"][:2], [0.0, 0.2])               # the raw values, for samples.json.gz
        self.assertEqual((inf["_samples"]["clock"], inf["_samples"]["v"][0]), ("board", INFERENCE_MS[0]))

    def test_samples_file(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.bag(d)
            s = jxb_trace.analyze(d)
            series = jxb_trace.load_samples(d)
            stored = json.loads((d / "summary.json").read_text())
        name = "bag /object_detection/inference_time:value"
        self.assertEqual(series[name]["v"], [jxb_trace._sig(v, 6) for v in INFERENCE_MS])   # 6 digits
        self.assertEqual(len(series[name]["t"]), len(INFERENCE_MS))
        self.assertNotIn("_samples", json.dumps(s) + json.dumps(stored))   # only in samples.json.gz
        self.assertEqual(jxb_trace.load_samples(Path("/nonexistent")), {})

    def test_report(self):
        jxb_trace.UNICODE = True
        try:
            with tempfile.TemporaryDirectory() as d:
                s = {"trace": "t", "bag": jxb_trace.bag_summary(self.bag(Path(d)))}
            text = jxb_trace.format_summary(s)
            row = next(line for line in text.splitlines() if line.endswith("inference_time:value"))
            self.assertIn("log", row.split())                         # its own axis, log from min to max
            self.assertRegex(row, r"23\.1  [█▇▆▅▄▃▂▁ ]{24}  106\.3")   # min, histogram, max
            full = jxb_trace.format_summary(s, hist=["inference"])
            self.assertIn("histograms of 1 distribution:", full)
            self.assertIn("bag /object_detection/inference_time:value: n 202", full)
            self.assertIn("none matches nothing", jxb_trace.format_summary(s, hist=["nothing"]))
            self.assertRegex(text, r"\n  bag /object_detection/inference_time:value: 2 of 202 \(0.99 %\) above")
            self.assertIn("  outliers: 2 of 202", full)                    # in the detailed histogram too
        finally:
            jxb_trace.UNICODE = None


class CompareTest(unittest.TestCase):
    def summaries(self) -> list[dict]:
        def rec(name: str, label: str, scale: float, extra: bool) -> dict:
            s = {"trace": name, "dir": f"/x/nano/{name}", "meta": {"label": label},
                 "bag": {"series": {"/object_detection/inference_time:value":
                                    jxb_trace.distribution([v * scale for v in INFERENCE_MS])}},
                 "rates": {"/img": {"dist": jxb_trace.distribution([30.0] * 50 + [21.0], "Hz")}}}
            if extra:
                s["rates"]["/only_here"] = {"dist": jxb_trace.distribution([1.0], "Hz")}
            return s
        return [rec("20261201-100000-launch-cuda", "cuda", 1.0, True),
                rec("20261201-100500-launch-trt", "trt", 0.45, False)]

    def test_side_by_side(self):
        jxb_trace.UNICODE = True
        try:
            sums = self.summaries()
            lines = jxb_trace.format_compare(sums, jxb_trace.recording_labels(sums))
        finally:
            jxb_trace.UNICODE = None
        text = "\n".join(lines)
        self.assertIn("bag /object_detection/inference_time:value\n  recording", text)
        rows = [line for line in lines if line.startswith(("  cuda ", "  trt "))]
        self.assertEqual(len(rows), 4)                                # two distributions x two recordings
        cuda, trt = rows[0], rows[1]
        # one axis: TensorRT's bulk lies left of CUDA's
        self.assertLess(trt.index("█"), cuda.index("█"))
        self.assertIn("rate /img (Hz)", text)
        self.assertIn("1 distribution is in one recording only", text)
        only = jxb_trace.format_compare(sums, ["a", "b"], ["inference"])
        self.assertNotIn("rate /img (Hz)", "\n".join(only))

    def test_selection(self):
        d = jxb_trace.distribution([1.0, 2.0])
        idx = [{**{f"rate /t{i}": d for i in range(8)}, **{f"ros callback /n timer {i} ms": d for i in range(8)}},
               {**{f"rate /t{i}": d for i in range(8)}, **{f"ros callback /n timer {i} ms": d for i in range(8)},
                "bag /only_here:value": d}]
        chosen, rest, single = jxb_trace.compare_selection(idx)
        self.assertEqual(sum(n.startswith("rate ") for n in chosen), 8)           # the user's topics: all
        self.assertEqual(sum(n.startswith("ros callback ") for n in chosen), 6)   # automatic ones: six
        self.assertEqual((rest, single), (2, 1))
        self.assertEqual(jxb_trace.compare_selection(idx, [])[1:], (0, 1))        # --hist alone: all
        self.assertEqual(jxb_trace.compare_selection(idx, ["timer 7"])[0], ["ros callback /n timer 7 ms"])

    def test_significance_lines(self):
        sums = self.summaries()
        name = "bag /object_detection/inference_time:value"
        samples = [{name: {"clock": "board", "t": None, "v": [v * scale for v in INFERENCE_MS]}}
                   for scale in (1.0, 0.45)]
        lines = jxb_trace.format_compare(sums, ["cuda", "trt"], ["inference"], samples)
        sig = next(line for line in lines if line.startswith("  trt vs cuda: "))
        # every value scaled by 0.45: both quantiles -55 %, p50's interval narrow, p99's of 202 values wide; trt's
        # values smaller in almost every pair (its warm-up and late outliers exceed cuda's bulk)
        self.assertRegex(sig, r"p50 -55 % \(-55\.\d to -54\.\d\), p99 -55 % \(.*Cliff's delta -0\.98, p < 0\.001")
        self.assertFalse(any(" vs " in line for line in jxb_trace.format_compare(sums, ["cuda", "trt"])))

    def test_labels(self):
        sums = self.summaries()
        self.assertEqual(jxb_trace.recording_labels(sums), ["cuda", "trt"])
        sums[1]["meta"]["label"] = "cuda"                             # same label: board/label, else the names
        self.assertEqual(jxb_trace.recording_labels(sums), [s["trace"] for s in sums])
        sums[1]["dir"] = "/x/samx/20261201-100500-launch-trt"
        self.assertEqual(jxb_trace.recording_labels(sums), ["nano/cuda", "samx/cuda"])


class StatsTest(unittest.TestCase):
    def test_mann_whitney(self):
        p, delta = jxb_trace.mann_whitney([1, 2, 3, 4, 5], [6, 7, 8, 9, 10])
        self.assertAlmostEqual(p, 0.01219, places=4)     # scipy.stats.mannwhitneyu, asymptotic, continuity
        self.assertEqual(delta, 1.0)
        # ties: b larger in 15 of 20 pairs (ties as halves); tie term (4^3 - 4) + (3^3 - 3) = 84, sd 3.837, z 1.173
        p, delta = jxb_trace.mann_whitney([1, 2, 2, 3], [2, 2, 3, 3, 4])
        self.assertAlmostEqual(p, 0.2409, places=4)
        self.assertAlmostEqual(delta, 0.5)
        self.assertEqual(jxb_trace.mann_whitney([1.0] * 5, [1.0] * 5), (1.0, 0.0))

    def test_quantile_boot(self):
        # the Beta shortcut has the distribution of a resample's quantile: compare with real resamples
        import random
        rng = random.Random(3)
        v = sorted(rng.expovariate(1.0) for _ in range(300))
        fast = jxb_trace.quantile_boot(v, 0.9, rng, 4000)
        slow = [jxb_trace._pct(sorted(rng.choices(v, k=len(v))), 0.9) for _ in range(4000)]
        for q in (0.05, 0.5, 0.95):
            self.assertAlmostEqual(jxb_trace._pct(sorted(fast), q), jxb_trace._pct(sorted(slow), q), delta=0.06)

    def test_significance(self):
        import random
        rng = random.Random(5)
        a = [rng.gauss(10, 1) for _ in range(500)]
        same = jxb_trace.significance(a, [rng.gauss(10, 1) for _ in range(500)])
        self.assertLess(same["p50"]["lo"], 0)
        self.assertGreater(same["p50"]["hi"], 0)              # no change: the interval holds 0
        self.assertGreater(same["p"], 0.01)
        slower = jxb_trace.significance(a, [x + 1 for x in a])
        self.assertTrue(8 < slower["p50"]["lo"] < 10 < slower["p50"]["hi"] < 12)   # +10 %
        self.assertLess(slower["p"], 1e-6)
        few = jxb_trace.significance(a[:50], a[:50])
        self.assertNotIn("p99", few)                         # p99 needs 100 values of each
        self.assertIsNone(jxb_trace.significance(a[:9], a))
        zero = jxb_trace.significance([0.0] * 300, [1.0] * 300)
        self.assertEqual((zero["p50"]["relative"], zero["p50"]["change"]), (False, 1.0))   # in the unit
        line = jxb_trace.format_significance(zero, "b", "a", "ms")
        self.assertIn("p50 +1 ms (+1 to +1)", line)


# a 100 ms timer of /object_detection that runs late once and skips a period, and a publisher on /detections
RUN = (("callback_start", "callback = 0xF2, is_intra_process = 0"),
       ("rcl_publish", "publisher_handle = 0x91, message = 0x2"), ("callback_end", "callback = 0xF2"))
ROS_JITTER = ROS_TRACE + "\n".join(f"[{1000.2 + t:.9f}] nano-001 ros2:{ev}: {CTX}, {{ {fields} }}"
                                   for t in (0.1, 0.2, 0.45, 0.5, 0.6) for ev, fields in RUN) + "\n"


class RosJitterTest(unittest.TestCase):
    def test_timers_and_publishers(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "ros2.txt"
            f.write_text(ROS_JITTER)
            r = jxb_trace.ros_summary(f)
        timer = r["timers"][0]
        self.assertEqual((timer["node"], timer["what"], timer["runs"], timer["period_ms"]),
                         ("/object_detection", "timer 100 ms", 6, 100.0))
        self.assertEqual((timer["late"], timer["missed"]), (1, 1))      # 250 ms: 1.5 periods passed, one skipped
        self.assertEqual(timer["interval"]["min"], 50.0)                # the run after the late one
        pub = next(p for p in r["publishers"] if p["topic"] == "/detections")
        self.assertEqual((pub["node"], pub["publishes"]), ("/object_detection", 6))   # 1000.12 s and the five above
        names = jxb_trace.distributions({"ros": r})
        self.assertIn("ros timer /object_detection timer 100 ms", names)
        self.assertIn("ros publish /detections", names)
        text = "\n".join(jxb_trace.format_ros(r))
        self.assertIn("timers: intervals between runs", text)
        self.assertIn("publishers by rate", text)


class MeminfoTest(unittest.TestCase):
    def test_trend(self):
        lines = ["R 100"]
        for i in range(5):   # MemAvailable falls 60 MB/min, Cached grows 120 MB/min, Shmem constant
            lines += [f"T {1000 + i}.00", "123 (bash) S 1 123 123 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 5 1 2",
                      f"M MemAvailable:    {5000 * 1024 - i * 1024} kB", f"M Cached:    {1000 * 1024 + i * 2048} kB",
                      "M Shmem:    10240 kB"]
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "procstat.log"
            log.write_text("\n".join(lines) + "\n")
            m = jxb_trace.meminfo_summary(log)
            self.assertEqual(m["samples"], 5)
            self.assertAlmostEqual(m["keys"]["MemAvailable"]["slope_mb_min"], -60.0)
            self.assertAlmostEqual(m["keys"]["Cached"]["slope_mb_min"], 120.0)
            self.assertEqual(m["keys"]["Shmem"]["slope_mb_min"], 0.0)
            self.assertTrue((Path(d) / "meminfo.csv").exists())


if __name__ == "__main__":
    unittest.main()
