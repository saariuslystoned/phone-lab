"""Unit tests for phonelab.vitals, RunWriter hooks, and vitals/bench CLI commands."""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from phonelab.__main__ import main as cli_main
from phonelab.adb import Adb
from phonelab.displays import Display
from phonelab.replay import RunWriter
from phonelab.vitals import (
    BrightnessGuard,
    VitalsGateError,
    append_jsonl,
    attach_to_run_json,
    check_live_busy_processes,
    check_unplugged,
    collect_vitals,
    compute_energy_delta,
    parse_battery,
    parse_devfreq,
    parse_gfxinfo_framestats,
    parse_loadavg,
    parse_meminfo,
    parse_surfaceflinger_latency,
    parse_thermal_zones,
    parse_thermalservice,
    redact_text,
    register_bench_cli,
    register_vitals_cli,
    summarize_vitals,
    wait_for_cool,
    wrap_taskset,
)

FAKE_SERIAL = "1A2B3C4D5E6F"
FAKE_LAN_TCP = "198.51.100.42:5555"
FAKE_TLS = "adb-1A2B3C4D5E6F-_adb-tls-connect._tcp"

DUMPSYS_BATTERY_DISCHARGING = """Current Battery Service state:
  AC powered: false
  USB powered: false
  Wireless powered: false
  Dock powered: false
  Charge counter: 3456000
  status: 3
  health: 2
  present: true
  level: 84
  scale: 100
  voltage: 4100
  temperature: 312
"""

DUMPSYS_THERMALSERVICE = """IsStatusOverride: false
Thermal Status: 1
Cached temperatures:
  Temperature{mValue=34.0, mType=3, mName=VIRTUAL-SKIN, mStatus=0}
  Temperature{mValue=30.0, mType=2, mName=battery, mStatus=0}
  Temperature{mValue=36.0, mType=0, mName=CPU, mStatus=0}
Current temperatures from HAL:
  Temperature{mValue=35.5, mType=3, mName=VIRTUAL-SKIN, mStatus=0}
  Temperature{mValue=31.5, mType=2, mName=battery, mStatus=0}
  Temperature{mValue=41.2, mType=0, mName=CPU, mStatus=0}
  Temperature{mValue=39.4, mType=1, mName=GPU, mStatus=0}
  Temperature{mValue=nan, mType=9, mName=NPU, mStatus=0}
Current cooling devices from HAL:
  CoolingDevice{mValue=0, mType=2, mName=battery}
  CoolingDevice{mValue=2, mType=1, mName=GPU}
"""

SF_LATENCY_SAMPLE = """16666666
1000000000\t1002000000\t1001000000
1016666666\t1018000000\t1017000000
1033333332\t1050000000\t1049000000
1049999998\t1066000000\t1065000000
0\t9223372036854775807\t0
"""

GFXINFO_SAMPLE = f"""Applications Graphics Acceleration Info:
Uptime: 12345 Realtime: 12345
Stats since: 10000ns
Total frames rendered: 100
Janky frames: 5 (5.00%)
50th percentile: 7ms
90th percentile: 14ms
95th percentile: 18ms
99th percentile: 25ms
50th gpu percentile: 3ms
---PROFILEDATA---
Flags,FrameTimelineVsyncId,IntendedVsync,Vsync,FrameCompleted,
0,101,1000000000,1000100000,1008000000,
0,102,1016666666,1016700000,1026666666,
0,103,1033333332,1033400000,1055333332,
0,104,1050000000,1050100000,1062000000,
---PROFILEDATA---
"""

