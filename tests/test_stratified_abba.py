"""Unit tests for D10: opt-in stratified ABBA/BAAB comparison policy, block bootstrap, and sentinel gates."""
from __future__ import annotations

import json
import math
import unittest
from typing import Any
from unittest import mock

from phonelab import evidence
from phonelab.evidence import STRATIFIED_COMPARISON_SCHEMA, ComparisonPolicy, evaluate_comparison
from phonelab.receipts import BENCH_COMPARISON_SCHEMA, evaluate_abba_blocks

METRIC = "duration_s"


def _policy(**overrides: Any) -> ComparisonPolicy:
    fields: dict[str, Any] = {
        "policy_version": "test-profile-1",
        "min_blocks": 12,
        "min_pairs": 24,
        "strata_keys": ("regime", "cooling_state"),
        "bootstrap_seed": 7,
        "bootstrap_iters": 200,
        "ci_level": 0.95,
        "metric_direction": "lower_is_better",
        "sentinel_bounds": {},
    }
    fields.update(overrides)
    return ComparisonPolicy(**fields)


def _block(
    index: int,
    *,
    a: float = 100.0,
    b: float = 90.0,
    regime: str | None = "idle",
    cooling: str | None = "cold",
    sentinels: dict[str, tuple[float, float]] | None = None,
) -> dict[str, Any]:
    pattern = "ABBA" if index % 2 == 0 else "BAAB"
    slots = []
    for slot_index, variant in enumerate(pattern):
        metrics = {METRIC: a if variant == "A" else b}
        for name, (base, cand) in (sentinels or {}).items():
            metrics[name] = base if variant == "A" else cand
        slots.append({"slot_index": slot_index, "variant": variant, "metrics": metrics})
    block: dict[str, Any] = {"block_index": index, "pattern": pattern, "slots": slots}
    if regime is not None:
        block["regime"] = regime
    if cooling is not None:
        block["cooling_state"] = cooling
    return block


def _blocks(count: int, **kwargs: Any) -> list[dict[str, Any]]:
    return [_block(idx, **kwargs) for idx in range(count)]


def _varied_blocks(count: int = 12) -> list[dict[str, Any]]:
    return [_block(idx, a=100.0, b=85.0 + (idx * 7) % 11) for idx in range(count)]


def _reasons(report: dict[str, Any]) -> set[str]:
    return {item["reason"] for item in report["exclusions"]}


class LegacyDefaultTests(unittest.TestCase):
    def test_no_policy_is_the_existing_evaluator(self) -> None:
        for count in (1, 2, 3):
            blocks = _blocks(count)
            self.assertEqual(
                evaluate_comparison(blocks, metric=METRIC), evaluate_abba_blocks(blocks, metric=METRIC)
            )

    def test_two_block_guard_is_unchanged(self) -> None:
        one = evaluate_comparison(_blocks(1), metric=METRIC)
        two = evaluate_comparison(_blocks(2), metric=METRIC)
        self.assertEqual(one["schema"], BENCH_COMPARISON_SCHEMA)
        self.assertEqual(one["status"], "insufficient_data")
        self.assertIsNone(one["summary"])
        self.assertEqual(two["status"], "ok")
        self.assertEqual(two["summary"]["mean_delta_b_minus_a"], -10.0)


class PolicyValidationTests(unittest.TestCase):
    def test_every_field_is_required(self) -> None:
        with self.assertRaises(TypeError):
            ComparisonPolicy()  # type: ignore[call-arg]

    def test_invalid_fields_are_rejected(self) -> None:
        bad: list[dict[str, Any]] = [
            {"policy_version": " "},
            {"min_blocks": 1},
            {"min_blocks": True},
            {"min_pairs": 0},
            {"strata_keys": ()},
            {"strata_keys": "regime"},
            {"strata_keys": ("regime", "regime")},
            {"bootstrap_seed": 1.5},
            {"bootstrap_iters": 0},
            {"bootstrap_iters": 39},  # under one resample per 2.5% tail
            {"ci_level": 1.0},
            {"ci_level": math.nan},
            {"metric_direction": "down"},
            {"sentinel_bounds": {"s": math.nan}},
            {"sentinel_bounds": {"s": math.inf}},
            {"sentinel_bounds": {"s": None}},
            {"sentinel_bounds": ["s"]},
        ]
        for overrides in bad:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                _policy(**overrides)

    def test_bounds_are_frozen_against_later_edits(self) -> None:
        bounds = {"s": 0.01}
        policy = _policy(sentinel_bounds=bounds)
        bounds["s"] = 9.0
        self.assertEqual(policy.sentinel_bounds["s"], 0.01)
        with self.assertRaises(TypeError):
            policy.sentinel_bounds["s"] = 9.0  # type: ignore[index]


