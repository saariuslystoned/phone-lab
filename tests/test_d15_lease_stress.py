"""D15: Randomized lease stress test (>= 1,000 attempts across 8-16 workers and >= 3 virtual devices)."""
from __future__ import annotations

import json
import os
import random
import tempfile
import threading
import time
import unittest
from pathlib import Path

from phonelab.lock import (
    LockError,
    _mutex,
    _paths_for,
    _write_json_atomic,
    acquire_lock,
    lock_status,
    reconcile_lock,
    release_lock,
    renew_lock,
    run_under_lock,
)

WORKER_COUNT = 12
ATTEMPTS_PER_WORKER = 100
TOTAL_ATTEMPTS = WORKER_COUNT * ATTEMPTS_PER_WORKER
DEVICE_COUNT = 4


class _InvariantTracker:
    """Thread-safe observer verifying zero overlaps, wrong-device, unauthorized release, or unsafe takeover."""

    def __init__(self, devices: tuple[str, ...]) -> None:
        self._mu = threading.Lock()
        self.active_owner: dict[str, tuple[str, int] | None] = {d: None for d in devices}
        self.max_generation: dict[str, int] = {d: 0 for d in devices}
        self.seen_generations: dict[str, set[int]] = {d: set() for d in devices}
        self.quarantined_expected: set[str] = set()
        self.overlap_violations: list[str] = []
        self.generation_violations: list[str] = []
        self.wrong_device_violations: list[str] = []
        self.unauthorized_release_violations: list[str] = []
        self.unsafe_takeover_violations: list[str] = []
        self.attempts = 0
        self.op_counts: dict[str, int] = {
            "acquire_release": 0,
            "lock_run": 0,
            "invalid_cred": 0,
            "stale_quarantine_reconcile": 0,
            "bounded_wait_cancel": 0,
            "cross_device_isolation": 0,
        }

    def record_attempt(self, kind: str) -> None:
        with self._mu:
            self.attempts += 1
            self.op_counts[kind] = self.op_counts.get(kind, 0) + 1

    def record_unique_generation(self, device: str, generation: int) -> None:
        with self._mu:
            if generation <= 0:
                self.generation_violations.append(f"device={device} invalid generation={generation}")
            elif generation in self.seen_generations[device]:
                self.generation_violations.append(f"device={device} reused generation={generation}")
            else:
                self.seen_generations[device].add(generation)
                if generation > self.max_generation[device]:
                    self.max_generation[device] = generation

    def enter_owner(self, device: str, owner: str, generation: int) -> None:
        with self._mu:
            if device in self.quarantined_expected:
                self.unsafe_takeover_violations.append(
                    f"device={device} acquired by {owner} gen={generation} while quarantined"
                )
            cur = self.active_owner[device]
            if cur is not None:
                self.overlap_violations.append(
                    f"device={device} overlap: active={cur} incoming=({owner}, {generation})"
                )
            if generation <= 0 or generation in self.seen_generations[device]:
                self.generation_violations.append(
                    f"device={device} reused/invalid generation={generation}"
                )
            else:
                self.seen_generations[device].add(generation)
                if generation > self.max_generation[device]:
                    self.max_generation[device] = generation
            self.active_owner[device] = (owner, generation)

    def exit_owner(self, device: str, owner: str, generation: int) -> None:
        with self._mu:
            cur = self.active_owner[device]
            if cur == (owner, generation):
                self.active_owner[device] = None

    def mark_quarantined(self, device: str) -> None:
        with self._mu:
            self.quarantined_expected.add(device)

    def clear_quarantined(self, device: str) -> None:
        with self._mu:
            self.quarantined_expected.discard(device)

    def add_wrong_device(self, msg: str) -> None:
        with self._mu:
            self.wrong_device_violations.append(msg)

    def add_unauthorized_release(self, msg: str) -> None:
        with self._mu:
            self.unauthorized_release_violations.append(msg)

    def add_unsafe_takeover(self, msg: str) -> None:
        with self._mu:
            self.unsafe_takeover_violations.append(msg)

    def get_active_target(self, rng: random.Random) -> tuple[str, tuple[str, int]] | None:
        with self._mu:
            candidates = [(d, info) for d, info in self.active_owner.items() if info is not None]
            if not candidates:
                return None
            return rng.choice(candidates)