SYSFS_PROBE_OUT = """FILE:/sys/class/power_supply/battery/current_now=-500000
FILE:/sys/class/power_supply/battery/voltage_now=4000000
FILE:/sys/class/power_supply/battery/charge_counter=3456000
FILE:/sys/class/power_supply/battery/status=Discharging
FILE:/sys/class/power_supply/battery/temp=315
FILE:/sys/class/power_supply/usb/online=0
FILE:/sys/class/power_supply/usb/type=USB
FILE:/sys/class/power_supply/wireless/type=Wireless
FILE:/sys/class/power_supply/wireless/online=0
FILE:/sys/class/thermal/thermal_zone0/type=soc_tpu
FILE:/sys/class/thermal/thermal_zone0/temp=43100
FILE:/sys/class/devfreq/1c000000.gpu/cur_freq=500000000
FILE:/sys/class/devfreq/1c000000.gpu/max_freq=850000000
FILE:/sys/class/devfreq/1c000000.gpu/min_freq=150000000
===LOADAVG===
0.75 0.60 0.55 2/910 4321
===MEMINFO===
MemTotal:        8192000 kB
MemFree:         1024000 kB
MemAvailable:    4096000 kB
Buffers:          100000 kB
Cached:          2000000 kB
"""


def setUpModule():
    # CLI calls without --lock-dir must not touch the live device-lock directory.
    lock_dir = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"PHONELAB_LOCK_DIR": lock_dir}))


class FakeVitalsAdb:
    def __init__(self, *, usb_online="0", bat_status="Discharging", soc_temp="41.2", bat_temp="315", ps_out="init\n"):
        self.serial = FAKE_SERIAL
        self.model = "Test Phone"
        self.tag = "test-phone"
        self.usb_online = usb_online
        self.bat_status = bat_status
        self.soc_temp = soc_temp
        self.bat_temp = bat_temp
        self.ps_out = ps_out
        self.calls: list[tuple[str, ...]] = []
        self.brightness = "128"
        self.brightness_mode = "1"

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>") if self.serial else text

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.calls.append(args)
        cmd = " ".join(args)
        if args[:2] == ("dumpsys", "battery"):
            return DUMPSYS_BATTERY_DISCHARGING
        if args[:2] == ("dumpsys", "thermalservice"):
            return DUMPSYS_THERMALSERVICE.replace("41.2", self.soc_temp)
        if args[:3] == ("dumpsys", "SurfaceFlinger", "--latency"):
            return SF_LATENCY_SAMPLE
        if args[:2] == ("dumpsys", "gfxinfo"):
            return GFXINFO_SAMPLE
        if len(args) == 1 and "power_supply" in cmd and cmd.endswith("; true"):
            return (
                SYSFS_PROBE_OUT
                .replace("usb/online=0", f"usb/online={self.usb_online}")
                .replace("battery/status=Discharging", f"battery/status={self.bat_status}")
                .replace("battery/temp=315", f"battery/temp={self.bat_temp}")
            )
        if len(args) == 1 and "devfreq" in cmd and cmd.endswith("; true"):
            return (
                "FILE:/sys/class/devfreq/1c000000.gpu/cur_freq=500000000\n"
                "FILE:/sys/class/devfreq/1c000000.gpu/max_freq=850000000\n"
                "FILE:/sys/class/devfreq/1c000000.gpu/min_freq=150000000\n"
            )
        if args[0] == "ps":
            return self.ps_out
        if args[:4] == ("settings", "get", "system", "screen_brightness"):
            return self.brightness + "\n"
        if args[:4] == ("settings", "get", "system", "screen_brightness_mode"):
            return self.brightness_mode + "\n"
        if args[:4] == ("settings", "put", "system", "screen_brightness"):
            self.brightness = args[4]
            return ""
        if args[:4] == ("settings", "put", "system", "screen_brightness_mode"):
            self.brightness_mode = args[4]
            return ""
        if args[:2] == ("logcat", "-d"):
            return "2026-12-13 10:00:00.000 +0000  100  100 I Demo: ok\n"
        if args[:2] == ("dumpsys", "dropbox"):
            return "Drop box contents: 0 entries\n"
        if args[:2] == ("cat", "/proc/sys/kernel/random/boot_id"):
            return "11111111-2222-3333-4444-555555555555\n"
        if len(args) == 1 and "/dev/kmsg" in cmd and cmd.endswith("; true"):
            return "6,10,1000,-;booted ok\n"
        if args[:2] == ("cat", "/proc/pvr/gpu00/debug_dump"):
            return ""
        if "bench" in cmd:
            return f"bench done on {FAKE_SERIAL} via {FAKE_LAN_TCP}\n"
        return ""