class PairConstructionTests(unittest.TestCase):
    def test_twelve_blocks_yield_24_pairs_without_slot_reuse(self) -> None:
        report = evaluate_comparison(_blocks(12), metric=METRIC, policy=_policy())
        self.assertEqual(report["schema"], STRATIFIED_COMPARISON_SCHEMA)
        self.assertEqual(report["status"], "ok")
        (stratum,) = report["strata"]
        self.assertEqual(stratum["eligible_block_count"], 12)
        self.assertEqual(stratum["pair_count"], 24)
        used = [
            (pair["block_index"], pair[side])
            for pair in stratum["pairs"]
            for side in ("baseline_slot", "candidate_slot")
        ]
        self.assertEqual(len(used), 48)
        self.assertEqual(len(set(used)), 48)
        self.assertEqual(report["winner"], "candidate")

    def test_pairs_are_adjacent_and_consistently_oriented(self) -> None:
        report = evaluate_comparison(_blocks(12), metric=METRIC, policy=_policy())
        pairs = report["strata"][0]["pairs"]
        abba = [(p["baseline_slot"], p["candidate_slot"]) for p in pairs if p["block_index"] == 0]
        baab = [(p["baseline_slot"], p["candidate_slot"]) for p in pairs if p["block_index"] == 1]
        self.assertEqual(abba, [(0, 1), (3, 2)])
        self.assertEqual(baab, [(1, 0), (2, 3)])
        self.assertEqual({p["delta"] for p in pairs}, {-10.0})
        self.assertEqual({p["relative_effect"] for p in pairs}, {-0.1})

    def test_eleven_blocks_are_insufficient(self) -> None:
        report = evaluate_comparison(_blocks(11), metric=METRIC, policy=_policy())
        self.assertEqual(report["status"], "insufficient_data")
        self.assertFalse(report["confidence_available"])
        self.assertIsNone(report["winner"])
        (stratum,) = report["strata"]
        self.assertEqual(stratum["pair_count"], 22)
        self.assertIsNone(stratum["summary"])
        self.assertEqual(
            stratum["shortfalls"],
            [
                {"reason": "insufficient_blocks", "required": 12, "actual": 11},
                {"reason": "insufficient_pairs", "required": 24, "actual": 22},
            ],
        )

    def test_min_pairs_is_enforced_on_its_own(self) -> None:
        report = evaluate_comparison(_blocks(11), metric=METRIC, policy=_policy(min_blocks=2))
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual([s["reason"] for s in report["strata"][0]["shortfalls"]], ["insufficient_pairs"])

    def test_repeated_block_is_counted_once(self) -> None:
        report = evaluate_comparison([_block(0)] * 12, metric=METRIC, policy=_policy())
        self.assertEqual(report["strata"][0]["pair_count"], 2)
        self.assertEqual(_reasons(report), {"duplicate_block_index"})

    def test_broken_blocks_are_excluded_whole_with_reasons(self) -> None:
        blocks = _blocks(17)
        blocks[12]["slots"].pop()
        blocks[13]["pattern"] = "ABAB"
        blocks[14]["slots"][0]["variant"] = "B"
        blocks[15]["slots"][2]["metrics"][METRIC] = math.nan
        blocks[16]["slots"][0]["metrics"][METRIC] = 0.0
        blocks.append({**_block(17), "block_index": None})
        blocks.append(_block(18))
        blocks[-1]["slots"].reverse()
        report = evaluate_comparison(blocks, metric=METRIC, policy=_policy())
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["strata"][0]["eligible_block_count"], 12)
        self.assertEqual(report["strata"][0]["observed_block_count"], 19)
        self.assertEqual(
            _reasons(report),
            {
                "incomplete_block:3_of_4_slots",
                "invalid_pattern:ABAB",
                "variant_pattern_mismatch",
                f"missing_metric:{METRIC}",
                "incomplete_block",
                f"undefined_relative_effect:{METRIC}",
                "missing_block_index",
                "slot_order_mismatch",
            },
        )
        self.assertEqual(len(report["raw_samples"]), 19 * 4 - 1)

    def test_slot_gates_match_the_default_evaluator(self) -> None:
        blocks = _blocks(12)
        for block in blocks:
            for slot in block["slots"]:
                slot["gate_checks"] = {"cooled": True}
        blocks[3]["slots"][1]["gate_checks"] = {"cooled": False}
        report = evaluate_comparison(
            blocks, metric=METRIC, policy=_policy(), gate_spec={"required_checks": ["cooled"]}
        )
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual(_reasons(report), {"gate_failed:cooled", "incomplete_block"})


