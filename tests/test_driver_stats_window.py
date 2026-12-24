"""Unit tests for windowed kick summaries and fail-closed stage overlap (synthetic data only)."""
from __future__ import annotations

import json
import unittest

from phonelab.driver_stats import (
    CLOCK_DOMAIN,
    DRIVER_STATS_MAX_BYTES,
    KICK_SUM_SEMANTICS,
    compute_stage_overlap,
    parse_driver_stats_line,
    summarize_kicks,
)
from tests.test_driver_stats import _make_payload

MS = 1_000_000
WINDOW = (0, 1_000 * MS)


def _kick(start_ns=10 * MS, dur_ns=2 * MS, **over):
    row = {
        "clock_domain": CLOCK_DOMAIN,
        "start_ns": start_ns,
        "end_ns": start_ns + dur_ns,
        "matched": True,
        "pass_id": "pass-a",
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


def _stage(name, start_ns, end_ns, **over):
    row = {
        "clock_domain": CLOCK_DOMAIN,
        "stage": name,
        "pass_id": f"pass-{name}",
        "start_ns": start_ns,
        "end_ns": end_ns,
        "stage_exclusive": True,
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


class WindowedSummaryTests(unittest.TestCase):
    def test_per_frame_normalization_includes_zero_kick_frames(self):
        frames = [i * 16 * MS for i in range(653)]
        kicks = [_kick(i * 32 * MS, 5_710_000) for i in range(327)]
        out = summarize_kicks(kicks, window_ns=(0, 653 * 16 * MS), frame_times_ns=frames)
        self.assertEqual(out["frame_count"], 653)
        self.assertEqual((out["kick_count"], out["matched_kick_count"]), (327, 327))
        self.assertEqual(out["kick_sum_ns"], 327 * 5_710_000)
        self.assertAlmostEqual(out["ms_per_frame"], 2.86, delta=0.005)
        self.assertAlmostEqual(out["kicks_per_frame"], 0.501, delta=0.0005)
        self.assertEqual(out["ms_per_kick"], 5.71)
        self.assertEqual(out["kick_sum_semantics"], KICK_SUM_SEMANTICS)
        self.assertEqual(out["attribution"], "ATTRIBUTED")

    def test_unmatched_kicks_are_reported_separately(self):
        kicks = [
            _kick(dur_ns=4 * MS),
            _kick(dur_ns=6 * MS),
            _kick(dur_ns=50 * MS, matched=False),
            _kick(dur_ns=7 * MS, matched=None),  # undeclared is not matched
            _kick(end_ns=None, matched=False),  # never completed: placed by its start
        ]
        out = summarize_kicks(kicks, window_ns=WINDOW, frame_times_ns=[MS, 2 * MS, 3 * MS, 4 * MS])
        self.assertEqual(out["kick_count"], 5)
        self.assertEqual((out["matched_kick_count"], out["unmatched_kick_count"]), (2, 3))
        self.assertEqual((out["kick_sum_ns"], out["unmatched_kick_sum_ns"]), (10 * MS, 57 * MS))
        self.assertEqual((out["ms_per_frame"], out["kicks_per_frame"]), (2.5, 0.5))

    def test_adjacent_windows_count_a_straddling_kick_and_boundary_frame_once(self):
        kicks = [_kick(90 * MS, 20 * MS), _kick(95 * MS, 5 * MS)]  # the second ends on the boundary
        frames = [50 * MS, 100 * MS, 100 * MS]
        first = summarize_kicks(kicks, window_ns=(0, 100 * MS), frame_times_ns=frames)
        second = summarize_kicks(kicks, window_ns=(100 * MS, 200 * MS), frame_times_ns=frames)
        self.assertEqual((first["kick_count"], second["kick_count"]), (0, 2))
        self.assertEqual((first["frame_count"], second["frame_count"]), (1, 1))

    def test_zero_frames_is_null_and_zero_kicks_is_zero(self):
        no_frames = summarize_kicks([_kick()], window_ns=WINDOW, frame_times_ns=[])
        self.assertEqual(no_frames["frame_count"], 0)
        self.assertIsNone(no_frames["ms_per_frame"])
        self.assertIsNone(no_frames["kicks_per_frame"])

        no_kicks = summarize_kicks([], window_ns=WINDOW, frame_times_ns=[MS, 2 * MS])
        self.assertEqual(no_kicks["frame_count"], 2)
        self.assertEqual((no_kicks["ms_per_frame"], no_kicks["kicks_per_frame"]), (0.0, 0.0))
        self.assertIsNone(no_kicks["ms_per_kick"])
        self.assertEqual(no_kicks["attribution"], "UNATTRIBUTED")

        for unknown in (None, [MS, "bad"]):
            out = summarize_kicks([], window_ns=WINDOW, frame_times_ns=unknown)
            self.assertIsNone(out["frame_count"])
            self.assertIsNone(out["ms_per_frame"])

    def test_unwindowed_summary_is_per_kick_only(self):
        kicks = [_kick(dur_ns=4 * MS), {"matched": True, "duration_ns": 6 * MS, "pass_id": 7}]
        out = summarize_kicks(kicks, frame_times_ns=[MS])
        self.assertEqual(out["normalization"], "per_kick")
        self.assertEqual((out["matched_kick_count"], out["ms_per_kick"]), (2, 5.0))
        for key in ("window_ns", "frame_count", "kicks_per_frame", "ms_per_frame"):
            self.assertIsNone(out[key], key)

    def test_unusable_matched_kick_voids_per_frame_values(self):
        bad = {
            "other clock": _kick(clock_domain="SYNTH_GPU_CLOCK"),
            "no clock": _kick(clock_domain=None),
            "no stamps": _kick(start_ns=5, end_ns=None),
            "reversed": _kick(start_ns=9 * MS, end_ns=5 * MS, duration_ns=MS),
            "completion only": _kick(start_ns=5, end_ns=9 * MS) | {"start_ns": None},
        }
        for label, kick in bad.items():
            with self.subTest(label):
                out = summarize_kicks([_kick(), kick], window_ns=WINDOW, frame_times_ns=[MS])
                self.assertEqual((out["matched_kick_count"], out["invalid_kick_count"]), (1, 1))
                self.assertIsNone(out["ms_per_frame"])
                self.assertIsNone(out["kicks_per_frame"])
        # An unplaceable unmatched kick cannot change the matched numerator.
        out = summarize_kicks([_kick(), {"matched": False}], window_ns=WINDOW, frame_times_ns=[MS])
        self.assertEqual((out["invalid_kick_count"], out["ms_per_frame"]), (1, 2.0))

    def test_invalid_window_raises(self):
        for window in ((5, 5), (6, 5), (-1, 5), (0, 1.5)):
            with self.subTest(window), self.assertRaises(ValueError):
                summarize_kicks([], window_ns=window)

    def test_endpoint_only_hash_is_unattributed_for_multi_draw_passes(self):
        for draws, expected in ((88, "UNATTRIBUTED"), (None, "UNATTRIBUTED"), (1, "ATTRIBUTED")):
            with self.subTest(draws):
                kick = _kick(pass_id=None, endpoint_hash="synth-hash", draw_count=draws)
                out = summarize_kicks([kick], window_ns=WINDOW, frame_times_ns=[MS])
                self.assertEqual(out["attribution"], expected)
                mixed = summarize_kicks([_kick(), kick], window_ns=WINDOW, frame_times_ns=[MS])
                self.assertEqual(mixed["attribution"], expected)


class StageOverlapTests(unittest.TestCase):
    def assertOverlap(self, first, second, status, fraction=None):
        want = {"overlap_status": status, "overlap_fraction": fraction}
        self.assertEqual(compute_stage_overlap(first, second), want)
        self.assertEqual(compute_stage_overlap(second, first), want)
        summary = summarize_kicks([], stage_pair=(first, second))
        self.assertEqual({k: summary[k] for k in want}, want)

    def test_valid_exclusive_stages(self):
        a = _stage("alpha", 0, 100)
        self.assertOverlap(a, _stage("beta", 150, 200), "VALID", 0.0)
        self.assertOverlap(a, _stage("beta", 100, 200), "VALID", 0.0)
        self.assertOverlap(a, _stage("beta", 50, 200), "VALID", 50 / 200)

    def test_zero_length_union_has_no_fraction(self):
        self.assertOverlap(_stage("alpha", 5, 5), _stage("beta", 5, 5), "VALID")

    def test_invalid_stage_semantics(self):
        child = _stage("beta", 20, 40)
        cases = {
            "inclusive parent": _stage("alpha", 0, 100, stage_exclusive=False),
            "undeclared legacy": _stage("alpha", 0, 10, stage_exclusive=None),
            "truthy is not a declaration": _stage("alpha", 0, 10, stage_exclusive=1),
            "same stage": _stage("beta", 0, 10),
            "no stage": _stage("alpha", 0, 10, stage=None),
            "endpoint-only multi-draw": _stage("alpha", 0, 10, pass_id=None, endpoint_hash="h", draw_count=88),
        }
        for label, row in cases.items():
            with self.subTest(label):
                self.assertOverlap(row, child, "STAGE_SEMANTICS_INVALID")
        self.assertEqual(summarize_kicks([])["overlap_status"], "STAGE_SEMANTICS_INVALID")

    def test_status_precedence(self):
        good = _stage("beta", 20, 40)
        no_start = _stage("alpha", None, 10, stage_exclusive=None)
        other_clock = dict(no_start, clock_domain="SYNTH_GPU_CLOCK")
        self.assertOverlap(other_clock, good, "CLOCK_UNRECONCILED")
        no_clock = _stage("alpha", 0, 10, clock_domain=None)
        self.assertOverlap(no_clock, dict(no_clock, stage="beta"), "CLOCK_UNRECONCILED")
        self.assertOverlap(no_start, good, "INSUFFICIENT_TIMESTAMPS")
        self.assertOverlap(_stage("alpha", 10, 0, stage_exclusive=None), good, "INSUFFICIENT_TIMESTAMPS")

    def test_driver_rows_with_or_without_stage_metadata_still_parse(self):
        legacy = json.loads(_make_payload(submit_count=5))
        extended = {**legacy, "stages": [_stage("alpha", 0, 10), _stage("beta", 20, 40)]}
        records = []
        for row in (legacy, extended):
            payload = json.dumps(row, separators=(",", ":"))
            self.assertLessEqual(len(payload), DRIVER_STATS_MAX_BYTES)
            rec, err = parse_driver_stats_line(payload)
            self.assertIsNone(err)
            assert rec is not None
            rec.pop("byte_len")
            records.append(rec)
        self.assertEqual(records[0], records[1])


if __name__ == "__main__":
    unittest.main()
