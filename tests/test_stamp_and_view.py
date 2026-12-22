"""Tests for deterministic contact-sheet stamping and the local telemetry HUD."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from phonelab.__main__ import main as cli_main
from phonelab.stamp import (
    STAMP_MANIFEST_SCHEMA,
    _HAS_PIL,
    encode_ppm,
    join_frame_to_timeline,
    stamp_frames_and_contact_sheet,
)
from phonelab.telemetry_view import TELEMETRY_VIEW_SCHEMA, create_telemetry_server


def _write_fixture_timeline(root: Path, *, with_driver_stats: bool = True, with_incident: bool = True) -> Path:
    header = {
        "record_type": "header",
        "schema": "phonelab.telemetry.v1",
        "clock_domain": "CLOCK_MONOTONIC",
        "session_start_mono_ns": 100_000_000_000,
        "clock_uncertainty_ms": 3.5,
        "package_metadata": {
            "variant": "diagnostic",
            "icd_sha256": "deadbeef" * 8,
            "toggle_expected": "on",
        },
    }
    (root / "header.json").write_text(json.dumps(header), encoding="utf-8")

    records = [
        {
            "schema": "phonelab.telemetry.v1",
            "timestamp": 1_734_739_200.0,
            "iso_time": "2026-12-20T00:00:00+00:00",
            "monotonic_s": 0.0,
            "measurement_epoch": 1,
            "package": "com.example.demo",
            "layer_status": "active",
            "presentation": {
                "status": "available",
                "present_fps": 60.0,
                "frame_time_p50_ms": 16.6,
                "frame_time_p95_ms": 17.2,
                "max_delta_ms": 18.0,
                "refresh_hz": 60.0,
                "ring_truncated": False,
            },
            "process": {"status": "available", "rss_kb": 512_000},
            "memory": {"status": "available", "mem_available_kb": 4_096_000},
            "thermals": {"status": "available", "thermal_status": 0, "max_soc_c": 41.2, "skin_c": 34.0, "battery_c": 31.0},
            "watchdog": {"armed": True, "paused": False, "no_present_s": 0.0, "never_presented_s": 0.0, "incident_emitted": False},
            "incidents_triggered": [],
        },
        {
            "schema": "phonelab.telemetry.v1",
            "timestamp": 1_734_739_201.0,
            "iso_time": "2026-12-20T00:00:01+00:00",
            "monotonic_s": 1.0,
            "measurement_epoch": 1,
            "package": "com.example.demo",
            "layer_status": "active",
            "presentation": {
                "status": "available",
                "present_fps": 58.5,
                "frame_time_p50_ms": 16.7,
                "frame_time_p95_ms": 19.4,
                "max_delta_ms": 22.1,
                "refresh_hz": 60.0,
                "ring_truncated": False,
            },
            "process": {"status": "available", "rss_kb": 524_288},
            "memory": {"status": "available", "mem_available_kb": 4_000_000},
            "thermals": {"status": "available", "thermal_status": 1, "max_soc_c": 43.8, "skin_c": 35.1, "battery_c": 31.5},
            "watchdog": {"armed": True, "paused": False, "no_present_s": 0.0, "never_presented_s": 0.0, "incident_emitted": False},
            "incidents_triggered": [],
        },
    ]
    if with_driver_stats:
        records[1]["driver_stats"] = {
            "status": "available",
            "streams": [
                {
                    "lineage": "1000:process:null",
                    "pid": 1000,
                    "reporter_scope": "process",
                    "device_id": None,
                    "counter_epoch": "ep-1",
                    "attach_mode": "epoch_start",
                    "status": "available",
                    "stale": False,
                    "seq": 2,
                    "sequence_gaps": 0,
                    "counters": {
                        "submit_count": 60,
                        "present_count": 59,
                        "compile_count": 3,
                        "fence_wait_count": 12,
                        "alloc_requested_bytes": 4_194_304,
                    },
                    "inflight": {"oldest_op_type": "fence_wait", "oldest_op_age_ms": 8.2},
                }
            ],
            "dropped": {"pre_session": 0, "retired_epoch": 0, "duplicate": 0, "out_of_order": 0, "sequence_gaps": 0},
        }
    else:
        records[1]["driver_stats"] = {"status": "unavailable", "reason": "absent", "streams": []}

    if with_incident:
        ep_dir = root / "incidents" / "ep-0001-20261220T000001Z"
        ep_dir.mkdir(parents=True, exist_ok=True)
        bpath = ep_dir / "bundle-15s.json"
        bpath.write_text(json.dumps({"heuristic_hint": "all_threads_idle", "heuristic_basis": ["idle"]}), encoding="utf-8")
        records[1]["incidents_triggered"].append(
            {
                "episode_id": "ep-0001-20261220T000001Z",
                "stage": "initial",
                "threshold_s": 15.0,
                "bundle_path": str(bpath),
            }
        )

    tl_path = root / "timeline.jsonl"
    tl_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return tl_path


def _make_synth_ppm_bytes(w: int = 320, h: int = 120, color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    return encode_ppm(w, h, bytes(color) * (w * h))


class StampTests(unittest.TestCase):
    def test_join_frame_prefers_monotonic_then_wall_then_unavailable(self):
        tl = [
            {"monotonic_s": 0.0, "timestamp": 100.0, "clock_uncertainty_ms": 2.0},
            {"monotonic_s": 1.0, "timestamp": 101.0, "clock_uncertainty_ms": 2.0},
        ]
        j_mono = join_frame_to_timeline({"mono_ns": 101_000_000_000}, tl, header={"session_start_mono_ns": 100_000_000_000})
        self.assertTrue(j_mono["matched"])
        self.assertEqual(j_mono["join_clock"], "CLOCK_MONOTONIC")
        self.assertEqual(j_mono["record"]["monotonic_s"], 1.0)

        j_wall = join_frame_to_timeline({"timestamp": 100.1}, tl)
        self.assertTrue(j_wall["matched"])
        self.assertEqual(j_wall["join_clock"], "wall")

        j_miss = join_frame_to_timeline({"monotonic_s": 50.0}, tl, max_delta_s=2.0)
        self.assertFalse(j_miss["matched"])
        self.assertIsNone(j_miss["record"])

    def test_ppm_byte_identical_restamping_and_sidecar_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_path = _write_fixture_timeline(root)
            frames = root / "frames"
            frames.mkdir()
            (frames / "f01.ppm").write_bytes(_make_synth_ppm_bytes(color=(30, 60, 90)))
            (frames / "f01.ppm.json").write_text(json.dumps({"frame_index": 1, "monotonic_s": 0.0}), encoding="utf-8")
            (frames / "f02.ppm").write_bytes(_make_synth_ppm_bytes(color=(90, 60, 30)))
            (frames / "f02.ppm.json").write_text(json.dumps({"frame_index": 2, "mono_ns": 101_000_000_000}), encoding="utf-8")

            out1 = root / "stamp1"
            out2 = root / "stamp2"
            res1 = stamp_frames_and_contact_sheet(
                timeline_path=tl_path, frames_dir=frames, out_dir=out1, cols=2, output_format="ppm"
            )
            res2 = stamp_frames_and_contact_sheet(
                timeline_path=tl_path, frames_dir=frames, out_dir=out2, cols=2, output_format="ppm"
            )
            self.assertEqual(res1["schema"], STAMP_MANIFEST_SCHEMA)
            self.assertEqual(res1["backend"], "stdlib-ppm")
            self.assertEqual(res1["clock_uncertainty_ms"], 3.5)
            self.assertEqual(res1["package_metadata"]["variant"], "diagnostic")

            # Byte-identical contact sheet and per-frame outputs across re-stamps
            self.assertEqual(
                (out1 / "contact-sheet.ppm").read_bytes(),
                (out2 / "contact-sheet.ppm").read_bytes(),
            )
            self.assertEqual(res1["contact_sheet_sha256"], res2["contact_sheet_sha256"])
            self.assertEqual(
                (out1 / "frames" / "f01.ppm").read_bytes(),
                (out2 / "frames" / "f01.ppm").read_bytes(),
            )
            self.assertEqual(
                (out1 / "frames" / "f02.ppm").read_bytes(),
                (out2 / "frames" / "f02.ppm").read_bytes(),
            )
            self.assertIn("ICD=DIAG:DEADBEEF", res1["frames"][0]["stamp_lines"][1])
            self.assertIn("DRV=OK", res1["frames"][1]["stamp_lines"][1])

            # Host-only CLI `telemetry stamp` runs with zero ADB resolution
            out3 = root / "stamp3"
            stdout = io.StringIO()
            with mock.patch("phonelab.__main__._resolve_adb", side_effect=AssertionError("must not touch ADB")), \
                 contextlib.redirect_stdout(stdout):
                rc = cli_main([
                    "telemetry", "stamp",
                    "--timeline", str(tl_path),
                    "--frames-dir", str(frames),
                    "--out", str(out3),
                    "--format", "ppm",
                    "--cols", "2",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            cli_res = json.loads(stdout.getvalue())
            self.assertEqual(cli_res["contact_sheet_sha256"], res1["contact_sheet_sha256"])

    def test_fault_marker_lands_on_frame_nearest_its_log_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_path = _write_fixture_timeline(root)
            rows = [json.loads(ln) for ln in tl_path.read_text(encoding="utf-8").splitlines()]
            # Observed by the second poll, but logged at t=0.1 s: it belongs to the first frame.
            rows[1]["fault_markers"] = [
                {"id": "synth_ring_hang", "monotonic_s": 0.1, "count": 1},
                {"id": "synth_ring_hang", "monotonic_s": 500.0, "count": 1},
            ]
            rows[1]["driver_stats"]["dropped"]["rejected_rows"] = 3
            tl_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            frames = root / "frames"
            frames.mkdir()
            for idx, sidecar in enumerate(({"mono_ns": 100_000_000_000}, {"timestamp": 1_734_739_201.0}), start=1):
                (frames / f"f{idx}.ppm").write_bytes(_make_synth_ppm_bytes())
                (frames / f"f{idx}.ppm.json").write_text(json.dumps({"frame_index": idx, **sidecar}), encoding="utf-8")
            res = stamp_frames_and_contact_sheet(
                timeline_path=tl_path, frames_dir=frames, out_dir=root / "out", output_format="ppm"
            )
        first, second = res["frames"]
        self.assertTrue(first["stamp_lines"][0].startswith("F1 FAULT=SYNTH_RING_HANG EP=1"))
        self.assertEqual(second["fault_markers"], [])
        self.assertNotIn("FAULT", second["stamp_lines"][0])
        self.assertIn("DRV=OK REJ=3", second["stamp_lines"][1])
        self.assertEqual([m["monotonic_s"] for m in res["unplaced_fault_markers"]], [500.0])

    @unittest.skipUnless(_HAS_PIL, "Pillow not installed")
    def test_png_byte_identical_restamping_with_pillow(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_path = _write_fixture_timeline(root)
            frames = root / "frames"
            frames.mkdir()
            for idx, col in enumerate(((20, 40, 80), (80, 40, 20)), start=1):
                im = Image.new("RGB", (320, 120), col)
                fpath = frames / f"frame_{idx:02d}.png"
                im.save(fpath, format="PNG")
                fpath.with_suffix(".png.json").write_text(
                    json.dumps({"frame_index": idx, "monotonic_s": float(idx - 1)}),
                    encoding="utf-8",
                )

            out1 = root / "out1"
            out2 = root / "out2"
            r1 = stamp_frames_and_contact_sheet(
                timeline_path=tl_path, frames_dir=frames, out_dir=out1, cols=2, output_format="png"
            )
            r2 = stamp_frames_and_contact_sheet(
                timeline_path=tl_path, frames_dir=frames, out_dir=out2, cols=2, output_format="png"
            )
            self.assertEqual(r1["backend"], "pillow")
            self.assertEqual(r1["contact_sheet_sha256"], r2["contact_sheet_sha256"])
            self.assertEqual(
                (out1 / "contact-sheet.png").read_bytes(),
                (out2 / "contact-sheet.png").read_bytes(),
            )


class TelemetryViewTests(unittest.TestCase):
    def test_web_hud_serves_html_health_and_api_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_path = _write_fixture_timeline(root, with_driver_stats=True, with_incident=True)
            httpd = create_telemetry_server(tl_path, host="127.0.0.1", port=0)
            host, port = httpd.server_address[0], httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://{host}:{port}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("Presentation Cadence", html)
                    self.assertIn("Thermals &amp; Memory", html)
                    self.assertIn("Stall Watchdog", html)
                    self.assertIn("FreePVRStats", html)

                with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])
                    self.assertEqual(health["records"], 2)

                with urllib.request.urlopen(f"http://{host}:{port}/api/timeline", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["schema"], TELEMETRY_VIEW_SCHEMA)
                    self.assertEqual(data["count"], 2)
                    self.assertEqual(data["summary"]["driver_stats_status"], "available")
                    self.assertEqual(data["summary"]["incidents_count"], 1)
                    self.assertEqual(data["incidents"][0]["heuristic_hint"], "all_threads_idle")

                # Incremental ?since= polling works for live tail
                with urllib.request.urlopen(f"http://{host}:{port}/api/timeline?since=1", timeout=5) as resp:
                    data_since = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data_since["count"], 2)
                    self.assertEqual(len(data_since["records"]), 1)
                    self.assertEqual(data_since["records"][0]["monotonic_s"], 1.0)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)

    def test_web_hud_cli_host_only_missing_file_returns_2(self):
        stdout = io.StringIO()
        with mock.patch("phonelab.__main__._resolve_adb", side_effect=AssertionError("must not touch ADB")), \
             contextlib.redirect_stdout(stdout):
            rc = cli_main(["telemetry", "view", "/nonexistent/timeline.jsonl", "--port", "0", "--json"])
        self.assertEqual(rc, 2)
        self.assertFalse(json.loads(stdout.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