class StratificationTests(unittest.TestCase):
    def _assert_split(self, blocks: list[dict[str, Any]], expected: dict[tuple[str, str], int]) -> dict[str, Any]:
        report = evaluate_comparison(blocks, metric=METRIC, policy=_policy())
        counts = {
            (s["strata"]["regime"], s["strata"]["cooling_state"]): s["pair_count"] for s in report["strata"]
        }
        self.assertEqual(counts, expected)
        return report

    def test_mixed_regimes_never_pool(self) -> None:
        blocks = [_block(idx, regime="idle" if idx < 6 else "moving") for idx in range(12)]
        report = self._assert_split(blocks, {("idle", "cold"): 12, ("moving", "cold"): 12})
        self.assertEqual(report["status"], "insufficient_data")
        self.assertIsNone(report["winner"])
        for stratum in report["strata"]:
            self.assertEqual(stratum["shortfalls"][0], {"reason": "insufficient_blocks", "required": 12, "actual": 6})

    def test_mixed_cooling_states_never_pool(self) -> None:
        blocks = [_block(idx, cooling="cold" if idx < 6 else "warm") for idx in range(12)]
        report = self._assert_split(blocks, {("idle", "cold"): 12, ("idle", "warm"): 12})
        self.assertEqual(report["status"], "insufficient_data")

    def test_one_short_stratum_withholds_every_winner(self) -> None:
        blocks = _blocks(12) + _blocks(11, regime="moving")
        report = self._assert_split(blocks, {("idle", "cold"): 24, ("moving", "cold"): 22})
        idle, moving = report["strata"]
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual((idle["status"], moving["status"]), ("ok", "insufficient_data"))
        self.assertIsNotNone(idle["summary"])
        self.assertIsNone(idle["winner"])
        self.assertIsNone(report["winner"])

    def test_disagreeing_strata_have_no_overall_winner(self) -> None:
        blocks = _blocks(12) + _blocks(12, regime="moving", b=120.0)
        report = self._assert_split(blocks, {("idle", "cold"): 24, ("moving", "cold"): 24})
        self.assertEqual(report["status"], "ok")
        self.assertEqual([s["winner"] for s in report["strata"]], ["candidate", "baseline"])
        self.assertIsNone(report["winner"])

    def test_missing_or_conflicting_labels_are_excluded(self) -> None:
        blocks = _blocks(12) + [_block(12, regime=None), _block(13)]
        blocks[13]["slots"][2]["regime"] = "moving"
        report = self._assert_split(blocks, {("idle", "cold"): 24})
        self.assertEqual(_reasons(report), {"missing_stratum:regime", "stratum_mismatch:regime"})

    def test_labels_may_live_on_slots(self) -> None:
        blocks = _blocks(12, regime=None)
        for block in blocks:
            for slot in block["slots"]:
                slot["regime"] = "sustained"
        self.assertEqual(self._assert_split(blocks, {("sustained", "cold"): 24})["status"], "ok")

    def test_omitting_a_key_does_not_pool_it_silently(self) -> None:
        blocks = [_block(idx, cooling="cold" if idx < 6 else "warm") for idx in range(12)]
        report = evaluate_comparison(blocks, metric=METRIC, policy=_policy(strata_keys=("regime",)))
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual(
            [s["reason"] for s in report["strata"][0]["shortfalls"]], ["undeclared_stratum_mix:cooling_state"]
        )

    def test_no_blocks_is_insufficient(self) -> None:
        report = evaluate_comparison([], metric=METRIC, policy=_policy(sentinel_bounds={"s": 0.01}))
        self.assertEqual(report["status"], "insufficient_data")
        self.assertFalse(report["sentinel_gate"]["passed"])


