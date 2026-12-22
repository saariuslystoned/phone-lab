"""Offline replay and unit tests for phonelab.driver_stats (`FreePVRStats` v1)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from phonelab.driver_stats import (
    CLOCK_DOMAIN,
    DRIVER_STATS_MAX_BYTES,
    DRIVER_STATS_TAG,
    DriverStatsCorrelator,
    build_package_metadata,
    parse_device_monotonic_ns,
    parse_driver_stats_line,
    read_session_start_mono_ns,
)
from phonelab.telemetry import run_telemetry
from tests.test_telemetry import FAKE_PNG, FakeClock, LAYER_A, ScriptedAdb, _make_latency_text


def _make_payload(
    *,
    v: int = 1,
    seq: int = 1,
    pid: int = 1000,
    counter_epoch: str | int = "ep-1",
    reporter_scope: str = "process",
    device_id: str | int | None = None,
    mono_ns: int = 10_000_000_000,
    compile_count: int = 0,
    compile_ns: int = 0,
    fence_wait_count: int = 0,
    fence_wait_ns: int = 0,
    submit_count: int = 0,
    present_count: int = 0,
    alloc_requested_bytes: int = 0,
    bptc_transcode_count: int | None = None,
    bptc_transcode_ns: int | None = None,
    inflight_count: int | None = 0,
    oldest_op_type: str | None = None,
    oldest_op_age_ms: float | None = None,
    slow_op_count: int | None = 0,
    max_op_ms: float | None = 0.0,
) -> str:
    obj: dict[str, object] = {
        "v": v,
        "seq": seq,
        "pid": pid,
        "counter_epoch": counter_epoch,
        "reporter_scope": reporter_scope,
        "device_id": device_id,
        "mono_ns": mono_ns,
        "compile_count": compile_count,
        "compile_ns": compile_ns,
        "fence_wait_count": fence_wait_count,
        "fence_wait_ns": fence_wait_ns,
        "submit_count": submit_count,
        "present_count": present_count,
        "alloc_requested_bytes": alloc_requested_bytes,
    }
    if bptc_transcode_count is not None:
        obj["bptc_transcode_count"] = bptc_transcode_count
    if bptc_transcode_ns is not None:
        obj["bptc_transcode_ns"] = bptc_transcode_ns
    if inflight_count is not None:
        obj["inflight_count"] = inflight_count
    if oldest_op_type is not None:
        obj["oldest_op_type"] = oldest_op_type
    if oldest_op_age_ms is not None:
        obj["oldest_op_age_ms"] = oldest_op_age_ms
    if slow_op_count is not None:
        obj["slow_op_count"] = slow_op_count
    if max_op_ms is not None:
        obj["max_op_ms"] = max_op_ms
    return json.dumps(obj, separators=(",", ":"))


class DriverStatsParserTests(unittest.TestCase):
    def test_parses_raw_and_logcat_formats_including_bptc_and_inflight(self):
        payload = _make_payload(
            seq=3,
            pid=4242,
            counter_epoch="4242-999",
            reporter_scope="device",
            device_id="devA",
            mono_ns=123_456_789_000,
            compile_count=12,
            compile_ns=5_000_000,
            fence_wait_count=8,
            fence_wait_ns=2_500_000,
            submit_count=40,
            present_count=39,
            alloc_requested_bytes=16 * 1024 * 1024,
            bptc_transcode_count=5,
            bptc_transcode_ns=900_000,
            inflight_count=2,
            oldest_op_type="fence_wait",
            oldest_op_age_ms=420.5,
            slow_op_count=1,
            max_op_ms=610.0,
        )
        self.assertLessEqual(len(payload.encode("utf-8")), DRIVER_STATS_MAX_BYTES)

        samples = [
            payload,
            f"123.456789  4242  4250 I {DRIVER_STATS_TAG}: {payload}",
            f"12-20 18:00:00.123  4242  4250 I {DRIVER_STATS_TAG}: {payload}",
            f"I/{DRIVER_STATS_TAG}( 4242): {payload}",
        ]
        for line in samples:
            rec, err = parse_driver_stats_line(line)
            self.assertIsNone(err, line)
            assert rec is not None
            self.assertEqual(rec["v"], 1)
            self.assertEqual(rec["seq"], 3)
            self.assertEqual(rec["pid"], 4242)
            self.assertEqual(rec["counter_epoch"], "4242-999")
            self.assertEqual(rec["reporter_scope"], "device")
            self.assertEqual(rec["device_id"], "devA")
            self.assertEqual(rec["counters"]["bptc_transcode_count"], 5)
            self.assertEqual(rec["counters"]["bptc_transcode_ns"], 900_000)
            self.assertEqual(rec["inflight_count"], 2)
            self.assertEqual(rec["oldest_op_type"], "fence_wait")
            self.assertEqual(rec["oldest_op_age_ms"], 420.5)

    def test_rejects_schema_violations_and_oversized_lines(self):
        # Wrong tag is ignored cleanly
        rec, err = parse_driver_stats_line(f"123.0  1  2 I OtherTag: {_make_payload()}")
        self.assertIsNone(rec)
        self.assertEqual(err, "wrong_tag")

        # Process scope must have null device_id
        rec, err = parse_driver_stats_line(_make_payload(reporter_scope="process", device_id="dev0"))
        self.assertIsNone(rec)
        self.assertEqual(err, "process_scope_requires_null_device_id")

        # Device scope must have non-null device_id
        rec, err = parse_driver_stats_line(_make_payload(reporter_scope="device", device_id=None))
        self.assertIsNone(rec)
        self.assertEqual(err, "device_scope_requires_device_id")

        # Missing counter_epoch
        missing_ep = json.loads(_make_payload())
        del missing_ep["counter_epoch"]
        rec, err = parse_driver_stats_line(json.dumps(missing_ep))
        self.assertIsNone(rec)
        self.assertEqual(err, "missing_counter_epoch")

        # Oversized payload (> 4096 bytes)
        self.assertEqual(DRIVER_STATS_MAX_BYTES, 4096)
        huge = json.loads(_make_payload())
        huge["oldest_op_type"] = "x" * 4100
        rec, err = parse_driver_stats_line(json.dumps(huge))
        self.assertIsNone(rec)
        self.assertEqual(err, "payload_too_large")

        # Unsupported version & bool counter
        rec, err = parse_driver_stats_line(_make_payload(v=2))
        self.assertIsNone(rec)
        self.assertEqual(err, "unsupported_version")

        bad_bool = json.loads(_make_payload())
        bad_bool["submit_count"] = True
        rec, err = parse_driver_stats_line(json.dumps(bad_bool))
        self.assertIsNone(rec)
        self.assertEqual(err, "invalid_counter:submit_count")

        # Multiline rejected
        rec, err = parse_driver_stats_line(_make_payload() + "\nextra")
        self.assertIsNone(rec)
        self.assertEqual(err, "multiline_payload")

    def test_large_row_keeps_nested_integer_counters_unchanged(self):
        nested = {
            "synth_wait_buckets": {f"bucket_{i:02d}": i * 1000 for i in range(40)},
            "synth_reasons": {"alpha": 3, "beta": {"inner": 0}},
        }
        row = {**json.loads(_make_payload(submit_count=5)), **nested, "synth_mixed": {"n": 1, "label": "x"}}
        payload = json.dumps(row, separators=(",", ":"))
        self.assertTrue(1024 < len(payload) < 4096)
        rec, err = parse_driver_stats_line(payload)
        self.assertIsNone(err)
        assert rec is not None
        self.assertEqual(rec["nested_counters"], nested)
        corr = DriverStatsCorrelator()
        self.assertTrue(corr.ingest_line(payload)["accepted"])
        self.assertEqual(corr.snapshot()["streams"][0]["nested_counters"], nested)

    def test_rejected_rows_are_counted_once_and_not_reported_as_absent(self):
        corr = DriverStatsCorrelator(session_start_mono_ns=10_000_000_000)
        poll = [
            "--------- beginning of main",
            f"9.000000  1  2 I {DRIVER_STATS_TAG}: {{truncated before the session",
            f"11.000000  1  2 I {DRIVER_STATS_TAG}: {{truncated",
            f"12.000000  1  2 I {DRIVER_STATS_TAG}: {_make_payload(v=2)}",
            "12.500000  1  2 I OtherTag: hello",
        ]
        corr.ingest_lines(poll)
        corr.ingest_lines(poll)  # polling re-reads the same tail
        snap = corr.snapshot()
        self.assertEqual(snap["dropped"]["rejected_rows"], 2)
        self.assertEqual(snap["dropped"]["parse_errors"], {"invalid_json": 1, "unsupported_version": 1})
        self.assertEqual(snap["reason"], "all_rows_rejected")

    def test_monotonic_clock_probe_uses_clock_monotonic_never_proc_uptime(self):
        self.assertEqual(parse_device_monotonic_ns("1234.567890  100  101 I Test: hello\n"), 1_234_567_890_000)
        self.assertEqual(parse_device_monotonic_ns("CLOCK_MONOTONIC=9876543210\n"), 9_876_543_210)
        self.assertEqual(
            parse_device_monotonic_ns(_make_latency_text(16_666_666, [5_000_000_000, 5_016_666_666])),
            5_016_666_666,
        )

        class _ClockAdb:
            def __init__(self):
                self.cmds: list[tuple[str, ...]] = []

            def shell(self, *args: str, timeout: float = 5.0) -> str:
                self.cmds.append(args)
                if args[:3] == ("logcat", "-v", "monotonic"):
                    return "500.250000  1000  1001 I FreePVRStats: ok\n"
                raise AssertionError(f"unexpected cmd: {args}")

        adb = _ClockAdb()
        ticks = iter([10.0, 10.02])
        probe = read_session_start_mono_ns(adb, time_fn=lambda: next(ticks))
        self.assertEqual(probe["clock_domain"], CLOCK_DOMAIN)
        self.assertEqual(probe["session_start_mono_ns"], 500_250_000_000)
        self.assertAlmostEqual(probe["clock_uncertainty_ms"], 10.0, delta=0.01)
        self.assertTrue(all("/proc/uptime" not in " ".join(c) for c in adb.cmds))


class DriverStatsCorrelatorTests(unittest.TestCase):
    def test_absent_tag_reports_unavailable_not_zero(self):
        corr = DriverStatsCorrelator()
        snap = corr.snapshot()
        self.assertEqual(snap["status"], "unavailable")
        self.assertEqual(snap["reason"], "absent")
        self.assertEqual(snap["streams"], [])
        self.assertIn("not a driver hang", snap["note"])

    def test_concurrent_multi_device_lineages_do_not_thrash(self):
        corr = DriverStatsCorrelator(session_start_mono_ns=10_000_000_000)
        r_a1 = corr.ingest_line(
            _make_payload(pid=100, reporter_scope="device", device_id="devA", counter_epoch="epA", seq=1, mono_ns=10_000_000_000, submit_count=5)
        )
        r_b1 = corr.ingest_line(
            _make_payload(pid=100, reporter_scope="device", device_id="devB", counter_epoch="epB", seq=1, mono_ns=10_100_000_000, submit_count=2)
        )
        r_a2 = corr.ingest_line(
            _make_payload(pid=100, reporter_scope="device", device_id="devA", counter_epoch="epA", seq=2, mono_ns=11_000_000_000, submit_count=15)
        )
        r_b2 = corr.ingest_line(
            _make_payload(pid=100, reporter_scope="device", device_id="devB", counter_epoch="epB", seq=2, mono_ns=11_100_000_000, submit_count=8)
        )
        self.assertTrue(r_a1["accepted"] and r_b1["accepted"] and r_a2["accepted"] and r_b2["accepted"])
        self.assertFalse(r_a2["epoch_changed"])
        self.assertFalse(r_b2["epoch_changed"])
        self.assertEqual(r_a2["deltas"]["submit_count"], 10)
        self.assertEqual(r_b2["deltas"]["submit_count"], 6)
        self.assertEqual(corr.retired_epoch_drops, 0)

        snap = corr.snapshot(now_mono_ns=11_200_000_000)
        self.assertEqual(snap["status"], "available")
        self.assertEqual(len(snap["streams"]), 2)
        by_dev = {s["device_id"]: s for s in snap["streams"]}
        self.assertEqual(by_dev["devA"]["counter_epoch"], "epA")
        self.assertEqual(by_dev["devB"]["counter_epoch"], "epB")
        self.assertEqual(by_dev["devA"]["retired_epochs"], [])
        self.assertEqual(by_dev["devB"]["retired_epochs"], [])

    def test_pid_reuse_reporter_restart_and_retired_epoch_delayed_delivery(self):
        corr = DriverStatsCorrelator(session_start_mono_ns=1_000_000_000)
        # Epoch 1 (initial reporter instance)
        self.assertTrue(
            corr.ingest_line(_make_payload(pid=500, counter_epoch="ep-1", seq=1, mono_ns=2_000_000_000, submit_count=10))["accepted"]
        )
        # Reporter restart -> Epoch 2 (counters larger than ep-1; must NOT compute false cross-epoch delta!)
        restart = corr.ingest_line(
            _make_payload(pid=500, counter_epoch="ep-2", seq=4, mono_ns=3_000_000_000, submit_count=500)
        )
        self.assertTrue(restart["accepted"])
        self.assertTrue(restart["epoch_changed"])
        self.assertEqual(restart["retired_epoch"], "ep-1")
        self.assertEqual(restart["attach_mode"], "mid_epoch_attach")
        self.assertEqual(restart["delta_basis"], "mid_epoch_baseline")
        self.assertEqual(restart["deltas"]["submit_count"], 0)

        # PID reuse -> Epoch 3 starting cleanly at seq=1
        reuse = corr.ingest_line(
            _make_payload(pid=500, counter_epoch="ep-3", seq=1, mono_ns=4_000_000_000, submit_count=7)
        )
        self.assertTrue(reuse["accepted"])
        self.assertTrue(reuse["epoch_changed"])
        self.assertEqual(reuse["retired_epoch"], "ep-2")
        self.assertEqual(reuse["attach_mode"], "epoch_start")
        self.assertEqual(reuse["delta_basis"], "zero_origin")
        self.assertEqual(reuse["deltas"]["submit_count"], 7)

        # Delayed records from BOTH ep-1 and ep-2 must be dropped forever.
        d1 = corr.ingest_line(_make_payload(pid=500, counter_epoch="ep-1", seq=2, mono_ns=4_500_000_000, submit_count=99))
        d2 = corr.ingest_line(_make_payload(pid=500, counter_epoch="ep-2", seq=5, mono_ns=4_600_000_000, submit_count=600))
        self.assertFalse(d1["accepted"])
        self.assertEqual(d1["reason"], "retired_epoch")
        self.assertFalse(d2["accepted"])
        self.assertEqual(d2["reason"], "retired_epoch")
        self.assertEqual(corr.retired_epoch_drops, 2)

        snap = corr.snapshot(now_mono_ns=4_700_000_000)
        self.assertEqual(snap["streams"][0]["retired_epochs"], ["ep-1", "ep-2"])

    def test_pre_session_drop_duplicates_ooo_gaps_regression_and_stale(self):
        corr = DriverStatsCorrelator(session_start_mono_ns=10_000_000_000, stale_ms=2500.0)

        # Pre-session buffered line rejected
        pre = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=1, mono_ns=9_999_999_999))
        self.assertFalse(pre["accepted"])
        self.assertEqual(pre["reason"], "pre_session")

        # Mid-epoch attach at seq=10 -> zero-delta baseline
        first = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=10, mono_ns=10_000_000_000, submit_count=100))
        self.assertTrue(first["accepted"])
        self.assertEqual(first["attach_mode"], "mid_epoch_attach")
        self.assertEqual(first["deltas"]["submit_count"], 0)

        # Duplicate dropped
        dup = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=10, mono_ns=10_500_000_000, submit_count=100))
        self.assertFalse(dup["accepted"])
        self.assertEqual(dup["reason"], "duplicate")

        # Out-of-order seq dropped
        ooo = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=9, mono_ns=10_600_000_000, submit_count=90))
        self.assertFalse(ooo["accepted"])
        self.assertEqual(ooo["reason"], "out_of_order")

        # Sequence gap: 10 -> 14 (gap=3), elapsed=2.0s, submit delta=40 -> rate=20.0/s
        gap = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=14, mono_ns=12_000_000_000, submit_count=140))
        self.assertTrue(gap["accepted"])
        self.assertTrue(gap["gap_detected"])
        self.assertEqual(gap["gap_count"], 3)
        self.assertAlmostEqual(gap["elapsed_s"], 2.0, delta=1e-6)
        self.assertEqual(gap["deltas"]["submit_count"], 40)
        self.assertAlmostEqual(gap["rates"]["submit_count"], 20.0, delta=0.01)

        # Backward mono_ns with higher seq rejected as out_of_order
        bad_t = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=15, mono_ns=11_500_000_000, submit_count=150))
        self.assertFalse(bad_t["accepted"])
        self.assertEqual(bad_t["reason"], "out_of_order")

        # Counter regression flagged without negative delta
        reg = corr.ingest_line(_make_payload(pid=7, counter_epoch="e1", seq=16, mono_ns=13_000_000_000, submit_count=120))
        self.assertTrue(reg["accepted"])
        self.assertTrue(reg["counter_regression"])
        self.assertIsNone(reg["deltas"]["submit_count"])
        self.assertIsNone(reg["rates"]["submit_count"])

        # Stale stream marked unavailable (counters None, never 0)
        stale_snap = corr.snapshot(now_mono_ns=16_000_000_000)
        self.assertEqual(stale_snap["status"], "unavailable")
        self.assertEqual(stale_snap["reason"], "all_streams_stale")
        self.assertTrue(stale_snap["streams"][0]["stale"])
        self.assertEqual(stale_snap["streams"][0]["status"], "unavailable")
        self.assertIsNone(stale_snap["streams"][0]["counters"])
        self.assertIsNone(stale_snap["streams"][0]["deltas"])

    def test_package_metadata_and_run_telemetry_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            icd = Path(tmp) / "libicd_synth.bin"
            icd.write_bytes(b"synth-icd-bytes")
            meta_json = Path(tmp) / "meta.json"
            meta_json.write_text(json.dumps({"name": "synth-icd", "variant": "diagnostic"}), encoding="utf-8")

            pkg_meta = build_package_metadata(icd_path=icd, meta_json_path=meta_json, toggle_expected="on")
            self.assertEqual(pkg_meta["variant"], "diagnostic")
            self.assertEqual(pkg_meta["toggle_expected"], "on")
            self.assertEqual(len(pkg_meta["icd_sha256"]), 64)

            step = 16_666_666
            adb = ScriptedAdb(
                layers=[LAYER_A],
                latency_by_layer={LAYER_A: _make_latency_text(step, [1_000_000_000, 1_000_000_000 + step])},
                screenshot_bytes=FAKE_PNG,
            )
            clock = FakeClock()
            out_dir = Path(tmp) / "run"
            lines_q = [
                f"12.000000  1000  1001 I {DRIVER_STATS_TAG}: "
                + _make_payload(pid=1000, counter_epoch="e1", seq=1, mono_ns=12_000_000_000, submit_count=9, present_count=9)
            ]
            corr = DriverStatsCorrelator(session_start_mono_ns=10_000_000_000, clock_uncertainty_ms=4.5)
            summary = run_telemetry(
                adb,
                out_dir=out_dir,
                package="com.example.demo",
                duration_s=0.0,
                no_screenshot=True,
                driver_stats_correlator=corr,
                driver_stats_lines_fn=lambda: lines_q,
                package_metadata=pkg_meta,
                session_start_mono_ns=10_000_000_000,
                clock_uncertainty_ms=4.5,
                time_fn=clock.monotonic,
                wall_time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            self.assertTrue(summary["ok"])
            header = json.loads((out_dir / "header.json").read_text(encoding="utf-8"))
            self.assertEqual(header["clock_domain"], CLOCK_DOMAIN)
            self.assertEqual(header["clock_uncertainty_ms"], 4.5)
            self.assertEqual(header["package_metadata"]["variant"], "diagnostic")

            rows = [json.loads(ln) for ln in (out_dir / "timeline.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["driver_stats"]["status"], "available")
            self.assertEqual(rows[0]["driver_stats"]["streams"][0]["counters"]["submit_count"], 9)
            self.assertEqual(rows[0]["clock_uncertainty_ms"], 4.5)


if __name__ == "__main__":
    unittest.main()