class RedactionTests(unittest.TestCase):
    def test_redacts_serials_lan_tcp_and_tls_preserves_loopback(self):
        adb = Adb(serial=FAKE_SERIAL)
        raw = (
            f"adb -s {FAKE_SERIAL} connect {FAKE_LAN_TCP} "
            f"tls={FAKE_TLS} ANDROID_SERIAL=999XYZ "
            f"local=127.0.0.1:8791 any=0.0.0.0:8792"
        )
        out = redact_text(raw, adb)
        self.assertNotIn(FAKE_SERIAL, out)
        self.assertNotIn(FAKE_LAN_TCP, out)
        self.assertNotIn("_adb-tls-connect._tcp", out)
        self.assertNotIn("999XYZ", out)
        self.assertIn("127.0.0.1:8791", out)
        self.assertIn("0.0.0.0:8792", out)


class TelemetryParserTests(unittest.TestCase):
    def test_parse_battery_power_and_unplugged(self):
        sysfs = {
            "/sys/class/power_supply/battery/current_now": "-500000",
            "/sys/class/power_supply/battery/voltage_now": "4000000",
            "/sys/class/power_supply/battery/charge_counter": "3456000",
            "/sys/class/power_supply/battery/status": "Discharging",
            "/sys/class/power_supply/battery/temp": "315",
            "/sys/class/power_supply/usb/online": "0",
        }
        bat = parse_battery(DUMPSYS_BATTERY_DISCHARGING, sysfs)
        self.assertEqual(bat["power_mw"], 2000.0)
        self.assertTrue(bat["unplugged_valid"])
        self.assertEqual(bat["temp_c"], 31.5)

        sysfs_usb = dict(sysfs)
        sysfs_usb["/sys/class/power_supply/usb/online"] = "1"
        sysfs_usb["/sys/class/power_supply/battery/status"] = "Charging"
        bat_charging = parse_battery(DUMPSYS_BATTERY_DISCHARGING, sysfs_usb)
        self.assertIsNone(bat_charging["power_mw"])
        self.assertFalse(bat_charging["unplugged_valid"])

        # USB-PD / AC / wireless or non-battery online supply -> NOT unplugged_valid
        ds_ac = DUMPSYS_BATTERY_DISCHARGING.replace("AC powered: false", "AC powered: true")
        self.assertFalse(parse_battery(ds_ac, sysfs)["unplugged_valid"])
        ds_wl = DUMPSYS_BATTERY_DISCHARGING.replace("Wireless powered: false", "Wireless powered: true")
        self.assertFalse(parse_battery(ds_wl, sysfs)["unplugged_valid"])
        sysfs_pd = dict(sysfs)
        sysfs_pd["/sys/class/power_supply/tcpm-source-psy/type"] = "USB_PD"
        sysfs_pd["/sys/class/power_supply/tcpm-source-psy/online"] = "1"
        self.assertFalse(parse_battery(DUMPSYS_BATTERY_DISCHARGING, sysfs_pd)["unplugged_valid"])

    def test_compute_energy_delta(self):
        start = {
            "timestamp": 100.0,
            "battery": {"charge_counter_uah": 3_500_000, "voltage_uv": 4_000_000, "power_mw": 2000.0},
        }
        end = {
            "timestamp": 110.0,
            "battery": {"charge_counter_uah": 3_499_000, "voltage_uv": 4_000_000, "power_mw": 2200.0},
        }
        delta = compute_energy_delta(start, end)
        self.assertEqual(delta["duration_s"], 10.0)
        self.assertEqual(delta["delta_charge_uah"], -1000)
        self.assertAlmostEqual(delta["net_mj"], 14400.0, places=3)
        self.assertAlmostEqual(delta["estimated_mj"], 21000.0, places=3)

    def test_parse_thermalservice_prefers_hal_and_skips_nan(self):
        parsed = parse_thermalservice(DUMPSYS_THERMALSERVICE)
        by_name = {z["name"]: z for z in parsed["zones"]}
        self.assertEqual(by_name["CPU"]["temp_c"], 41.2)
        self.assertEqual(by_name["CPU"]["source"], "hal")
        self.assertIn("NPU", parsed["suspended_sensors"])
        self.assertNotIn("NPU", by_name)
        for z in parsed["zones"]:
            self.assertTrue(math.isfinite(z["temp_c"]))
        self.assertEqual(len(parsed["cooling_devices"]), 2)

    def test_parse_thermal_zones_sysfs(self):
        zones = parse_thermal_zones({
            "/sys/class/thermal/thermal_zone0/type": "big-cluster",
            "/sys/class/thermal/thermal_zone0/temp": "44500",
            "/sys/class/thermal/thermal_zone1/type": "suspended",
            "/sys/class/thermal/thermal_zone1/temp": "",
            "/sys/class/thermal/thermal_zone2/type": "inner_disp_therm",
            "/sys/class/thermal/thermal_zone2/temp": "52000",
            "/sys/class/thermal/thermal_zone3/type": "outer_disp_therm",
            "/sys/class/thermal/thermal_zone3/temp": "51000",
        })
        by_name = {z["name"]: z for z in zones}
        self.assertEqual(len(zones), 3)
        self.assertEqual(by_name["big-cluster"]["temp_c"], 44.5)
        self.assertEqual(by_name["big-cluster"]["role"], "soc")
        self.assertEqual(by_name["inner_disp_therm"]["role"], "other")
        self.assertEqual(by_name["outer_disp_therm"]["role"], "other")

        ts_disp = parse_thermalservice(
            "Current temperatures from HAL:\n"
            "  Temperature{mValue=49.0, mType=4, mName=INNER-DISPLAY-DIFF, mStatus=0}\n"
            "  Temperature{mValue=40.0, mType=4, mName=isp_therm, mStatus=0}\n"
        )
        roles = {z["name"]: z["role"] for z in ts_disp["zones"]}
        self.assertEqual(roles["INNER-DISPLAY-DIFF"], "other")
        self.assertEqual(roles["isp_therm"], "soc")

    def test_parse_surfaceflinger_and_gfxinfo(self):
        sf = parse_surfaceflinger_latency(SF_LATENCY_SAMPLE)
        self.assertTrue(sf["readable"])
        self.assertEqual(sf["frame_count"], 4)
        self.assertEqual(sf["missed_frames"], 2)
        self.assertAlmostEqual(sf["refresh_hz"], 60.0, places=1)

        gfx = parse_gfxinfo_framestats(GFXINFO_SAMPLE, refresh_period_ns=16666666)
        self.assertEqual(gfx["summary"]["p50_ms"], 7.0)
        self.assertEqual(gfx["summary"]["p99_ms"], 25.0)
        self.assertEqual(gfx["profiledata"]["total_frames"], 4)
        self.assertEqual(gfx["profiledata"]["janky_frames"], 1)
        self.assertIsNotNone(gfx["profiledata"]["p95_ms"])

    def test_parse_devfreq_loadavg_meminfo(self):
        df = parse_devfreq({
            "/sys/class/devfreq/1c000000.gpu/cur_freq": "850000000",
            "/sys/class/devfreq/1c000000.gpu/max_freq": "850000000",
            "/sys/class/devfreq/1c000000.gpu/min_freq": "150000000",
        })
        self.assertTrue(df["gpu"]["at_max"])
        self.assertEqual(df["gpu"]["cur_mhz"], 850.0)

        la = parse_loadavg("0.75 0.60 0.55 2/910 4321\n")
        self.assertEqual(la["load_1m"], 0.75)
        self.assertEqual(la["running_threads"], 2)

        mi = parse_meminfo("MemTotal: 8192000 kB\nMemAvailable: 4096000 kB\n")
        self.assertEqual(mi["mem_used_mb"], 4000.0)

    def test_collect_vitals_full_and_degraded(self):
        adb = FakeVitalsAdb()
        sample = collect_vitals(adb, package="com.example.demo", surface_layer="Layer0")
        self.assertTrue(sample["battery"]["unplugged_valid"])
        self.assertEqual(sample["thermals"]["max_soc_c"], 43.1)
        self.assertEqual(sample["frames"]["gfxinfo"]["summary"]["p90_ms"], 14.0)
        self.assertEqual(sample["gpu_freq"]["cur_mhz"], 500.0)