class BootstrapTests(unittest.TestCase):
    def test_same_seed_is_identical_and_ignores_block_order(self) -> None:
        blocks = _varied_blocks()
        first = evaluate_comparison(blocks, metric=METRIC, policy=_policy())
        self.assertEqual(first, evaluate_comparison(blocks, metric=METRIC, policy=_policy()))
        shuffled = evaluate_comparison(blocks[::-1], metric=METRIC, policy=_policy())
        self.assertEqual(first["strata"], shuffled["strata"])
        json.dumps(first, allow_nan=False)

    def test_seed_reaches_the_resampler(self) -> None:
        cis = set()
        for seed in range(8):
            report = evaluate_comparison(
                _varied_blocks(), metric=METRIC, policy=_policy(bootstrap_seed=seed, bootstrap_iters=40)
            )
            summary = report["strata"][0]["summary"]
            cis.add((summary["ci_lower"], summary["ci_upper"]))
        self.assertGreater(len(cis), 1)

    def test_whole_blocks_are_resampled(self) -> None:
        # Pairs within a block cancel out, so every whole-block resample has a median of exactly 0.
        summary = evidence._bootstrap_summary([(-0.5, 0.5)] * 12, _policy())
        assert summary is not None
        self.assertEqual((summary["ci_lower"], summary["ci_upper"]), (0.0, 0.0))

    def test_summary_statistics(self) -> None:
        blocks = [_block(idx, a=100.0, b=100.0 + idx - 4) for idx in range(12)]
        summary = evaluate_comparison(blocks, metric=METRIC, policy=_policy())["strata"][0]["summary"]
        self.assertAlmostEqual(summary["median"], 0.015)
        self.assertAlmostEqual(summary["mean"], 0.015)
        self.assertAlmostEqual(summary["p95"], 0.0685)  # position 21.85 of 0..23, between 0.06 and 0.07
        self.assertEqual(summary["win_count"], 8)
        self.assertEqual(summary["pair_count"], 24)
        self.assertLessEqual(summary["ci_lower"], summary["median"])
        self.assertGreaterEqual(summary["ci_upper"], summary["median"])

    def test_direction_controls_winner_and_win_count(self) -> None:
        higher = _policy(metric_direction="higher_is_better")
        slower = evaluate_comparison(_blocks(12), metric=METRIC, policy=higher)
        faster = evaluate_comparison(_blocks(12, b=110.0), metric=METRIC, policy=higher)
        self.assertEqual(slower["winner"], "baseline")
        self.assertEqual(slower["strata"][0]["summary"]["win_count"], 0)
        self.assertEqual(faster["winner"], "candidate")
        self.assertEqual(faster["strata"][0]["summary"]["win_count"], 24)

    def test_interval_touching_zero_has_no_winner(self) -> None:
        report = evaluate_comparison(_blocks(12, b=100.0), metric=METRIC, policy=_policy())
        self.assertEqual(report["status"], "ok")
        self.assertIsNone(report["winner"])