class D15RandomizedLeaseStressTests(unittest.TestCase):
    def test_randomized_lease_stress_1200_attempts(self) -> None:
        self.assertGreaterEqual(TOTAL_ATTEMPTS, 1000)
        self.assertGreaterEqual(WORKER_COUNT, 8)
        self.assertLessEqual(WORKER_COUNT, 16)
        self.assertGreaterEqual(DEVICE_COUNT, 3)

        devices = tuple(f"stress-dev-{i}" for i in range(DEVICE_COUNT))
        tracker = _InvariantTracker(devices)
        worker_errors: list[str] = []
        err_lock = threading.Lock()
        # Per-device coordinator lock ONLY for stale-death injection + reconcile sequencing
        # so one worker doesn't reconcile right before another asserts quarantine;
        # normal acquire/renew/release/run paths contend freely without this lock.
        stale_guards = {d: threading.Lock() for d in devices}
        start_time = time.monotonic()

        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            marker_dir = Path(tmp) / "markers"
            marker_dir.mkdir(parents=True, exist_ok=True)
            pool_cfg = Path(tmp) / "pool.json"
            pool_cfg.write_text(
                json.dumps(
                    {
                        "host": "stress-host",
                        "devices": [
                            {
                                "alias": dev,
                                "lock_key": dev,
                                "role": "lab",
                                "serial": f"SYNTH_STRESS_{idx:02d}",
                                "model": f"Synth Lab {idx}",
                            }
                            for idx, dev in enumerate(devices)
                        ],
                    }
                ),
                encoding="utf-8",
            )

            def _record_error(msg: str) -> None:
                with err_lock:
                    worker_errors.append(msg)

            def _worker(wid: int) -> None:
                rng = random.Random(20261221 + wid * 997)
                for step in range(ATTEMPTS_PER_WORKER):
                    owner = f"worker-{wid:02d}-s{step:03d}"
                    dev = rng.choice(devices)
                    roll = rng.random()

                    try:
                        if roll < 0.36:
                            # 1. acquire -> optional renew -> brief hold -> release
                            tracker.record_attempt("acquire_release")
                            try:
                                info = acquire_lock(
                                    dev,
                                    owner=owner,
                                    ttl_s=30.0,
                                    lock_dir=lock_dir,
                                    pid=os.getpid(),
                                    command="stress-acquire",
                                    require_credentials=True,
                                    pool_config=pool_cfg,
                                )
                            except LockError as exc:
                                if exc.reason not in ("locked", "quarantined", "busy"):
                                    _record_error(f"w{wid} acquire unexpected reason={exc.reason}: {exc}")
                                continue

                            gen = int(info["generation"])
                            tok = str(info["lease_token"])
                            if info["device"] != dev:
                                tracker.add_wrong_device(f"acquire returned {info['device']} != {dev}")
                            tracker.enter_owner(dev, owner, gen)
                            try:
                                if rng.random() < 0.55:
                                    ren = renew_lock(
                                        dev,
                                        owner=owner,
                                        ttl_s=30.0,
                                        lock_dir=lock_dir,
                                        token=tok,
                                        generation=gen,
                                    )
                                    if ren["device"] != dev or int(ren["generation"]) != gen:
                                        tracker.add_wrong_device(f"renew mismatch dev={ren['device']} gen={ren['generation']}")
                                if rng.random() < 0.25:
                                    time.sleep(0.002)
                            finally:
                                tracker.exit_owner(dev, owner, gen)
                                rel = release_lock(
                                    dev,
                                    owner=owner,
                                    lock_dir=lock_dir,
                                    token=tok,
                                    generation=gen,
                                )
                                if not rel.get("released"):
                                    _record_error(f"w{wid} valid release failed on {dev} gen={gen}: {rel}")

                        elif roll < 0.56:
                            # 2. invalid token / wrong-generation / wrong-owner release & renew attempts
                            tracker.record_attempt("invalid_cred")
                            target = tracker.get_active_target(rng)
                            if target is None:
                                # Still test release with bogus credentials on free device
                                try:
                                    res = release_lock(
                                        dev,
                                        owner="intruder",
                                        lock_dir=lock_dir,
                                        token="0" * 64,
                                        generation=1,
                                    )
                                    if res.get("released"):
                                        tracker.add_unauthorized_release(
                                            f"bogus release reported released=True on {dev}"
                                        )
                                except LockError:
                                    pass
                                continue

                            t_dev, (t_owner, t_gen) = target
                            bad_tok = "f" * 64
                            bad_gen = max(1, t_gen - 1) if rng.random() < 0.5 else t_gen + 50
                            try:
                                if rng.random() < 0.65:
                                    res = release_lock(
                                        t_dev,
                                        owner=f"bad-{owner}",
                                        lock_dir=lock_dir,
                                        token=bad_tok,
                                        generation=bad_gen,
                                    )
                                    if res.get("released"):
                                        tracker.add_unauthorized_release(
                                            f"released live lease {t_dev} owned by {t_owner} gen={t_gen} with bad creds"
                                        )
                                else:
                                    renew_lock(
                                        t_dev,
                                        owner=f"bad-{owner}",
                                        ttl_s=60.0,
                                        lock_dir=lock_dir,
                                        token=bad_tok,
                                        generation=bad_gen,
                                    )
                                    tracker.add_unauthorized_release(
                                        f"renewed live lease {t_dev} owned by {t_owner} gen={t_gen} with bad creds"
                                    )
                            except LockError:
                                pass

                        elif roll < 0.72:
                            # 3. bounded-wait contention & cancellation under run_under_lock
                            tracker.record_attempt("bounded_wait_cancel")
                            cancel_evt = threading.Event()
                            if rng.random() < 0.45:
                                cancel_evt.set()
                            marker = marker_dir / f"cancel-{wid}-{step}.txt"
                            try:
                                res = run_under_lock(
                                    dev,
                                    ["/bin/sh", "-c", 'printf "%s" "$PHONELAB_LEASE_DEVICE" > "$1"', "_", str(marker)],
                                    owner=owner,
                                    lock_dir=lock_dir,
                                    ttl_s=15.0,
                                    wait_timeout_s=0.02,
                                    cancel_event=cancel_evt,
                                    install_signal_handlers=False,
                                    require_lab_role=False,
                                    pool_config=pool_cfg,
                                )
                            except LockError as exc:
                                if exc.reason not in ("timeout", "cancelled", "quarantined", "locked", "busy"):
                                    _record_error(f"w{wid} cancel/wait unexpected reason={exc.reason}: {exc}")
                                continue
                            if marker.exists():
                                got_dev = marker.read_text(encoding="utf-8")
                                if got_dev != dev:
                                    tracker.add_wrong_device(f"cancel run wrote {got_dev} != {dev}")
                            if res.get("device") != dev:
                                tracker.add_wrong_device(f"cancel run result device {res.get('device')} != {dev}")

                        elif roll < 0.80:
                            # 4. real `lock run` subprocess execution verifying atomic exclusion + env device + gen
                            tracker.record_attempt("lock_run")
                            marker = marker_dir / f"run-{wid}-{step}.txt"
                            excl_dir = marker_dir / f"excl-{dev}"
                            try:
                                res = run_under_lock(
                                    dev,
                                    [
                                        "/bin/sh",
                                        "-c",
                                        'mkdir "$2" && printf "%s:%s" "$PHONELAB_LEASE_DEVICE" "$PHONELAB_LEASE_GENERATION" > "$1" && rmdir "$2"',
                                        "_",
                                        str(marker),
                                        str(excl_dir),
                                    ],
                                    owner=owner,
                                    lock_dir=lock_dir,
                                    ttl_s=15.0,
                                    wait_timeout_s=0.05,
                                    install_signal_handlers=False,
                                    require_lab_role=False,
                                    pool_config=pool_cfg,
                                )
                            except LockError as exc:
                                if exc.reason not in ("timeout", "cancelled", "quarantined", "locked", "busy"):
                                    _record_error(f"w{wid} lock run unexpected reason={exc.reason}: {exc}")
                                continue
                            if not res.get("ok") or not res.get("quiesced"):
                                _record_error(f"w{wid} lock run did not complete cleanly: {res}")
                                continue
                            if not marker.exists():
                                _record_error(f"w{wid} lock run missing marker file on {dev}")
                                continue
                            got_dev, _, got_gen = marker.read_text(encoding="utf-8").partition(":")
                            if got_dev != dev:
                                tracker.add_wrong_device(f"lock run env device {got_dev} != {dev}")
                            if int(got_gen) != int(res["generation"]):
                                tracker.add_wrong_device(
                                    f"lock run env gen {got_gen} != result gen {res['generation']}"
                                )
                            tracker.record_unique_generation(dev, int(res["generation"]))

                        elif roll < 0.90:
                            # 5. cross-device isolation: acquire A, confirm A's creds CANNOT release/renew B
                            tracker.record_attempt("cross_device_isolation")
                            other_dev = rng.choice([d for d in devices if d != dev])
                            try:
                                info_a = acquire_lock(
                                    dev,
                                    owner=owner,
                                    ttl_s=30.0,
                                    lock_dir=lock_dir,
                                    pid=os.getpid(),
                                    command="stress-iso",
                                    require_credentials=True,
                                    pool_config=pool_cfg,
                                )
                            except LockError as exc:
                                if exc.reason not in ("locked", "quarantined", "busy"):
                                    _record_error(f"w{wid} iso acquire unexpected reason={exc.reason}: {exc}")
                                continue
                            gen_a = int(info_a["generation"])
                            tok_a = str(info_a["lease_token"])
                            tracker.enter_owner(dev, owner, gen_a)
                            try:
                                # Attempting to release/renew other_dev using dev's token must NOT succeed
                                # when other_dev has an active holder.
                                st_b = lock_status(other_dev, lock_dir=lock_dir)
                                if st_b.get("locked"):
                                    try:
                                        rel_b = release_lock(
                                            other_dev,
                                            owner=owner,
                                            lock_dir=lock_dir,
                                            token=tok_a,
                                            generation=gen_a,
                                        )
                                        if rel_b.get("released"):
                                            tracker.add_unauthorized_release(
                                                f"cross-device token from {dev} released locked {other_dev}"
                                            )
                                    except LockError:
                                        pass
                            finally:
                                tracker.exit_owner(dev, owner, gen_a)
                                release_lock(
                                    dev,
                                    owner=owner,
                                    lock_dir=lock_dir,
                                    token=tok_a,
                                    generation=gen_a,
                                )

                        else:
                            # 6. simulated owner death / stale heartbeat -> quarantine -> refuse takeover -> reconcile
                            tracker.record_attempt("stale_quarantine_reconcile")
                            if not stale_guards[dev].acquire(blocking=False):
                                continue
                            try:
                                try:
                                    info = acquire_lock(
                                        dev,
                                        owner=owner,
                                        ttl_s=30.0,
                                        lock_dir=lock_dir,
                                        pid=os.getpid(),
                                        command="stress-stale",
                                        require_credentials=True,
                                        pool_config=pool_cfg,
                                    )
                                except LockError as exc:
                                    if exc.reason not in ("locked", "quarantined", "busy"):
                                        _record_error(f"w{wid} stale acquire unexpected reason={exc.reason}: {exc}")
                                    continue
                                gen = int(info["generation"])
                                tracker.enter_owner(dev, owner, gen)
                                # Inject expired heartbeat / dead holder atomically under lock mutex.
                                meta_path, mutex_path, _exec_path, _q_path = _paths_for(lock_dir, dev)
                                with _mutex(mutex_path):
                                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                                    meta["expires_at_epoch"] = time.time() - 30.0
                                    meta["pid"] = 999999
                                    _write_json_atomic(meta_path, meta)
                                tracker.exit_owner(dev, owner, gen)
                                tracker.mark_quarantined(dev)

                                # Subsequent acquire MUST fail closed as quarantined (zero unsafe takeover!).
                                try:
                                    bad_acq = acquire_lock(
                                        dev,
                                        owner=f"takeover-{owner}",
                                        ttl_s=30.0,
                                        lock_dir=lock_dir,
                                        pid=os.getpid(),
                                        require_credentials=True,
                                        pool_config=pool_cfg,
                                    )
                                    tracker.add_unsafe_takeover(
                                        f"took over stale lease on {dev} as gen={bad_acq.get('generation')}"
                                    )
                                except LockError as exc:
                                    if exc.reason != "quarantined":
                                        _record_error(f"w{wid} expected quarantined on {dev}, got {exc.reason}: {exc}")

                                # Verify status exposes quarantine and clear via explicit reconcile.
                                st = lock_status(dev, lock_dir=lock_dir)
                                if not st.get("quarantined"):
                                    tracker.add_unsafe_takeover(f"expected quarantined status on {dev}, got {st}")
                                tracker.clear_quarantined(dev)
                                rec = None
                                rec_deadline = time.monotonic() + 1.0
                                while True:
                                    try:
                                        rec = reconcile_lock(
                                            dev,
                                            owner=f"reconciler-{wid}",
                                            reason="stress stale owner recovery",
                                            lock_dir=lock_dir,
                                            pid_probe=lambda _p: False,
                                        )
                                        break
                                    except LockError as exc:
                                        if exc.reason == "active_holder" and time.monotonic() < rec_deadline:
                                            # Another worker briefly holds exec_fd while observing quarantine; retry cleanly.
                                            time.sleep(0.005)
                                            continue
                                        raise
                                if not rec.get("reconciled"):
                                    _record_error(f"w{wid} reconcile failed on {dev}: {rec}")
                            finally:
                                stale_guards[dev].release()
                    except Exception as exc:  # pragma: no cover - surfaced in assertions below
                        _record_error(f"w{wid} step={step} dev={dev} unhandled: {type(exc).__name__}: {exc}")

            threads = [
                threading.Thread(target=_worker, args=(wid,), name=f"d15-w{wid:02d}")
                for wid in range(WORKER_COUNT)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60.0)
                self.assertFalse(t.is_alive(), f"worker {t.name} hung")

            # Surface worker errors before post-state checks so root causes are clear.
            self.assertEqual(worker_errors, [], f"worker errors: {worker_errors[:5]}")
            self.assertEqual(tracker.overlap_violations, [])
            self.assertEqual(tracker.generation_violations, [])
            self.assertEqual(tracker.wrong_device_violations, [])
            self.assertEqual(tracker.unauthorized_release_violations, [])
            self.assertEqual(tracker.unsafe_takeover_violations, [])

            # After all workers finish, every virtual device must be clean (no active locks or quarantine).
            for dev in devices:
                st = lock_status(dev, lock_dir=lock_dir)
                self.assertFalse(st["locked"], f"leaked lock on {dev}: {st}")
                self.assertFalse(st["quarantined"], f"leaked quarantine on {dev}: {st}")

        elapsed_s = time.monotonic() - start_time
        self.assertGreaterEqual(tracker.attempts, 1000)
        self.assertLess(elapsed_s, 30.0, f"stress test took too long: {elapsed_s:.2f}s")
        # Verify every mixed category actually ran
        for op_name, count in tracker.op_counts.items():
            self.assertGreater(count, 0, f"category {op_name} had 0 attempts")


if __name__ == "__main__":
    unittest.main()