class GatesAndControlsTests(unittest.TestCase):
    def test_wait_for_cool_succeeds_after_polling(self):
        readings = iter([
            {"timestamp": 1.0, "thermals": {"max_soc_c": 46.0, "battery_c": 35.0}},
            {"timestamp": 2.0, "thermals": {"max_soc_c": 41.0, "battery_c": 34.0}},
        ])
        clock = [0.0]

        def fake_sleep(dt_s):
            clock[0] += dt_s

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "cool.jsonl"
            res = wait_for_cool(
                FakeVitalsAdb(),
                max_soc_c=42.0,
                max_battery_c=38.0,
                timeout_s=30.0,
                poll_interval_s=5.0,
                log_path=log_file,
                collector=lambda _a: next(readings),
                sleep_fn=fake_sleep,
                time_fn=lambda: clock[0],
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["polls"], 2)
            self.assertEqual(len(log_file.read_text().splitlines()), 2)

    def test_wait_for_cool_timeout_and_unreadable_sensors(self):
        clock = [0.0]

        def fake_sleep(dt_s):
            clock[0] += dt_s

        with self.assertRaises(VitalsGateError) as ctx:
            wait_for_cool(
                FakeVitalsAdb(),
                max_soc_c=40.0,
                max_battery_c=38.0,
                timeout_s=10.0,
                poll_interval_s=5.0,
                collector=lambda _a: {"thermals": {"max_soc_c": 50.0, "battery_c": 35.0}},
                sleep_fn=fake_sleep,
                time_fn=lambda: clock[0],
            )
        self.assertEqual(ctx.exception.exit_code, 2)

        with self.assertRaises(VitalsGateError) as ctx2:
            wait_for_cool(
                FakeVitalsAdb(),
                max_soc_c=40.0,
                collector=lambda _a: {"thermals": {"max_soc_c": None, "battery_c": 35.0}},
            )
        self.assertEqual(ctx2.exception.exit_code, 2)

    def test_check_unplugged_fail_closed(self):
        self.assertTrue(check_unplugged({"battery": {"unplugged_valid": True, "usb_online": 0, "status": "Discharging"}})["ok"])
        with self.assertRaises(VitalsGateError) as ctx:
            check_unplugged({"battery": {"unplugged_valid": False, "usb_online": 1, "status": "Charging"}})
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_brightness_guard_restores_on_exception(self):
        adb = FakeVitalsAdb()
        with self.assertRaises(RuntimeError):
            with BrightnessGuard(adb, target_level=64):
                self.assertEqual(adb.brightness, "64")
                self.assertEqual(adb.brightness_mode, "0")
                raise RuntimeError("boom")
        self.assertEqual(adb.brightness, "128")
        self.assertEqual(adb.brightness_mode, "1")

    def test_wrap_taskset_strict_validation(self):
        self.assertEqual(wrap_taskset(["/data/local/tmp/bench", "-n", "5"], "0-6"),
                         ["taskset", "7f", "/data/local/tmp/bench", "-n", "5"])
        self.assertEqual(wrap_taskset(["./run"], "0x7f"), ["taskset", "7f", "./run"])
        self.assertEqual(wrap_taskset(["./run"], "0,2,4-5"), ["taskset", "35", "./run"])
        self.assertEqual(wrap_taskset(["./run"], "0"), ["taskset", "1", "./run"])
        self.assertEqual(wrap_taskset(["./run"], "4"), ["taskset", "10", "./run"])
        for bad in ("", "0x0", "6-2", "0-6; id", "0x7f && rm -rf /", "$(whoami)", "0-200"):
            with self.assertRaises(ValueError):
                wrap_taskset(["./run"], bad)

    def test_append_jsonl_summarize_and_attach_run_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            jsonl = tmp_path / "vitals.jsonl"
            s1 = {
                "timestamp": 10.0,
                "battery": {"charge_counter_uah": 100_000, "voltage_uv": 4_000_000, "power_mw": 1000.0, "unplugged_valid": True},
                "thermals": {"max_soc_c": 38.0, "battery_c": 30.0, "skin_c": 32.0},
                "gpu_freq": {"cur_freq": 400_000_000},
                "note": f"serial={FAKE_SERIAL} ip={FAKE_LAN_TCP}",
            }
            s2 = {
                "timestamp": 20.0,
                "battery": {"charge_counter_uah": 99_500, "voltage_uv": 4_000_000, "power_mw": 1200.0, "unplugged_valid": True},
                "thermals": {"max_soc_c": 42.0, "battery_c": 31.0, "skin_c": 34.0},
                "gpu_freq": {"cur_freq": 600_000_000},
            }
            adb = Adb(serial=FAKE_SERIAL)
            append_jsonl(jsonl, s1, adb=adb)
            text = jsonl.read_text()
            self.assertNotIn(FAKE_SERIAL, text)
            self.assertNotIn(FAKE_LAN_TCP, text)

            summary = summarize_vitals([s1, s2])
            self.assertEqual(summary["sample_count"], 2)
            self.assertEqual(summary["thermals"]["max_soc_c"]["max"], 42.0)

            run_dir = tmp_path / "run1"
            run_dir.mkdir()
            (run_dir / "run.json").write_text(json.dumps({"schema": "phone-lab.run.v1", "run_id": "run1"}))
            attach_to_run_json(run_dir, vitals=summary, faults={"clean": True, "ip": FAKE_LAN_TCP}, adb=adb)
            loaded = json.loads((run_dir / "run.json").read_text())
            self.assertIn("vitals", loaded)
            self.assertNotIn(FAKE_LAN_TCP, loaded["faults"]["ip"])
            self.assertIn(loaded["faults"]["ip"], ("<serial>", "<tcp-serial>"))