class SentinelGateTests(unittest.TestCase):
    def _run(self, candidate: float, bound: float, baseline: float = 100.0) -> dict[str, Any]:
        return evaluate_comparison(
            _blocks(12, sentinels={"sensitive": (baseline, candidate)}),
            metric=METRIC,
            policy=_policy(sentinel_bounds={"sensitive": bound}),
        )

    def _assert_fails(self, report: dict[str, Any], reason: str) -> None:
        gate = report["sentinel_gate"]
        self.assertEqual(gate["status"], "fail")
        self.assertFalse(gate["passed"])
        self.assertEqual({item["reason"] for item in gate["failures"]}, {reason})
        self.assertIsNone(report["winner"])

    def test_strictly_below_bound_passes(self) -> None:
        report = self._run(100.5, 0.01)
        self.assertTrue(report["sentinel_gate"]["passed"])
        self.assertEqual(report["winner"], "candidate")

    def test_upper_endpoint_equal_to_bound_fails(self) -> None:
        # `100.5 / 100 - 1` rounds below 0.005, so a naive ratio would pass the last case.
        for candidate, bound in ((125.0, 0.25), (101.0, 0.01), (102.0, 0.02), (100.5, 0.005)):
            with self.subTest(bound=bound):
                report = self._run(candidate, bound)
                upper = report["strata"][0]["sentinels"]["sensitive"]["summary"]["ci_upper"]
                self.assertEqual(upper, bound)
                self._assert_fails(report, "ci_upper_not_below_bound")

    def test_above_bound_fails(self) -> None:
        self._assert_fails(self._run(103.0, 0.02), "ci_upper_not_below_bound")

    def test_missing_sentinel_fails(self) -> None:
        report = evaluate_comparison(
            _blocks(12, sentinels={"sensitive": (100.0, 100.0)}),
            metric=METRIC,
            policy=_policy(sentinel_bounds={"sensitive": 0.01, "unrelated": 0.02}),
        )
        self._assert_fails(report, "missing_sentinel")
        self.assertEqual(report["sentinel_gate"]["failures"][0]["sentinel"], "unrelated")

    def test_partially_missing_sentinel_fails(self) -> None:
        blocks = _blocks(12, sentinels={"sensitive": (100.0, 100.0)})
        del blocks[5]["slots"][1]["metrics"]["sensitive"]
        report = evaluate_comparison(blocks, metric=METRIC, policy=_policy(sentinel_bounds={"sensitive": 0.01}))
        self._assert_fails(report, "incomplete_sentinel")

    def test_undefined_values_fail(self) -> None:
        for baseline, candidate in (
            (100.0, math.nan),
            (100.0, -math.inf),
            (math.inf, 100.0),
            (0.0, 0.0),
            (100.0, -1.0),
            (1e-300, 1e300),
        ):
            with self.subTest(baseline=baseline, candidate=candidate):
                self._assert_fails(self._run(candidate, 0.01, baseline), "undefined_ci")

    def test_non_finite_interval_endpoint_fails(self) -> None:
        blocks = _blocks(12, sentinels={"sensitive": (100.0, 100.0)})
        slot_lists = [block["slots"] for block in blocks]
        for bad in (math.nan, math.inf, -math.inf):
            with self.subTest(bad=bad), mock.patch.object(evidence, "_percentile", return_value=bad):
                result = evidence._evaluate_sentinel("sensitive", 0.01, slot_lists, _policy())
                self.assertFalse(result["passed"])
                self.assertEqual(result["reason"], "undefined_ci")

    def test_failure_in_one_stratum_fails_the_gate(self) -> None:
        blocks = _blocks(12, sentinels={"sensitive": (100.0, 100.0)})
        blocks += _blocks(12, regime="moving", sentinels={"sensitive": (100.0, 110.0)})
        report = evaluate_comparison(blocks, metric=METRIC, policy=_policy(sentinel_bounds={"sensitive": 0.01}))
        self._assert_fails(report, "ci_upper_not_below_bound")
        self.assertEqual(report["sentinel_gate"]["failures"][0]["strata"]["regime"], "moving")

    def test_insufficient_data_never_passes(self) -> None:
        report = evaluate_comparison(
            _blocks(11, sentinels={"sensitive": (100.0, 90.0)}),
            metric=METRIC,
            policy=_policy(sentinel_bounds={"sensitive": 0.01}),
        )
        self.assertEqual(report["sentinel_gate"]["status"], "insufficient_data")
        self.assertFalse(report["sentinel_gate"]["passed"])

    def test_no_declared_sentinels_is_not_a_pass(self) -> None:
        gate = evaluate_comparison(_blocks(12), metric=METRIC, policy=_policy())["sentinel_gate"]
        self.assertEqual(gate, {"status": "not_declared", "passed": False, "failures": []})


if __name__ == "__main__":
    unittest.main()