class RunWriterHooksTests(unittest.TestCase):
    def _make_writer(self, runs_dir: Path, **extra) -> RunWriter:
        disp = Display(
            sf_id="0", unique_id="local:0", name="Built-in", kind="physical",
            logical_id=0, width=1080, height=2400, state="ON", owner=None,
            status_bar_px=100, role="human",
        )
        return RunWriter(
            runs_dir=runs_dir, run_id="run-vitals-hook", kind="replay",
            device={"model": "Test Phone"}, trail_path_src=None, trail_name="demo",
            step_count=0, source_run_id=None, displays=[disp], session=None,
            command="replay", **extra,
        )

    def test_runwriter_omits_keys_when_none_and_persists_when_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp)
            writer = self._make_writer(runs_dir)
            writer.begin()
            doc = json.loads((runs_dir / "run-vitals-hook" / "run.json").read_text())
            self.assertNotIn("vitals", doc)
            self.assertNotIn("faults", doc)

            writer.attach_vitals({"sample_count": 3})
            writer.attach_faults({"status": "CLEAN", "clean": True})
            doc2 = json.loads((runs_dir / "run-vitals-hook" / "run.json").read_text())
            self.assertEqual(doc2["vitals"]["sample_count"], 3)
            self.assertEqual(doc2["faults"]["status"], "CLEAN")

            final = writer.finish("ok", None)
            self.assertEqual(final["vitals"]["sample_count"], 3)
            self.assertEqual(final["faults"]["status"], "CLEAN")


class VitalsAndBenchCliTests(unittest.TestCase):
    def test_cli_vitals_json_and_gates(self):
        fake_adb = FakeVitalsAdb()
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "v.jsonl"
            buf = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = fake_adb
                with contextlib.redirect_stdout(buf):
                    rc = cli_main([
                        "vitals", "--package", "com.example.demo",
                        "--require-unplugged", "--log", str(log_path), "--json",
                    ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["battery"]["unplugged_valid"])
            self.assertTrue(log_path.is_file())

            # Plugged in -> exit 4
            plugged_adb = FakeVitalsAdb(usb_online="1", bat_status="Charging")
            buf2 = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = plugged_adb
                with contextlib.redirect_stdout(buf2):
                    rc2 = cli_main(["vitals", "--require-unplugged", "--json"])
            self.assertEqual(rc2, 4)

    def test_cli_bench_success_and_busy_process_gate(self):
        fake_adb = FakeVitalsAdb()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            run_dir = tmp_path / "run-1"
            run_dir.mkdir()
            (run_dir / "run.json").write_text(json.dumps({"schema": "phone-lab.run.v1", "run_id": "run-1"}))
            log_path = tmp_path / "bench.jsonl"
            buf = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = fake_adb
                with contextlib.redirect_stdout(buf):
                    rc = cli_main([
                        "bench", "--package", "com.example.demo",
                        "--require-unplugged", "--taskset", "0-6",
                        "--brightness", "90", "--run-dir", str(run_dir),
                        "--log", str(log_path), "--json",
                        "--", "/data/local/tmp/gpu_bench", "--iters", "10",
                    ])
            self.assertEqual(rc, 0)
            res = json.loads(buf.getvalue())
            self.assertTrue(res["ok"])
            self.assertEqual(res["command"], ["taskset", "7f", "/data/local/tmp/gpu_bench", "--iters", "10"])
            self.assertNotIn(FAKE_SERIAL, buf.getvalue())
            self.assertNotIn(FAKE_LAN_TCP, buf.getvalue())
            self.assertEqual(fake_adb.brightness, "128")
            run_doc = json.loads((run_dir / "run.json").read_text())
            self.assertIn("vitals", run_doc)
            self.assertIn("faults", run_doc)

            # Live busy process -> exit 4
            busy_adb = FakeVitalsAdb(ps_out="NAME\ninit\nllama-bench\n")
            self.assertEqual(check_live_busy_processes(busy_adb), ["llama-bench"])
            buf_busy = io.StringIO()
            with mock.patch("phonelab.__main__.Adb") as mock_adb_cls:
                mock_adb_cls.return_value.resolve.return_value = busy_adb
                with contextlib.redirect_stdout(buf_busy):
                    rc_busy = cli_main(["bench", "--json", "--", "/data/local/tmp/gpu_bench"])
            self.assertEqual(rc_busy, 4)

    def test_cli_registration_handles_parent_with_json_and_lock_flags(self):
        import argparse

        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        parent = argparse.ArgumentParser(add_help=False)
        parent.add_argument("--json", action="store_true")
        parent.add_argument("--no-lock", action="store_true")
        parent.add_argument("--lock-owner")
        parent.add_argument("--lock-dir")

        register_vitals_cli(sub, parent)
        register_bench_cli(sub, parent)
        ns = parser.parse_args(["bench", "--json", "--no-lock", "--lock-owner", "me", "--", "echo", "ok"])
        self.assertTrue(ns.json)
        self.assertTrue(ns.no_lock)
        self.assertEqual(ns.lock_owner, "me")


if __name__ == "__main__":
    unittest.main()
