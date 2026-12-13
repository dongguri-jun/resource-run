from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import fcntl
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "resource"
SPEC = importlib.util.spec_from_loader(
    "managed_resource_cli",
    SourceFileLoader("managed_resource_cli", str(SCRIPT)),
)
RESOURCE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = RESOURCE
SPEC.loader.exec_module(RESOURCE)


def read_history(root: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for path in sorted(root.glob("history.v1.*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


class FakeClock:
    def __init__(
        self,
        now_mono: float = 100.0,
        now_utc: datetime | None = None,
        local_ts: str = "2026-12-11T09:00:00+0900",
    ) -> None:
        self.now_mono = now_mono
        self.now_utc = now_utc or datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc)
        self.local_ts = local_ts
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now_mono

    def utc_now(self) -> datetime:
        return self.now_utc

    def local_timestamp(self) -> str:
        return self.local_ts

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now_mono += seconds


class FakeMetrics:
    def __init__(
        self,
        pressures=None,
        swap_used: int | None = 1024,
        swap_act: dict[str, float] | None = None,
        cpu=None,
    ) -> None:
        if pressures is None:
            self._pressures = [RESOURCE.PressureReading(1, "normal")]
        elif isinstance(pressures, RESOURCE.PressureReading):
            self._pressures = [pressures]
        else:
            self._pressures = list(pressures)
        self._swap_used = swap_used
        self._swap_act = {"swapouts_per_second": 0.0} if swap_act is None else swap_act
        self._cpu = cpu or RESOURCE.CpuSnapshot(11, 1.0, 2.0, 3.0)
        self.swap_activity_calls: list[float] = []

    def memory_pressure(self):
        if len(self._pressures) > 1:
            return self._pressures.pop(0)
        return self._pressures[0]

    def swap_used_bytes(self):
        return self._swap_used

    def swap_activity(self, sample_seconds: float = 0.35):
        self.swap_activity_calls.append(sample_seconds)
        return self._swap_act

    def cpu_snapshot(self):
        return self._cpu


class FakeStateStore:
    def __init__(
        self,
        active=None,
        *,
        fail_history: bool = False,
        fail_running_write: bool = False,
    ) -> None:
        self._active_path = Path("/fake/state/active.json")
        self.active = active
        self.results: dict[Path, object] = {}
        self.missing_results: set[Path] = set()
        self.history: list[object] = []
        self.fail_history = fail_history
        self.fail_running_write = fail_running_write
        self._counter = 0
        self.sweeps = 0

    @property
    def active_file_path(self) -> Path:
        return self._active_path

    def ensure_ready(self) -> None:
        pass

    def read_active(self):
        return self.active

    def write_active(self, command, state, run_id, started_at, pid=None) -> None:
        if self.fail_running_write and state == "running":
            raise OSError("active write failed")
        self.active = RESOURCE.ActiveJob(
            pid=pid or 9999,
            executable=Path(command[0]).name,
            state=state,
            started_at=started_at,
            run_id=run_id,
        )

    def clear_active(self, run_id: str) -> None:
        if self.active is not None and self.active.run_id == run_id:
            self.active = None

    def create_result_path(self) -> Path:
        self._counter += 1
        path = Path(f"/fake/state/result.{self._counter}")
        self.missing_results.add(path)
        return path

    def cleanup_result_path(self, result_file: Path) -> None:
        self.results.pop(result_file, None)
        self.missing_results.discard(result_file)

    def write_guard_result(self, result_file: Path, progress, structured: bool = True) -> None:
        if not structured and progress.code is None:
            return
        self.missing_results.discard(result_file)
        self.results[result_file] = progress if structured else progress.code

    def read_guard_result(self, result_file: Path):
        if result_file in self.missing_results:
            return RESOURCE.GuardProgress(), True
        stored = self.results.get(result_file)
        if stored is None:
            return RESOURCE.GuardProgress(), False
        if type(stored) is int:
            return (
                RESOURCE.GuardProgress(code=stored, reason="legacy_result", command_started="unknown"),
                False,
            )
        return stored, False

    def append_history(self, event) -> None:
        if self.fail_history:
            raise OSError("history write failed")
        self.history.append(event)


    def read_history_events(self, cutoff_day):
        return tuple(event for event in self.history if event.timestamp[:10] >= cutoff_day), 0

    def sweep_stale_temp_files(self, now_epoch=None):
        self.sweeps += 1
        return 0


class FakeRunningProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.sent_signals: list[int] = []
        self._done = False

    def poll(self):
        return self.returncode if self._done else None

    def send_signal(self, sig: int) -> None:
        self.sent_signals.append(sig)

    def wait(self) -> int:
        self._done = True
        return self.returncode


class FakeProcessPort:
    def __init__(
        self,
        *,
        rejoin_ok: bool = True,
        spawn_error: Exception | None = None,
        exit_code: int = 0,
    ) -> None:
        self.rejoin_ok = rejoin_ok
        self.spawn_error = spawn_error
        self.exit_code = exit_code
        self.rejoined_groups: list[int] = []
        self.spawned_commands: list[tuple[str, ...]] = []
        self.spawned_envs: list[dict[str, str]] = []

    def rejoin_process_group(self, process_group: int) -> bool:
        self.rejoined_groups.append(process_group)
        return self.rejoin_ok

    def spawn(self, command, env):
        self.spawned_commands.append(tuple(command))
        self.spawned_envs.append(dict(env))
        if self.spawn_error is not None:
            raise self.spawn_error
        return FakeRunningProcess(self.exit_code)


class FakeSlotRunner:
    def __init__(
        self,
        *,
        available: bool = True,
        outcome=None,
        on_run=None,
    ) -> None:
        self.available = available
        self.outcome = outcome or RESOURCE.SlotExecutionOutcome(returncode=0)
        self.on_run = on_run
        self.invocations: list[object] = []
        self.wait_timeouts: list[float] = []

    def is_available(self) -> bool:
        return self.available

    def run_in_slot(self, invocation, wait_timeout: float, caller_env):
        self.invocations.append(invocation)
        self.wait_timeouts.append(wait_timeout)
        if self.on_run is not None:
            self.on_run(invocation)
        return self.outcome

    def is_slot_timeout(self, returncode: int | None, result_missing: bool) -> bool:
        return result_missing and returncode == 1


class StaticNormalMetrics(RESOURCE.MacOSSysctlMetrics):
    def __init__(self, level: int | None, label: str) -> None:
        self._reading = RESOURCE.PressureReading(level=level, label=label)

    def memory_pressure(self):
        return self._reading


class DomainUnitTests(unittest.TestCase):
    def test_decide_admission_covers_pressure_and_active_combinations(self):
        active = RESOURCE.ActiveJob(123, "build", "running", "now")
        cases = [
            ((1, "normal"), None, True, True, "memory_pressure_normal"),
            ((2, "warning"), None, False, False, "memory_pressure_warning"),
            ((4, "critical"), None, False, False, "memory_pressure_critical"),
            ((None, "unknown"), None, False, False, "memory_pressure_unknown"),
            ((1, "normal"), active, False, True, "heavy_slot_occupied"),
            ((2, "warning"), active, False, False, "heavy_slot_occupied"),
        ]
        for (level, label), job, expected_allowed, expected_mem, expected_reason in cases:
            with self.subTest(label=label, active=job is not None):
                decision = RESOURCE.decide_admission(RESOURCE.PressureReading(level, label), job)
                self.assertEqual(decision.heavy_job_allowed, expected_allowed)
                self.assertEqual(decision.memory_allows_start, expected_mem)
                self.assertEqual(decision.reason, expected_reason)

    def test_normalize_and_signal_exit_codes(self):
        self.assertEqual(RESOURCE.normalize_exit_code(0), 0)
        self.assertEqual(RESOURCE.normalize_exit_code(75), 75)
        self.assertEqual(RESOURCE.normalize_exit_code(-signal.SIGTERM), 128 + signal.SIGTERM)
        self.assertEqual(RESOURCE.signal_exit_code(signal.SIGINT), 128 + signal.SIGINT)

    def test_worker_limits_preserve_stricter_values_and_clip_larger(self):
        helper_environment = {
            "OMP_NUM_THREADS": "1",
            "CARGO_BUILD_JOBS": "8",
            "MKL_NUM_THREADS": "invalid",
            "PARALLEL_HOME": "/forced/shared",
            "RESOURCE_CALLER_PARALLEL_HOME_SET": "1",
            "RESOURCE_CALLER_PARALLEL_HOME": "/caller/original",
            "RESOURCE_RUN_ID": "internal",
            "RESOURCE_SEM_PGID": "1234",
        }
        environment = RESOURCE.compute_worker_env(helper_environment)
        self.assertEqual(environment["OMP_NUM_THREADS"], "1")
        self.assertEqual(environment["CARGO_BUILD_JOBS"], "2")
        self.assertEqual(environment["OPENBLAS_NUM_THREADS"], "2")
        self.assertEqual(environment["MKL_NUM_THREADS"], "2")
        self.assertEqual(environment["RESOURCE_RUN_ACTIVE"], "1")
        self.assertEqual(environment["PARALLEL_HOME"], "/caller/original")
        for internal_key in RESOURCE.INTERNAL_ENV_KEYS:
            self.assertNotIn(internal_key, environment)

        no_caller_home = RESOURCE.compute_worker_env(
            {"PARALLEL_HOME": "/forced/shared", "RESOURCE_CALLER_PARALLEL_HOME_SET": "0"}
        )
        self.assertNotIn("PARALLEL_HOME", no_caller_home)

    def test_pure_parsers_for_sysctl_and_vm_stat(self):
        self.assertEqual(RESOURCE.parse_pressure_level("1\n"), RESOURCE.PressureReading(1, "normal"))
        self.assertEqual(RESOURCE.parse_pressure_level("99"), RESOURCE.PressureReading(99, "unknown"))
        self.assertEqual(RESOURCE.parse_pressure_level("bad"), RESOURCE.PressureReading(None, "unknown"))
        self.assertEqual(RESOURCE.parse_size_with_unit("2.5G"), int(2.5 * 1024**3))
        self.assertEqual(
            RESOURCE.parse_swap_used_bytes("total = 4096.00M  used = 1024.00M  free = 3072.00M"),
            1024 * 1024**2,
        )
        self.assertIsNone(RESOURCE.parse_swap_used_bytes("unexpected"))
        vm_out = "Mach Virtual Memory Statistics:\nPageouts: 100.\nSwapouts: 25.\n"
        self.assertEqual(RESOURCE.parse_vm_counters(vm_out), {"pageouts": 100, "swapouts": 25})
        with self.assertRaises(RESOURCE.SensorError):
            RESOURCE.parse_vm_counters("empty")
        activity = RESOURCE.compute_swap_activity({"swapouts": 10}, {"swapouts": 20}, 0.5)
        self.assertAlmostEqual(activity["swapouts_per_second"], 20.0)

    def test_guard_progress_wire_roundtrip_and_command_started_states(self):
        progress = RESOURCE.GuardProgress(
            acquired=10.0,
            pressure="warning",
            blocked_pressure="warning",
            decided=12.5,
            command_started="unknown",
            code=75,
            reason="memory_timeout",
        )
        wire = progress.to_wire_dict()
        self.assertIsNone(wire["command_started"])
        restored = RESOURCE.GuardProgress.from_wire_dict(wire)
        self.assertEqual(restored, progress)
        self.assertIsNone(RESOURCE.resolve_command_started(restored))

        unset_wire = RESOURCE.GuardProgress(acquired=10.0).to_wire_dict()
        self.assertNotIn("command_started", unset_wire)
        self.assertFalse(RESOURCE.resolve_command_started(RESOURCE.GuardProgress.from_wire_dict(unset_wire)))

        started_progress = RESOURCE.GuardProgress(acquired=10.0, started=11.0, command_started="unknown")
        self.assertTrue(RESOURCE.resolve_command_started(started_progress))

    def test_guard_invocation_env_roundtrip_and_validation(self):
        inv = RESOURCE.GuardInvocation(
            command=("/usr/bin/echo", "hi"),
            result_file=Path("/tmp/res.json"),
            deadline=250.5,
            run_id="abc123",
            allow_immediate=False,
            process_group=None,
            structured_result=True,
            active_file=Path("/tmp/active.json"),
        )
        updates = inv.to_env_updates({"PARALLEL_HOME": "/user/ph"}, Path("/tmp/ph"), Path("/tmp/fallback.json"))
        updates["RESOURCE_SEM_PGID"] = "4321"
        parsed = RESOURCE.GuardInvocation.from_env(updates)
        self.assertEqual(parsed.command, inv.command)
        self.assertEqual(parsed.result_file, inv.result_file)
        self.assertEqual(parsed.deadline, inv.deadline)
        self.assertEqual(parsed.run_id, inv.run_id)
        self.assertFalse(parsed.allow_immediate)
        self.assertEqual(parsed.process_group, 4321)
        self.assertTrue(parsed.structured_result)
        self.assertEqual(parsed.active_file, Path("/tmp/active.json"))

        with self.assertRaises(ValueError):
            RESOURCE.GuardInvocation.from_env({**updates, "RESOURCE_COMMAND_JSON": "[]"})
        with self.assertRaises(ValueError):
            RESOURCE.GuardInvocation.from_env({**updates, "RESOURCE_COMMAND_JSON": "[123]"})

    def test_build_history_event_across_reasons(self):
        now_utc = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        slot_timeout = RESOURCE.build_history_event(
            "r1",
            10.0,
            5.0,
            RESOURCE.GuardProgress(code=75, reason="slot_timeout"),
            15.0,
            now_utc,
        )
        self.assertFalse(slot_timeout.command_started)
        self.assertEqual(slot_timeout.slot_wait_ms, 5000)
        self.assertIsNone(slot_timeout.memory_wait_ms)
        self.assertEqual(slot_timeout.wait_ms, 5000)

        legacy = RESOURCE.build_history_event(
            "r2",
            10.0,
            5.0,
            RESOURCE.GuardProgress(code=7, reason="legacy_result", command_started="unknown"),
            11.0,
            now_utc,
        )
        self.assertIsNone(legacy.command_started)
        self.assertIsNone(legacy.wait_ms)
        self.assertEqual(legacy.exit_code, 7)

    def test_history_wait_intervals(self):
        stamp = FakeClock().utc_now()
        cases = (
            (None, RESOURCE.GuardProgress(reason="memory_timeout", pressure="warning"), None, 5000),
            (12.0, RESOURCE.GuardProgress(reason="slot_timeout"), 3000, 2000),
            (12.0, RESOURCE.GuardProgress(reason="command_exit", acquired=13.0, decided=14.0), 1000, 3000),
        )
        for requested, progress, slot_ms, memory_ms in cases:
            with self.subTest(reason=progress.reason):
                event = RESOURCE.build_history_event(
                    "run", 10.0, 5.0, progress, 15.0, stamp, slot_requested=requested,
                )
                self.assertEqual(event.slot_wait_ms, slot_ms)
                self.assertEqual(event.memory_wait_ms, memory_ms)

    def test_select_stale_temp_paths_respects_age_and_exclusion(self):
        old, excluded, recent = map(Path, ("old", "excluded", "recent"))
        self.assertEqual(
            RESOURCE.select_stale_temp_paths(
                [(old, 1.0), (excluded, 0.0), (recent, 2.0)], 3601.0, 3600.0,
                exclude=frozenset({excluded}),
            ),
            (old,),
        )

    def test_parse_and_summarize_history(self):
        progress = RESOURCE.GuardProgress(
            reason="memory_timeout", code=75, pressure="warning", blocked_pressure="warning",
        )
        stamp = FakeClock().utc_now()
        blocked = RESOURCE.build_history_event("blocked", 10.0, 5.0, progress, 15.0, stamp)
        started = RESOURCE.build_history_event(
            "started", 10.0, 5.0, RESOURCE.GuardProgress(
                reason="command_exit", code=0, started=11.0, decided=11.0, finished=13.0,
            ), 13.0, stamp,
        )
        data = blocked.to_dict()
        self.assertEqual(RESOURCE.parse_history_event_line(json.dumps(data)), blocked)
        for invalid in (
            {"reason": []}, {"exit_code": True}, {"command_started": 1}, {"memory_wait_ms": 2.0},
            {"timestamp": "invalid"}, {"timeout_seconds": float("inf")}, {"pressure": "invalid"},
            {"extra": "unexpected"},
        ):
            self.assertIsNone(RESOURCE.parse_history_event_line(json.dumps(data | invalid)))
        self.assertIsNone(RESOURCE.parse_history_event_line("{"))
        old = RESOURCE.build_history_event("old", 10.0, 5.0, progress, 15.0, stamp - timedelta(days=7))
        summary = RESOURCE.summarize_history_events(
            [old, blocked, started], days=7, today=stamp.date(), corrupt_lines=1,
        )
        self.assertEqual(summary.cutoff_day, "2026-12-05")
        self.assertEqual((summary.total_runs, summary.started_runs, summary.blocked_runs), (2, 1, 1))
        self.assertEqual(summary.exit_codes, {"0": 1, "75": 1})
        self.assertEqual(summary.pressures, {"warning": 1})
        self.assertEqual(summary.blocked_pressures, {"warning": 1})
        self.assertEqual(summary.wait_ms.to_dict(), {
            "count": 2, "min_ms": 1000, "p50_ms": 5000, "p90_ms": 1000, "max_ms": 5000,
        })
        self.assertEqual(summary.run_ms.count, 1)
        self.assertEqual(summary.latest_timestamp, blocked.timestamp)
        self.assertIn("Corrupt lines: 1", RESOURCE.format_history_text(summary))

    def test_plan_history_retention_expires_rotates_and_evicts_legacy_first(self):
        today = date(2026, 12, 11)
        expired_day = (today - timedelta(days=30)).isoformat()
        day_str = today.isoformat()
        segments = [
            RESOURCE.HistorySegment(expired_day, True, 0, Path(f"history.v1.{expired_day}.000000.jsonl"), 50),
            RESOURCE.HistorySegment(day_str, True, 0, Path(f"history.v1.{day_str}.000000.jsonl"), 90),
            RESOURCE.HistorySegment(day_str, False, None, Path(f"history.v1.{day_str}.legacy-abc.jsonl"), 40),
        ]
        plan = RESOURCE.plan_history_retention(
            segments,
            today,
            new_record_bytes=30,
            history_days=30,
            segment_max_bytes=80,
            total_max_bytes=130,
        )
        self.assertEqual(plan.expired_paths, (Path(f"history.v1.{expired_day}.000000.jsonl"),))
        # Legacy segment sorts before numbered segment on the same day, so legacy is evicted first.
        self.assertEqual(plan.evicted_paths, (Path(f"history.v1.{day_str}.legacy-abc.jsonl"),))
        self.assertEqual(plan.target_filename, f"history.v1.{day_str}.000001.jsonl")

    def test_presentation_formatters(self):
        snap = RESOURCE.StatusSnapshot(
            timestamp="2026-12-11T09:00:00+0900",
            admission=RESOURCE.AdmissionDecision(True, True, "memory_pressure_normal"),
            pressure=RESOURCE.PressureReading(1, "normal"),
            swap_used_bytes=0,
            swap_activity=None,
            cpu=RESOURCE.CpuSnapshot(11, 1.25, 1.0, 1.0),
            parallel_limit=1,
            active=None,
        )
        self.assertEqual(
            RESOURCE.format_status_text(snap),
            "memory=normal heavy_job_allowed=true\nload_1m=1.25 active=none",
        )
        outcome = RESOURCE.RunOutcome(
            exit_code=75,
            event=RESOURCE.HistoryEvent(
                1, "2026-12-11T00:00:00.000Z", "r1", "slot_timeout", 75, False, None, None, 1.0, 1234, 1234, None, None
            ),
            history_write_failed=True,
        )
        self.assertEqual(
            RESOURCE.format_run_diagnostics(outcome),
            (
                "resource: heavy job not started: shared slot wait timed out (waited 1.234s)",
                "resource: could not write local run history",
            ),
        )


class UseCaseUnitTests(unittest.TestCase):
    def test_fast_status_skips_sampling_and_preserves_admission_and_json_shape(self):
        active = RESOURCE.ActiveJob(123, "build", "running", "now")
        scenarios = [
            (RESOURCE.PressureReading(1, "normal"), None),
            (RESOURCE.PressureReading(2, "warning"), None),
            (RESOURCE.PressureReading(4, "critical"), None),
            (RESOURCE.PressureReading(None, "unknown"), None),
            (RESOURCE.PressureReading(1, "normal"), active),
        ]
        for pressure, runner in scenarios:
            with self.subTest(pressure=pressure, active=runner is not None):
                metrics = FakeMetrics(pressures=pressure, swap_used=1024, swap_act={"swapouts_per_second": 0.0})
                store = FakeStateStore(active=runner)
                clock = FakeClock()
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(
                        RESOURCE.main(["status", "--fast", "--json"], metrics=metrics, store=store, clock=clock),
                        0,
                    )
                self.assertEqual(metrics.swap_activity_calls, [])
                fast = json.loads(output.getvalue())
                regular = RESOURCE.get_status_snapshot(metrics, store, clock).to_dict()
                self.assertEqual(metrics.swap_activity_calls, [0.35])
                self.assertEqual(fast["admission"], regular["admission"])
                self.assertEqual(fast["runner"], regular["runner"])
                self.assertEqual(fast.keys(), regular.keys())
                self.assertIsNone(fast["memory"]["swap_activity"])
                regular["memory"]["swap_activity"] = None
                self.assertEqual(fast["memory"], regular["memory"])

    def test_status_uses_pressure_not_absolute_swap_for_admission(self):
        metrics = FakeMetrics(
            pressures=RESOURCE.PressureReading(1, "normal"),
            swap_used=99 * 1024**3,
            swap_act={"swapouts_per_second": 0.0},
            cpu=RESOURCE.CpuSnapshot(11, 1.0, 2.0, 3.0),
        )
        status = RESOURCE.get_status_snapshot(metrics, FakeStateStore(), FakeClock(), sample_seconds=0).to_dict()
        self.assertTrue(status["admission"]["heavy_job_allowed"])
        self.assertEqual(status["memory"]["swap_used_bytes"], 99 * 1024**3)

    def test_warning_critical_and_unknown_block_admission(self):
        for reading in (
            RESOURCE.PressureReading(2, "warning"),
            RESOURCE.PressureReading(4, "critical"),
            RESOURCE.PressureReading(None, "unknown"),
        ):
            with self.subTest(reading=reading):
                metrics = FakeMetrics(pressures=reading, swap_used=None, swap_act=None)
                status = RESOURCE.get_status_snapshot(metrics, FakeStateStore(), FakeClock(), sample_seconds=0)
                self.assertFalse(status.admission.heavy_job_allowed)

    def test_active_runner_occupies_slot_even_when_memory_is_normal(self):
        active = RESOURCE.ActiveJob(123, "build", "running", "now")
        metrics = FakeMetrics(pressures=RESOURCE.PressureReading(1, "normal"), swap_used=0)
        status = RESOURCE.get_status_snapshot(metrics, FakeStateStore(active=active), FakeClock(), fast=True)
        self.assertFalse(status.admission.heavy_job_allowed)
        self.assertTrue(status.admission.memory_allows_start)
        self.assertEqual(status.admission.reason, "heavy_slot_occupied")

    def test_guard_waits_for_warning_then_normal_and_spawns(self):
        clock = FakeClock(now_mono=10.0)
        metrics = FakeMetrics(
            pressures=[RESOURCE.PressureReading(2, "warning"), RESOURCE.PressureReading(1, "normal")]
        )
        store = FakeStateStore()
        proc = FakeProcessPort(exit_code=7)
        inv = RESOURCE.GuardInvocation(
            command=("/bin/sh", "-c", "exit 7"),
            result_file=Path("/fake/result"),
            deadline=20.0,
            run_id="run-1",
            allow_immediate=False,
            process_group=42,
            structured_result=True,
        )
        outcome = RESOURCE.execute_guarded_command(
            inv, metrics, store, proc, clock, {"CARGO_BUILD_JOBS": "16"}, install_signal_handlers=False
        )
        self.assertEqual(outcome.exit_code, 7)
        self.assertEqual(outcome.progress.reason, "command_exit")
        self.assertEqual(outcome.progress.blocked_pressure, "warning")
        self.assertEqual(proc.rejoined_groups, [42])
        self.assertEqual(proc.spawned_envs[0]["CARGO_BUILD_JOBS"], "2")
        self.assertEqual(clock.sleeps, [5.0])
        self.assertIsNone(store.active)

    def test_guard_timeout_does_not_start_command(self):
        clock = FakeClock(now_mono=10.0)
        metrics = FakeMetrics(pressures=RESOURCE.PressureReading(2, "warning"))
        store = FakeStateStore()
        proc = FakeProcessPort()
        inv = RESOURCE.GuardInvocation(
            command=("/usr/bin/touch", "x"),
            result_file=Path("/fake/result"),
            deadline=10.0,
            run_id="run-timeout",
            allow_immediate=False,
            process_group=None,
            structured_result=True,
        )
        outcome = RESOURCE.execute_guarded_command(
            inv, metrics, store, proc, clock, {}, install_signal_handlers=False
        )
        self.assertEqual(outcome.exit_code, 75)
        self.assertEqual(outcome.progress.reason, "memory_timeout")
        self.assertEqual(outcome.progress.blocked_pressure, "warning")
        self.assertEqual(proc.spawned_commands, [])

    def test_expired_total_wait_blocks_normal_pressure_but_zero_allows_immediate(self):
        clock = FakeClock(now_mono=50.0)
        metrics = FakeMetrics(pressures=RESOURCE.PressureReading(1, "normal"))
        store = FakeStateStore()
        proc = FakeProcessPort(exit_code=0)

        blocked_inv = RESOURCE.GuardInvocation(
            command=("/usr/bin/true",),
            result_file=Path("/fake/blocked"),
            deadline=49.0,
            run_id="r-block",
            allow_immediate=False,
            process_group=None,
            structured_result=True,
        )
        blocked = RESOURCE.execute_guarded_command(
            blocked_inv, metrics, store, proc, clock, {}, install_signal_handlers=False
        )
        self.assertEqual(blocked.exit_code, 75)
        self.assertEqual(blocked.progress.reason, "admission_timeout")
        self.assertEqual(proc.spawned_commands, [])

        immediate_inv = RESOURCE.GuardInvocation(
            command=("/usr/bin/true",),
            result_file=Path("/fake/immediate"),
            deadline=49.0,
            run_id="r-imm",
            allow_immediate=True,
            process_group=None,
            structured_result=True,
        )
        allowed = RESOURCE.execute_guarded_command(
            immediate_inv, metrics, store, proc, clock, {}, install_signal_handlers=False
        )
        self.assertEqual(allowed.exit_code, 0)
        self.assertEqual(len(proc.spawned_commands), 1)

    def test_guard_spawn_errors_rejoin_failure_and_legacy_diagnostics(self):
        clock = FakeClock()
        store = FakeStateStore()
        base_inv = RESOURCE.GuardInvocation(
            command=("/nonexistent",),
            result_file=Path("/fake/res"),
            deadline=200.0,
            run_id="r-err",
            allow_immediate=False,
            process_group=111,
            structured_result=True,
        )
        rejoin_fail = RESOURCE.execute_guarded_command(
            base_inv, FakeMetrics(), store, FakeProcessPort(rejoin_ok=False), clock, {}, install_signal_handlers=False
        )
        self.assertEqual(rejoin_fail.exit_code, 126)
        self.assertEqual(rejoin_fail.progress.reason, "runner_error")

        not_found = RESOURCE.execute_guarded_command(
            base_inv,
            FakeMetrics(),
            store,
            FakeProcessPort(spawn_error=FileNotFoundError()),
            clock,
            {},
            install_signal_handlers=False,
        )
        self.assertEqual(not_found.exit_code, 127)
        self.assertEqual(not_found.progress.command_started, "false")

        perm_err = RESOURCE.execute_guarded_command(
            base_inv,
            FakeMetrics(),
            store,
            FakeProcessPort(spawn_error=PermissionError()),
            clock,
            {},
            install_signal_handlers=False,
        )
        self.assertEqual(perm_err.exit_code, 126)
        self.assertEqual(perm_err.progress.command_started, "false")

        legacy_inv = RESOURCE.GuardInvocation(
            command=("/bin/sh", "-c", "exit 7"),
            result_file=Path("/fake/legacy"),
            deadline=100.0,
            run_id="r-legacy",
            allow_immediate=False,
            process_group=None,
            structured_result=False,
        )
        legacy_timeout = RESOURCE.execute_guarded_command(
            legacy_inv,
            FakeMetrics(pressures=RESOURCE.PressureReading(2, "warning")),
            store,
            FakeProcessPort(),
            clock,
            {},
            install_signal_handlers=False,
        )
        self.assertEqual(legacy_timeout.exit_code, 75)
        self.assertEqual(store.results[Path("/fake/legacy")], 75)
        self.assertEqual(
            legacy_timeout.legacy_diagnostic,
            "resource: heavy job not started: memory pressure is warning",
        )

    def test_nested_runner_and_missing_sem_preflight_checks(self):
        store = FakeStateStore()
        clock = FakeClock()
        nested = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            1.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(),
            clock,
            {"RESOURCE_RUN_ACTIVE": "1"},
        )
        self.assertEqual(nested.exit_code, 64)
        self.assertEqual(nested.preflight_error, "nested_invocation")
        self.assertIn("nested heavy runner", RESOURCE.format_run_diagnostics(nested)[0])

        missing_sem = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            1.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(available=False),
            clock,
            {},
        )
        self.assertEqual(missing_sem.exit_code, 69)
        self.assertEqual(missing_sem.preflight_error, "missing_sem")
        self.assertIn("GNU sem is required", RESOURCE.format_run_diagnostics(missing_sem)[0])

    def test_run_heavy_command_handles_slot_outcomes_and_history_failure(self):
        clock = FakeClock(now_mono=10.0)
        store = FakeStateStore()

        slot_timeout = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            5.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(outcome=RESOURCE.SlotExecutionOutcome(returncode=1)),
            clock,
            {},
            run_id="slot-to",
        )
        self.assertEqual(slot_timeout.exit_code, 75)
        self.assertEqual(slot_timeout.event.reason, "slot_timeout")
        self.assertFalse(slot_timeout.event.command_started)

        runner_err = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            5.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(outcome=RESOURCE.SlotExecutionOutcome(spawn_failed=True)),
            clock,
            {},
            run_id="spawn-err",
        )
        self.assertEqual(runner_err.exit_code, 70)
        self.assertEqual(runner_err.event.reason, "runner_error")

        def write_legacy(inv):
            store.missing_results.discard(inv.result_file)
            store.results[inv.result_file] = 9

        legacy_out = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            5.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(outcome=RESOURCE.SlotExecutionOutcome(returncode=9), on_run=write_legacy),
            clock,
            {},
            run_id="legacy",
        )
        self.assertEqual(legacy_out.exit_code, 9)
        self.assertEqual(legacy_out.event.reason, "legacy_result")
        self.assertIsNone(legacy_out.event.command_started)

        pre_cancel = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            5.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(outcome=RESOURCE.SlotExecutionOutcome(interrupted_signal=signal.SIGTERM)),
            clock,
            {},
            run_id="cancel-pre",
        )
        self.assertEqual(pre_cancel.exit_code, 128 + signal.SIGTERM)
        self.assertEqual(pre_cancel.event.reason, "cancelled")
        self.assertIsNone(pre_cancel.event.command_started)

        def write_waiting(inv):
            store.write_guard_result(inv.result_file, RESOURCE.GuardProgress(acquired=10.5))

        post_cancel = RESOURCE.run_heavy_command(
            ["/usr/bin/true"],
            5.0,
            FakeMetrics(),
            store,
            FakeSlotRunner(
                outcome=RESOURCE.SlotExecutionOutcome(interrupted_signal=signal.SIGINT),
                on_run=write_waiting,
            ),
            clock,
            {},
            run_id="cancel-post",
        )
        self.assertEqual(post_cancel.exit_code, 128 + signal.SIGINT)
        self.assertEqual(post_cancel.event.reason, "cancelled")
        self.assertFalse(post_cancel.event.command_started)

        failing_store = FakeStateStore(fail_history=True)
        failed_hist = RESOURCE.finalize_run(
            "third",
            10.0,
            300.0,
            RESOURCE.GuardProgress(code=7, reason="command_exit", decided=10.0, started=10.0),
            failing_store,
            clock,
        )
        self.assertEqual(failed_hist.exit_code, 7)
        self.assertTrue(failed_hist.history_write_failed)
        self.assertIn("could not write local run history", RESOURCE.format_run_diagnostics(failed_hist)[0])

    def test_history_use_case_and_cli_json(self):
        store = FakeStateStore()
        clock = FakeClock()
        store.append_history(RESOURCE.build_history_event(
            "run", 10.0, 1.0, RESOURCE.GuardProgress(reason="slot_timeout", code=75),
            11.0, clock.utc_now(),
        ))
        summary = RESOURCE.get_history_summary(store, clock, days=7)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(RESOURCE.main(["history", "--days", "7", "--json"], store=store, clock=clock), 0)
        self.assertEqual(json.loads(output.getvalue()), summary.to_dict())
        self.assertEqual(summary.total_runs, 1)
        self.assertEqual(store.sweeps, 0)
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            RESOURCE.main(["history", "--days", "0"], store=store)
        self.assertEqual(raised.exception.code, 2)

    def test_pre_slot_memory_timeout_never_requests_slot(self):
        store = FakeStateStore()
        runner = FakeSlotRunner()
        metrics = FakeMetrics([RESOURCE.PressureReading(2, "warning")])
        outcome = RESOURCE.run_heavy_command(
            ["/usr/bin/true"], 2.0, metrics, store, runner, FakeClock(), {},
            install_signal_handlers=False,
        )
        self.assertEqual(outcome.exit_code, 75)
        self.assertEqual(outcome.event.reason, "memory_timeout")
        self.assertEqual(outcome.event.memory_wait_ms, 2000)
        self.assertIsNone(outcome.event.slot_wait_ms)
        self.assertEqual(runner.invocations, [])
        self.assertEqual(store._counter, 0)
        self.assertEqual(store.sweeps, 1)

    def test_pre_slot_recovery_preserves_pressure_and_remaining_budget(self):
        store = FakeStateStore()
        clock = FakeClock()
        metrics = FakeMetrics([RESOURCE.PressureReading(2, "warning"), RESOURCE.PressureReading(1, "normal")])

        def complete(invocation):
            store.write_guard_result(invocation.result_file, RESOURCE.GuardProgress(
                acquired=106.0, decided=107.0, started=107.0, finished=108.0,
                pressure="normal", code=0, reason="command_exit",
            ))

        runner = FakeSlotRunner(on_run=complete)
        outcome = RESOURCE.run_heavy_command(
            ["/usr/bin/true"], 10.0, metrics, store, runner, clock, {}, install_signal_handlers=False,
        )
        self.assertEqual(runner.wait_timeouts, [5.0])
        self.assertEqual(runner.invocations[0].deadline, 110.0)
        self.assertEqual(outcome.event.blocked_pressure, "warning")
        self.assertEqual(outcome.event.memory_wait_ms, 6000)
        self.assertEqual(outcome.event.slot_wait_ms, 1000)
        self.assertEqual(store.sweeps, 1)
        self.assertEqual(store.results, {})

    def test_pre_slot_sighup_cancels_and_restores_handler(self):
        store = FakeStateStore()
        runner = FakeSlotRunner()
        old_handler = signal.getsignal(signal.SIGHUP)

        class InterruptingMetrics(FakeMetrics):
            def memory_pressure(self):
                signal.raise_signal(signal.SIGHUP)
                return RESOURCE.PressureReading(2, "warning")

        outcome = RESOURCE.run_heavy_command(
            ["/usr/bin/true"], 10.0, InterruptingMetrics(), store, runner, FakeClock(), {},
        )
        self.assertEqual(outcome.exit_code, 128 + signal.SIGHUP)
        self.assertEqual(outcome.event.reason, "cancelled")
        self.assertFalse(outcome.event.command_started)
        self.assertIsNone(outcome.event.slot_wait_ms)
        self.assertEqual(runner.invocations, [])
        self.assertEqual(store.sweeps, 1)
        self.assertEqual(signal.getsignal(signal.SIGHUP), old_handler)

    def test_zero_wait_timeout_with_warning_pressure_fails_immediately(self):
        store = FakeStateStore()
        runner = FakeSlotRunner()
        clock = FakeClock()
        metrics = FakeMetrics([RESOURCE.PressureReading(2, "warning")])
        outcome = RESOURCE.run_heavy_command(
            ["/usr/bin/true"], 0.0, metrics, store, runner, clock, {}, install_signal_handlers=False,
        )
        self.assertEqual(outcome.exit_code, 75)
        self.assertEqual(outcome.event.reason, "memory_timeout")
        self.assertEqual(outcome.event.blocked_pressure, "warning")
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(runner.invocations, [])
        self.assertEqual(store._counter, 0)
        self.assertEqual(store.sweeps, 1)

    def test_signal_after_pre_slot_break_cancels_before_slot_request(self):
        store = FakeStateStore()
        runner = FakeSlotRunner()
        old_handler = signal.getsignal(signal.SIGHUP)
        real_signal = signal.signal
        calls = 0

        def signal_then_restore(signum, handler):
            nonlocal calls
            calls += 1
            if calls == len(RESOURCE.CANCEL_SIGNALS) + 1:
                # The loop has already broken out; our stop handler is still installed.
                signal.raise_signal(signal.SIGHUP)
            return real_signal(signum, handler)

        with mock.patch.object(RESOURCE.signal, "signal", signal_then_restore):
            outcome = RESOURCE.run_heavy_command(
                ["/usr/bin/true"], 10.0, FakeMetrics([RESOURCE.PressureReading(1, "normal")]),
                store, runner, FakeClock(), {},
            )
        self.assertEqual(outcome.exit_code, 128 + signal.SIGHUP)
        self.assertEqual(outcome.event.reason, "cancelled")
        self.assertFalse(outcome.event.command_started)
        self.assertEqual(outcome.event.pressure, "normal")
        self.assertEqual(runner.invocations, [])
        self.assertEqual(store._counter, 0)
        self.assertEqual(store.sweeps, 1)
        self.assertEqual(signal.getsignal(signal.SIGHUP), old_handler)

    def test_non_finite_timeout_is_rejected(self):
        with self.assertRaises(SystemExit) as raised, redirect_stderr(io.StringIO()):
            RESOURCE.main(["run", "--wait-timeout", "nan", "--", "/usr/bin/true"])
        self.assertEqual(raised.exception.code, 2)


class FileStateStoreTests(unittest.TestCase):
    def test_sweep_stale_temp_files_skips_everything_if_active(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root, stale_temp_max_age_seconds=60.0)
            stale = ("result.old", "result.old.pending", ".active.old")
            protected = ("result.new", "history.v1.lock", "history.v1.2026-12-11.000001.jsonl")
            for name in (*stale, *protected):
                path = root / name
                path.touch()
                modified = 99.0 if name == "result.new" else 30.0
                os.utime(path, (modified, modified))
            (root / "parallel").mkdir()
            (root / "result.directory").mkdir()
            store.write_active(["true"], "running", "active", "2026-12-11")
            self.assertEqual(store.sweep_stale_temp_files(100.0), 0)
            self.assertTrue(all((root / name).exists() for name in stale))
            store.clear_active("active")
            self.assertEqual(store.sweep_stale_temp_files(100.0), 3)
            self.assertTrue(all(not (root / name).exists() for name in stale))
            self.assertTrue(all((root / name).exists() for name in (*protected, "parallel", "result.directory")))

    def test_read_history_events_is_read_only_for_segments_and_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            store = RESOURCE.FileStateStore(root)
            self.assertEqual(store.read_history_events("2026-12-11"), ((), 0))
            self.assertEqual(store.sweep_stale_temp_files(), 0)
            self.assertFalse(root.exists())
            root.mkdir()
            stamp = FakeClock().utc_now()
            first = RESOURCE.build_history_event("first", 0, 1, RESOURCE.GuardProgress(), 0, stamp)
            second = RESOURCE.build_history_event("second", 0, 1, RESOURCE.GuardProgress(), 0, stamp)
            old = RESOURCE.build_history_event("old", 0, 1, RESOURCE.GuardProgress(), 0, stamp - timedelta(days=1))
            segment = root / "history.v1.2026-12-11.000001.jsonl"
            legacy = root / "history.v1.previous.jsonl"
            expired = root / "history.v1.2026-12-10.000001.jsonl"
            segment.write_text(json.dumps(first.to_dict()) + "\ninvalid\n")
            legacy.write_text(json.dumps(second.to_dict()) + "\n" + json.dumps(old.to_dict()) + "\n")
            expired.write_text("ignored\n")

            def snapshot():
                return {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in root.iterdir()}

            before = snapshot()
            self.assertEqual(store.read_history_events("2026-12-11"), ((first, second), 1))
            self.assertEqual(snapshot(), before)

    def test_history_removes_expired_records_and_preserves_recent_legacy_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            today = date(2026, 12, 11)

            def legacy_row(age: int, name: str) -> dict[str, object]:
                day = today - timedelta(days=age)
                return {"timestamp": f"{day}T00:00:00.000Z", "run_id": name}

            legacy = root / "history.v1.jsonl"
            legacy.write_text(
                "\n".join(map(json.dumps, [legacy_row(30, "legacy-expired"), legacy_row(29, "legacy-retained")]))
                + "\n",
                encoding="utf-8",
            )
            expired_day = today - timedelta(days=30)
            expired_segment = root / f"history.v1.{expired_day}.000000.jsonl"
            expired_segment.write_text(json.dumps(legacy_row(30, "segment-expired")) + "\n", encoding="utf-8")

            event = RESOURCE.HistoryEvent(
                1, f"{today}T00:00:00.000Z", "today", "command_exit", 0, True, "normal", None, 300.0, 0, 0, 0, 1
            )
            store.append_history(event)
            self.assertEqual([row["run_id"] for row in read_history(root)], ["legacy-retained", "today"])
            self.assertFalse(legacy.exists())
            self.assertFalse(expired_segment.exists())

    def test_history_enforces_total_cap_and_rotates_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root, segment_bytes=350, max_bytes=600)
            for index, day in enumerate(("2026-12-10", "2026-12-11", "2026-12-11")):
                store.append_history(
                    RESOURCE.HistoryEvent(
                        1, f"{day}T00:00:00.000Z", str(index), "command_exit", 0, True, "normal", None, 1.0, 0, 0, 0, 0
                    )
                )
            segments = sorted(root.glob("history.v1.*.jsonl"))
            self.assertEqual([path.name.rsplit(".", 2)[1] for path in segments], ["000000", "000001"])
            self.assertLessEqual(sum(path.stat().st_size for path in segments), 600)
            self.assertEqual([row["run_id"] for row in read_history(root)], ["1", "2"])
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in segments))

    def test_active_and_guard_result_files_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            store.write_active(["/usr/bin/python3"], "running", "run-a", "now", pid=os.getpid())
            active = store.read_active()
            self.assertIsNotNone(active)
            assert active is not None
            self.assertEqual(active.executable, "python3")
            store.clear_active("other-run")
            self.assertIsNotNone(store.read_active())
            store.clear_active("run-a")
            self.assertIsNone(store.read_active())

            res_path = store.create_result_path()
            progress, missing = store.read_guard_result(res_path)
            self.assertTrue(missing)
            self.assertIsNone(progress.code)

            store.write_guard_result(res_path, RESOURCE.GuardProgress(code=7), structured=False)
            legacy_prog, missing = store.read_guard_result(res_path)
            self.assertFalse(missing)
            self.assertEqual(legacy_prog.code, 7)
            self.assertEqual(legacy_prog.reason, "legacy_result")


class GuardSubprocessTests(unittest.TestCase):
    def test_guard_preserves_failure_code_and_cleans_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            result = root / "result"
            inv = RESOURCE.GuardInvocation(
                command=("/bin/sh", "-c", "exit 7"),
                result_file=result,
                deadline=time.monotonic() + 1,
                run_id="direct",
                allow_immediate=False,
                process_group=None,
                structured_result=True,
            )
            outcome = RESOURCE.execute_guarded_command(
                inv, StaticNormalMetrics(1, "normal"), store, RESOURCE.SystemProcessAdapter(), RESOURCE.SystemClock(), os.environ
            )
            self.assertEqual(outcome.exit_code, 7)
            self.assertEqual(json.loads(result.read_text(encoding="ascii"))["code"], 7)
            self.assertFalse((root / "active.json").exists())

    def test_guard_preserves_argv_stdin_and_worker_environment(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.dict(os.environ, {"OMP_NUM_THREADS": "1", "CARGO_BUILD_JOBS": "9"}, clear=False):
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            output = root / "observed.json"
            incoming = root / "stdin"
            incoming.write_text("input with spaces\n", encoding="utf-8")
            code = (
                "import json,os,sys,pathlib;"
                "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
                "'arg':sys.argv[2],'stdin':sys.stdin.read(),"
                "'omp':os.environ['OMP_NUM_THREADS'],'cargo':os.environ['CARGO_BUILD_JOBS'],"
                "'nested':os.environ['RESOURCE_RUN_ACTIVE']}))"
            )
            old_stdin = os.dup(0)
            try:
                with incoming.open("rb") as stream:
                    os.dup2(stream.fileno(), 0)
                    inv = RESOURCE.GuardInvocation(
                        command=(sys.executable, "-c", code, str(output), "literal ; $() value"),
                        result_file=root / "result",
                        deadline=time.monotonic() + 2,
                        run_id="direct",
                        allow_immediate=False,
                        process_group=None,
                        structured_result=True,
                    )
                    outcome = RESOURCE.execute_guarded_command(
                        inv, StaticNormalMetrics(1, "normal"), store, RESOURCE.SystemProcessAdapter(), RESOURCE.SystemClock(), os.environ
                    )
            finally:
                os.dup2(old_stdin, 0)
                os.close(old_stdin)
            self.assertEqual(outcome.exit_code, 0)
            observed = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(
                observed,
                {
                    "arg": "literal ; $() value",
                    "stdin": "input with spaces\n",
                    "omp": "1",
                    "cargo": "2",
                    "nested": "1",
                },
            )

    def test_missing_and_non_executable_commands_have_shell_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            missing_inv = RESOURCE.GuardInvocation(
                command=(str(root / "missing"),),
                result_file=root / "missing-result",
                deadline=time.monotonic() + 1,
                run_id="m1",
                allow_immediate=False,
                process_group=None,
                structured_result=True,
            )
            self.assertEqual(
                RESOURCE.execute_guarded_command(
                    missing_inv,
                    StaticNormalMetrics(1, "normal"),
                    store,
                    RESOURCE.SystemProcessAdapter(),
                    RESOURCE.SystemClock(),
                    os.environ,
                ).exit_code,
                127,
            )
            blocked = root / "not-executable"
            blocked.write_text("text", encoding="utf-8")
            denied_inv = RESOURCE.GuardInvocation(
                command=(str(blocked),),
                result_file=root / "denied-result",
                deadline=time.monotonic() + 1,
                run_id="m2",
                allow_immediate=False,
                process_group=None,
                structured_result=True,
            )
            self.assertEqual(
                RESOURCE.execute_guarded_command(
                    denied_inv,
                    StaticNormalMetrics(1, "normal"),
                    store,
                    RESOURCE.SystemProcessAdapter(),
                    RESOURCE.SystemClock(),
                    os.environ,
                ).exit_code,
                126,
            )

    def test_guard_termination_reaches_direct_child(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum=signum):
                self.check_guard_child_signal(signum)

    def check_guard_child_signal(self, signum):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            inv = RESOURCE.GuardInvocation(
                command=("/bin/sleep", "30"),
                result_file=root / "result",
                deadline=time.monotonic() + 2,
                run_id="sig-child",
                allow_immediate=False,
                process_group=None,
                structured_result=True,
            )
            timer = threading.Timer(0.25, os.kill, args=(os.getpid(), signum))
            timer.start()
            try:
                outcome = RESOURCE.execute_guarded_command(
                    inv,
                    StaticNormalMetrics(1, "normal"),
                    store,
                    RESOURCE.SystemProcessAdapter(),
                    RESOURCE.SystemClock(),
                    os.environ,
                )
            finally:
                timer.cancel()
            self.assertEqual(outcome.exit_code, 128 + signum)
            self.assertEqual(outcome.progress.reason, "cancelled")
            result, missing = store.read_guard_result(inv.result_file)
            self.assertFalse(missing)
            self.assertEqual(result.code, 128 + signum)
            self.assertEqual(result.reason, "cancelled")

    def test_guard_termination_interrupts_memory_wait(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum=signum):
                self.check_guard_memory_wait_signal(signum)

    def check_guard_memory_wait_signal(self, signum):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            started = time.monotonic()
            inv = RESOURCE.GuardInvocation(
                command=("/usr/bin/true",),
                result_file=root / "result",
                deadline=started + 20,
                run_id="sig-wait",
                allow_immediate=False,
                process_group=None,
                structured_result=True,
            )
            timer = threading.Timer(0.1, os.kill, args=(os.getpid(), signum))
            timer.start()
            try:
                outcome = RESOURCE.execute_guarded_command(
                    inv,
                    StaticNormalMetrics(2, "warning"),
                    store,
                    RESOURCE.SystemProcessAdapter(),
                    RESOURCE.SystemClock(),
                    os.environ,
                )
            finally:
                timer.cancel()
            self.assertEqual(outcome.exit_code, 128 + signum)
            self.assertLess(time.monotonic() - started, 1.0)


class ResourceSemIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("sem") is None:
            self.skipTest("GNU sem not installed")
        # The suite can itself be admitted by the installed runner. Each
        # integration check uses its own temporary semaphore directory.
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("RESOURCE_RUN_ACTIVE", None)

    def assert_process_not_running(self, pid: int) -> None:
        deadline = time.monotonic() + 2
        state = ""
        while time.monotonic() < deadline:
            probe = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "state="],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            state = probe.stdout.strip()
            if probe.returncode != 0 or not state or state.startswith("Z"):
                return
            time.sleep(0.02)
        self.fail(f"process {pid} remained running with state {state}")

    def _normal_helper(
        self,
        root: Path,
        pause_before_running: bool = False,
        pause_before_waiting: bool = False,
        pressure: tuple[int | None, str] = (1, "normal"),
    ) -> Path:
        helper = root / "normal-pressure-resource-helper"
        store_setup = (
            "active_path=pathlib.Path(os.environ['RESOURCE_ACTIVE_FILE'])\n"
            "store=module.FileStateStore(active_path.parent, active_path)\n"
        )
        if pause_before_running:
            store_setup = (
                "active_path=pathlib.Path(os.environ['RESOURCE_ACTIVE_FILE'])\n"
                f"race_phase=pathlib.Path({str(root / 'before-running-metadata')!r})\n"
                "class DelayStore(module.FileStateStore):\n"
                "    def write_active(self,command,state,run_id,started_at,pid=None):\n"
                "        if state=='running': race_phase.write_text('reached');module.time.sleep(10)\n"
                "        return super().write_active(command,state,run_id,started_at,pid=pid)\n"
                "store=DelayStore(active_path.parent, active_path)\n"
            )
        elif pause_before_waiting:
            store_setup = (
                "active_path=pathlib.Path(os.environ['RESOURCE_ACTIVE_FILE'])\n"
                f"helper_pid=pathlib.Path({str(root / 'pre-metadata-helper-pid')!r})\n"
                f"race_phase=pathlib.Path({str(root / 'before-waiting-metadata')!r})\n"
                "helper_pid.write_text(str(os.getpid()))\n"
                "class DelayStore(module.FileStateStore):\n"
                "    def write_active(self,command,state,run_id,started_at,pid=None):\n"
                "        if state=='waiting_for_memory': race_phase.write_text('reached');module.time.sleep(10)\n"
                "        return super().write_active(command,state,run_id,started_at,pid=pid)\n"
                "store=DelayStore(active_path.parent, active_path)\n"
            )
        helper.write_text(
            "#!/usr/bin/env python3\n"
            "import importlib.util,os,pathlib,sys\n"
            "from importlib.machinery import SourceFileLoader\n"
            f"path={str(SCRIPT)!r}\n"
            "spec=importlib.util.spec_from_loader('resource_under_test',SourceFileLoader('resource_under_test',path))\n"
            "module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)\n"
            "class StaticMetrics(module.MacOSSysctlMetrics):\n"
            f"    def memory_pressure(self): return module.PressureReading{pressure!r}\n"
            + store_setup +
            "raise SystemExit(module.run_internal_guard(metrics=StaticMetrics(), store=store))\n",
            encoding="utf-8",
        )
        helper.chmod(0o700)
        return helper

    def test_two_cross_directory_jobs_share_one_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = self._normal_helper(root)
            log = root / "events"
            worker = root / "worker.sh"
            worker.write_text(
                "#!/bin/sh\nprintf 'start %s\\n' \"$1\" >> \"$2\"\nsleep 0.3\nprintf 'end %s\\n' \"$1\" >> \"$2\"\n",
                encoding="utf-8",
            )
            worker.chmod(0o700)
            launcher = root / "launch.py"
            launcher.write_text(
                "import importlib.util,pathlib,sys\n"
                "from importlib.machinery import SourceFileLoader\n"
                f"path={str(SCRIPT)!r}\n"
                "spec=importlib.util.spec_from_loader('resource_launcher',SourceFileLoader('resource_launcher',path))\n"
                "module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)\n"
                "class StaticMetrics(module.MacOSSysctlMetrics):\n"
                "    def memory_pressure(self): return module.PressureReading(1, 'normal')\n"
                "state_dir=pathlib.Path(sys.argv[1])\n"
                "store=module.FileStateStore(state_dir)\n"
                "runner=module.GnuSemSlotRunner(state_dir, store.active_file_path, helper_path=pathlib.Path(sys.argv[2]))\n"
                "raise SystemExit(module.main(['run','--wait-timeout','5','--',*sys.argv[3:]], store=store, slot_runner=runner, metrics=StaticMetrics()))\n",
                encoding="utf-8",
            )
            processes = []
            for name in ("a", "b"):
                cwd = root / name
                cwd.mkdir()
                processes.append(
                    subprocess.Popen(
                        [sys.executable, str(launcher), str(root / "state"), str(helper), str(worker), name, str(log)],
                        cwd=cwd,
                    )
                )
            self.assertEqual([process.wait() for process in processes], [0, 0])
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertIn(lines, (["start a", "end a", "start b", "end b"], ["start b", "end b", "start a", "end a"]))
            records = read_history(root / "state")
            history = json.dumps(records)
            self.assertEqual(len({record["run_id"] for record in records}), 2)
            self.assertTrue(all(record["command_started"] and record["reason"] == "command_exit" for record in records))
            self.assertNotIn(str(worker), history)
            self.assertNotIn(str(root), history)

    def test_cli_distinguishes_slot_timeout_memory_timeout_and_child_exit_75(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            marker = root / "must-not-start"
            command = ["/usr/bin/touch", str(marker)]
            helper = self._normal_helper(root)
            sem_home = root / "parallel"
            sem_home.mkdir(mode=0o700)
            holder_marker = root / "holder-ran"
            holder = subprocess.Popen(
                [
                    "sem", "--plain", "--fg", "--id", RESOURCE.SEMAPHORE_ID, "-j", "1",
                    f"touch {shlex.quote(str(holder_marker))} && sleep 4",
                ],
                env={**os.environ, "PARALLEL_HOME": str(sem_home)},
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 3
                while not holder_marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(holder_marker.exists())
                runner = RESOURCE.GnuSemSlotRunner(root, store.active_file_path, helper_path=helper)
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(
                        RESOURCE.main(
                            ["run", "--wait-timeout", "0", "--", *command],
                            store=store, slot_runner=runner, metrics=StaticNormalMetrics(1, "normal"),
                        ),
                        75,
                    )
                self.assertIn("shared slot wait timed out", err.getvalue())
            finally:
                holder.wait(timeout=6)

            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(
                    RESOURCE.main(
                        ["run", "--wait-timeout", "0", "--", *command],
                        store=store, slot_runner=runner, metrics=StaticNormalMetrics(2, "warning"),
                    ),
                    75,
                )
            self.assertIn("memory pressure is warning", err.getvalue())

            warn_runner = RESOURCE.GnuSemSlotRunner(
                root, store.active_file_path, helper_path=self._normal_helper(root, pressure=(2, "warning"))
            )
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(
                    RESOURCE.main(
                        ["run", "--wait-timeout", "1", "--", *command],
                        store=store, slot_runner=warn_runner, metrics=StaticNormalMetrics(1, "normal"),
                    ),
                    75,
                )
            self.assertIn("memory pressure is warning", err.getvalue())
            self.assertFalse(marker.exists())

            exit75_runner = RESOURCE.GnuSemSlotRunner(
                root, store.active_file_path, helper_path=self._normal_helper(root)
            )
            self.assertEqual(
                RESOURCE.main(
                    ["run", "--wait-timeout", "3", "--", "/bin/sh", "-c", "exit 75"],
                    store=store,
                    slot_runner=exit75_runner,
                    metrics=StaticNormalMetrics(1, "normal"),
                ),
                75,
            )
            records = read_history(root)
            self.assertEqual([r["reason"] for r in records], ["slot_timeout", "memory_timeout", "memory_timeout", "command_exit"])
            self.assertEqual([r["command_started"] for r in records], [False, False, False, True])
            self.assertGreaterEqual(records[0]["memory_wait_ms"], 0)
            self.assertIsNone(records[1]["slot_wait_ms"])
            self.assertIsNotNone(records[2]["slot_wait_ms"])
            self.assertGreater(records[2]["memory_wait_ms"], 0)
            self.assertEqual(records[2]["blocked_pressure"], "warning")

    def test_pre_slot_memory_wait_does_not_occupy_shared_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            marker = root / "other-job-ran"
            runner = RESOURCE.GnuSemSlotRunner(root, helper_path=self._normal_helper(root))

            class CheckingClock(FakeClock):
                def sleep(self, seconds):
                    self_outer.assertFalse(store.active_file_path.exists())
                    self_outer.assertFalse((root / "parallel").exists())
                    code = RESOURCE.main(
                        ["run", "--wait-timeout", "0", "--", "/usr/bin/touch", str(marker)],
                        store=store, slot_runner=runner, metrics=StaticNormalMetrics(1, "normal"),
                    )
                    self_outer.assertEqual(code, 0)
                    super().sleep(seconds)

            self_outer = self
            clock = CheckingClock()
            outcome = RESOURCE.run_heavy_command(
                ["/usr/bin/false"], 1.0, StaticNormalMetrics(2, "warning"), store, runner, clock,
                os.environ, install_signal_handlers=False,
            )
            self.assertTrue(marker.exists())
            self.assertEqual(outcome.event.reason, "memory_timeout")
            self.assertIsNone(outcome.event.slot_wait_ms)
            self.assertFalse(store.active_file_path.exists())

    def test_cancelled_waiter_does_not_strand_semaphore(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = {**os.environ, "PARALLEL_HOME": temporary.name}
        identifier = f"resource-cancel-test-{os.getpid()}"
        holder = subprocess.Popen(["sem", "--fg", "--id", identifier, "-j", "1", "/bin/sleep", "0.6"], env=environment)
        time.sleep(0.1)
        waiter = subprocess.Popen(
            ["sem", "--fg", "--id", identifier, "-j", "1", "/bin/sleep", "10"],
            start_new_session=True,
            env=environment,
        )
        time.sleep(0.15)
        os.killpg(waiter.pid, signal.SIGKILL)
        waiter.wait(timeout=2)
        self.assertEqual(holder.wait(timeout=2), 0)
        recovered = subprocess.run(
            ["sem", "--fg", "--id", identifier, "-j", "1", "/usr/bin/true"],
            timeout=2,
            env=environment,
        )
        self.assertEqual(recovered.returncode, 0)

    def test_outer_runner_cancellation_kills_command_group(self):
        self.check_outer_runner_cancellation(signal.SIGTERM)

    def test_outer_runner_sighup_cancels_and_cleans_result_file(self):
        self.check_outer_runner_cancellation(signal.SIGHUP)

    def check_outer_runner_cancellation(self, signum):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            helper = self._normal_helper(root)
            runner = RESOURCE.GnuSemSlotRunner(root, store.active_file_path, helper_path=helper)
            pids = root / "pids"
            command = ["/bin/sh", "-c", f"sleep 30 & echo $$ $! > {pids}; wait"]

            def cancel_when_started() -> None:
                deadline = time.monotonic() + 3
                while not pids.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                os.kill(os.getpid(), signum)

            canceller = threading.Thread(target=cancel_when_started, daemon=True)
            canceller.start()
            try:
                returncode = RESOURCE.main(
                    ["run", "--wait-timeout", "5", "--", *command],
                    store=store,
                    slot_runner=runner,
                    metrics=StaticNormalMetrics(1, "normal"),
                )
            finally:
                canceller.join(timeout=1)
            self.assertEqual(returncode, 128 + signum)
            shell_pid, sleep_pid = map(int, pids.read_text(encoding="utf-8").split())
            for pid in (shell_pid, sleep_pid):
                self.assert_process_not_running(pid)
            recovered = subprocess.run(
                ["sem", "--fg", "--id", RESOURCE.SEMAPHORE_ID, "-j", "1", "/usr/bin/true"],
                timeout=2,
                env={**os.environ, "PARALLEL_HOME": str(root / "parallel")},
            )
            self.assertEqual(recovered.returncode, 0)
            self.assertFalse(list(root.glob("result.*")))
            self.assertFalse(store.active_file_path.exists())
            (record,) = read_history(root)
            self.assertEqual(record["reason"], "cancelled")
            self.assertTrue(record["command_started"])

    def test_cancellation_during_spawn_metadata_gap_cannot_orphan_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            helper = self._normal_helper(root, pause_before_running=True)
            runner = RESOURCE.GnuSemSlotRunner(root, store.active_file_path, helper_path=helper)
            pids = root / "race-pids"
            phase = root / "before-running-metadata"

            def cancel_in_gap() -> None:
                deadline = time.monotonic() + 3
                while (not phase.exists() or not pids.exists()) and time.monotonic() < deadline:
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGTERM)

            canceller = threading.Thread(target=cancel_in_gap, daemon=True)
            canceller.start()
            try:
                returncode = RESOURCE.main(
                    ["run", "--wait-timeout", "5", "--", "/bin/sh", "-c", f"sleep 30 & echo $$ $! > {pids}; wait"],
                    store=store,
                    slot_runner=runner,
                    metrics=StaticNormalMetrics(1, "normal"),
                )
            finally:
                canceller.join(timeout=1)
            self.assertTrue(phase.exists(), "test must cancel in the spawn/metadata gap")
            self.assertEqual(returncode, 128 + signal.SIGTERM)
            self.assertTrue(pids.exists(), "target must start before the delayed metadata write")
            shell_pid, sleep_pid = map(int, pids.read_text(encoding="utf-8").split())
            for pid in (shell_pid, sleep_pid):
                self.assert_process_not_running(pid)

    def test_cancellation_before_waiting_metadata_cannot_leave_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RESOURCE.FileStateStore(root)
            helper = self._normal_helper(root, pause_before_waiting=True)
            runner = RESOURCE.GnuSemSlotRunner(root, store.active_file_path, helper_path=helper)
            phase = root / "before-waiting-metadata"
            target_marker = root / "target-ran"

            def cancel_before_metadata() -> None:
                deadline = time.monotonic() + 3
                while not phase.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGTERM)

            canceller = threading.Thread(target=cancel_before_metadata, daemon=True)
            canceller.start()
            try:
                returncode = RESOURCE.main(
                    ["run", "--wait-timeout", "5", "--", "/usr/bin/touch", str(target_marker)],
                    store=store,
                    slot_runner=runner,
                    metrics=StaticNormalMetrics(1, "normal"),
                )
            finally:
                canceller.join(timeout=1)
            self.assertTrue(phase.exists(), "test must cancel before waiting metadata is written")
            self.assertEqual(returncode, 128 + signal.SIGTERM)
            self.assertFalse(target_marker.exists())
            helper_pid = int((root / "pre-metadata-helper-pid").read_text(encoding="utf-8"))
            self.assert_process_not_running(helper_pid)


class RustPythonCompatibilityTests(unittest.TestCase):
    """Black-box compatibility checks for a separately built Rust replacement."""

    def setUp(self) -> None:
        self.rust = ROOT / "target" / "release" / "resource"
        if not (self.rust.is_file() and os.access(self.rust, os.X_OK)):
            self.skipTest("Rust binary target/release/resource is not built")
        if shutil.which("sem") is None:
            self.skipTest("GNU sem not installed")

    def _env(self, home: Path) -> dict[str, str]:
        # Do not mutate the suite's own admission marker: only children run
        # against this private HOME without it.
        environment = {
            key: value for key, value in os.environ.items()
            if key not in ("RESOURCE_RUN_ACTIVE", "PARALLEL_HOME")
        }
        environment["HOME"] = str(home)
        return environment

    def _state(self, home: Path) -> Path:
        return home / "Library" / "Caches" / "resource-runner"

    def _command(self, implementation: str) -> list[str]:
        return [str(self.rust)] if implementation == "rust" else [sys.executable, str(SCRIPT)]

    def _status(self, implementation: str, environment: dict[str, str]) -> dict[str, object]:
        result = subprocess.run(
            [*self._command(implementation), "status", "--fast", "--json"],
            env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        parsed = json.loads(result.stdout)
        self.assertIsInstance(parsed, dict)
        return parsed

    def _require_normal_pressure(self, environment: dict[str, str]) -> None:
        status = self._status("rust", environment)
        memory = status.get("memory")
        if not isinstance(memory, dict) or memory.get("pressure") != "normal":
            self.skipTest("live memory pressure is not normal; run admission cannot be deterministic")

    def _run(
        self, implementation: str, environment: dict[str, str], *command: str, timeout: float = 8,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self._command(implementation), "run", "--wait-timeout", "4", "--", *command],
            env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )

    def _queue(self, environment: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
        result = subprocess.run(
            [str(self.rust), "queue", "--json"], env=environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIsInstance(payload, dict)
        return result, payload

    def _diagnostics(self, environment: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
        result = subprocess.run(
            [str(self.rust), "diagnostics", "--json"], env=environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIsInstance(payload, dict)
        self.assertIsInstance(payload.get("events"), list)
        return result, payload

    def test_status_and_history_are_read_only_and_keep_cli_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir()
            environment = self._env(home)
            for implementation in ("python", "rust"):
                state = self._state(home)
                self.assertFalse(state.exists())
                status = self._status(implementation, environment)
                self.assertEqual(set(status), {"timestamp", "admission", "memory", "cpu", "runner"})
                history = subprocess.run(
                    [*self._command(implementation), "history", "--json"], env=environment,
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
                )
                self.assertEqual(history.returncode, 0, history.stderr)
                summary = json.loads(history.stdout)
                self.assertEqual(summary["total_runs"], 0)
                self.assertFalse(state.exists(), f"{implementation} query created state")

    def test_rust_python_and_rust_rust_share_slot_and_active_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            environment = self._env(home)
            self._require_normal_pressure(environment)
            log = root / "events"
            worker = root / "worker.sh"
            worker.write_text(
                "#!/bin/sh\nprintf 'start %s\\n' \"$1\" >> \"$2\"\nsleep 0.35\nprintf 'end %s\\n' \"$1\" >> \"$2\"\n",
                encoding="utf-8",
            )
            worker.chmod(0o700)

            active = self._state(home) / "active.json"
            for owner, waiter in (("rust", "python"), ("python", "rust")):
                first = subprocess.Popen(
                    [*self._command(owner), "run", "--wait-timeout", "4", "--", str(worker), owner, str(log)],
                    env=environment,
                )
                deadline = time.monotonic() + 3
                while not log.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(active.exists())
                self.assertEqual(active.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(active.read_text())["state"], "running")
                self.assertFalse(self._status(waiter, environment)["admission"]["heavy_job_allowed"])
                second = self._run(waiter, environment, str(worker), waiter, str(log))
                self.assertEqual(first.wait(timeout=6), 0)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertEqual(log.read_text().splitlines(),
                    [f"start {owner}", f"end {owner}", f"start {waiter}", f"end {waiter}"])
                log.unlink()

            processes = [
                subprocess.Popen(
                    [*self._command("rust"), "run", "--wait-timeout", "4", "--", str(worker), name, str(log)],
                    env=environment,
                ) for name in ("one", "two")
            ]
            self.assertEqual([process.wait(timeout=6) for process in processes], [0, 0])
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertIn(lines, (["start one", "end one", "start two", "end two"], ["start two", "end two", "start one", "end one"]))
            self.assertFalse(active.exists())

    def test_rust_command_io_worker_limits_and_nested_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            env = self._env(home)
            self._require_normal_pressure(env)
            env.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="8", PARALLEL_HOME="caller-value")
            check = (
                "import os,sys; "
                "assert sys.argv[1:] == ['a b', '\ud55c\uae00', '--fast', '$x']; "
                "assert os.environ['RESOURCE_RUN_ACTIVE']=='1'; "
                "assert os.environ['PARALLEL_HOME']=='caller-value'; "
                "assert os.environ['OMP_NUM_THREADS']=='1'; "
                "assert os.environ['OPENBLAS_NUM_THREADS']=='2'; "
                "assert 'RESOURCE_RESULT_FILE' not in os.environ; "
                "sys.stdout.write(sys.stdin.read()); sys.stderr.write('child-stderr')"
            )
            result = subprocess.run(
                [str(self.rust), "run", "--", sys.executable, "-c", check, "a b", "\ud55c\uae00", "--fast", "$x"],
                input="child-stdin", text=True, capture_output=True, env=env, timeout=8,
            )
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "child-stdin", "child-stderr"))
            nested = self._run("rust", env, str(self.rust), "run", "--", "/usr/bin/true")
            self.assertEqual(nested.returncode, 64)
            self.assertIn("nested", nested.stderr)
            for value in ("nan", "inf", "-0.1"):
                rejected = subprocess.run(
                    [str(self.rust), "run", "--wait-timeout", value, "--", "/usr/bin/true"],
                    env=env, capture_output=True, timeout=5,
                )
                self.assertEqual(rejected.returncode, 2)
            records = read_history(self._state(home))
            self.assertEqual(len(records), 2)
            self.assertEqual([r["exit_code"] for r in records], [0, 64])
            self.assertTrue(all(r["command_started"] for r in records))

    def test_rust_profiles_report_default_and_explicit_timeouts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir()
            environment = self._env(home)
            self._require_normal_pressure(environment)

            expected_timeouts: dict[str, int | None] = {
                "default": 300,
                "interactive": 900,
                "batch": 1800,
                "quick": 5,
                "background": None,
            }
            for profile, timeout_seconds in expected_timeouts.items():
                arguments = [str(self.rust), "run"]
                if profile != "default":
                    arguments.extend(["--profile", profile])
                result = subprocess.run(
                    [*arguments, "--", "/usr/bin/true"], env=environment, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                _, diagnostics = self._diagnostics(environment)
                events = diagnostics["events"]
                self.assertIsInstance(events, list)
                self.assertTrue(events)
                event = events[0]
                self.assertIsInstance(event, dict)
                self.assertEqual(event["profile"], profile)
                self.assertEqual(event["timeout_seconds"], timeout_seconds)
                self.assertEqual(event["exit_code"], 0)
                self.assertFalse(event["coalesced"])

            explicit = subprocess.run(
                [str(self.rust), "run", "--profile", "quick", "--wait-timeout", "4", "--", "/usr/bin/true"],
                env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8,
            )
            self.assertEqual(explicit.returncode, 0, explicit.stderr)
            _, diagnostics = self._diagnostics(environment)
            events = diagnostics["events"]
            self.assertIsInstance(events, list)
            self.assertTrue(events)
            event = events[0]
            self.assertIsInstance(event, dict)
            self.assertEqual(event["profile"], "quick")
            self.assertEqual(event["timeout_seconds"], 4)

            started = home / "background-holder-started"
            holder = subprocess.Popen(
                [str(self.rust), "run", "--wait-timeout", "4", "--", "/bin/sh", "-c",
                 'touch "$1"; sleep 0.35', "sh", str(started)],
                env=environment,
            )
            deadline = time.monotonic() + 3
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(started.exists())
            background = subprocess.run(
                [str(self.rust), "run", "--profile", "background", "--", "/usr/bin/true"],
                env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8,
            )
            self.assertEqual(holder.wait(timeout=3), 0)
            self.assertEqual(background.returncode, 0, background.stderr)

            rejected = subprocess.run(
                [str(self.rust), "run", "--profile", "interactive", "--coalesce-key", "not-background", "--", "/usr/bin/true"],
                env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            )
            self.assertEqual(rejected.returncode, 2)

    def test_rust_background_coalescing_and_queue_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            environment = self._env(home)
            self._require_normal_pressure(environment)
            key = "opaque-coalesce-key"
            secret = "queue-must-not-disclose-this-argument"
            starts = root / "starts"
            marker = root / "started"
            command = ["/bin/sh", "-c", 'touch "$1"; printf x >> "$2"; sleep 0.9; exit 42', "sh",
                       str(marker), str(starts), secret]

            leader = subprocess.Popen(
                [str(self.rust), "run", "--profile", "background", "--coalesce-key", key, "--", *command],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 3
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists(), "coalesced leader did not start")

            independent = subprocess.run(
                [str(self.rust), "run", "--wait-timeout", "0.08", "--", "/usr/bin/true"],
                env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            )
            self.assertEqual(independent.returncode, 75, independent.stderr)
            other_key = subprocess.run(
                [str(self.rust), "run", "--profile", "background", "--wait-timeout", "0.08",
                 "--coalesce-key", "different-opaque-key", "--", "/usr/bin/true"],
                env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            )
            self.assertEqual(other_key.returncode, 75, other_key.stderr)
            duplicate = subprocess.Popen(
                [str(self.rust), "run", "--profile", "background", "--coalesce-key", key, "--", "/usr/bin/false"],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.05)
            state = self._state(home)
            before_query = {path: path.read_bytes() for path in state.iterdir() if path.is_file()}
            queue_result, queue = self._queue(environment)
            diagnostics_result, diagnostics = self._diagnostics(environment)
            after_query = {path: path.read_bytes() for path in state.iterdir() if path.is_file()}
            self.assertEqual(before_query, after_query, "queue or diagnostics query wrote state")
            self.assertIn("waiting", queue)
            self.assertIn("running", queue)
            self.assertEqual(queue["waiting"], [])
            self.assertIsInstance(queue["running"], dict)
            self.assertEqual(queue["running"]["followers"], 1)
            for data in before_query.values():
                self.assertNotIn(key.encode(), data)
                self.assertNotIn(secret.encode(), data)
            for output in (queue_result.stdout, diagnostics_result.stdout, json.dumps(diagnostics)):
                self.assertNotIn(key, output)
                self.assertNotIn(secret, output)

            self.assertEqual(leader.wait(timeout=4), 42)
            self.assertEqual(duplicate.wait(timeout=4), 42)
            self.assertEqual(starts.read_text(encoding="utf-8"), "x")
            records = read_history(self._state(home))
            self.assertEqual(sorted(record["exit_code"] for record in records), [42, 75, 75])
            _, diagnostics = self._diagnostics(environment)
            shared = [event for event in diagnostics["events"] if event["coalesced"]]
            self.assertEqual([event["exit_code"] for event in shared], [42])
            self.assertNotIn(key, json.dumps(diagnostics))
            self.assertNotIn(secret, json.dumps(diagnostics))
            _, final_queue = self._queue(environment)
            self.assertEqual(final_queue["waiting"], [])
            self.assertIsNone(final_queue["running"])

            next_marker = root / "next-started"
            holder = subprocess.Popen(
                [str(self.rust), "run", "--profile", "background", "--", "/bin/sh", "-c",
                 'touch "$1"; sleep 0.35', "sh", str(next_marker)],
                env=environment,
            )
            deadline = time.monotonic() + 3
            while not next_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(next_marker.exists())
            waiter = subprocess.Popen(
                [str(self.rust), "run", "--profile", "quick", "--", "/usr/bin/true"],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(0.05)
            _, queued = self._queue(environment)
            self.assertIsInstance(queued["running"], dict)
            self.assertIsInstance(queued["waiting"], list)
            self.assertEqual(len(queued["waiting"]), 1)
            waiting = queued["waiting"][0]
            self.assertIsInstance(waiting, dict)
            self.assertEqual(waiting["profile"], "quick")
            self.assertEqual(waiting["position"], 1)
            self.assertIn("run_id", waiting)
            self.assertEqual(holder.wait(timeout=3), 0)
            self.assertEqual(waiter.wait(timeout=3), 0)

    def test_rust_queue_fifo_and_manual_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            env = self._env(home)
            self._require_normal_pressure(env)
            self.assertEqual(self._queue(env)[1]["waiting"], [])
            self.assertEqual(self._diagnostics(env)[1]["events"], [])
            state = self._state(home)
            self.assertFalse(state.exists())
            base = state / "parallel" / "semaphores"
            base.mkdir(parents=True)
            output = home / "execution-order"
            jobs = []
            # Hold the same metadata lock GNU sem uses, with no third worker.
            with (base / f"id-{RESOURCE.SEMAPHORE_ID}.lock").open("wb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for profile in ["interactive", "batch"]:
                    jobs.append(subprocess.Popen(
                        [str(self.rust), "run", "--profile", profile, "--wait-timeout", "5", "--",
                         "/bin/sh", "-c", 'echo "$1" >> "$2"', "sh", profile, str(output)],
                        env=env,
                    ))
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        pending = self._queue(env)[1]["waiting"]
                        if len(pending) == len(jobs):
                            break
                        time.sleep(0.01)
                    self.assertEqual(len(pending), len(jobs))
                self.assertEqual([row["profile"] for row in pending], ["interactive", "batch"])
                self.assertFalse(output.exists())
                promote = subprocess.run(
                    [str(self.rust), "queue", "--promote", pending[-1]["run_id"], "--json"],
                    env=env, capture_output=True, text=True, timeout=2, check=True,
                )
                self.assertEqual(json.loads(promote.stdout)["waiting"][0]["profile"], "batch")
            for job in jobs:
                self.assertEqual(job.wait(timeout=6), 0)
            self.assertEqual(output.read_text().splitlines(), ["batch", "interactive"])
            self.assertEqual(self._queue(env)[1]["waiting"], [])
            for path in [*state.glob("queue.*"), *state.glob("diagnostics.*")]:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(all(RESOURCE.parse_history_event_line(json.dumps(e)) is not None
                                for e in read_history(state)))

    def test_rust_cancel_waiter_preserves_owner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            env = self._env(home)
            self._require_normal_pressure(env)
            mark = home / "started"
            cmd = [str(self.rust), "run", "--wait-timeout", "3", "--"]
            owner = subprocess.Popen([*cmd, "/bin/sh", "-c", 'touch "$1"; sleep 1', "sh", str(mark)], env=env)
            deadline = time.monotonic() + 3
            while not mark.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(mark.exists())
            waiter = subprocess.Popen([*cmd, "/usr/bin/false"], env=env)
            time.sleep(0.1)
            waiter.send_signal(signal.SIGHUP)
            self.assertEqual(waiter.wait(timeout=2), 129)
            self.assertTrue((self._state(home) / "active.json").exists())
            self.assertEqual(owner.wait(timeout=3), 0)
            self.assertEqual(self._run("rust", env, "/usr/bin/true").returncode, 0)
            records = read_history(self._state(home))
            self.assertEqual(records[0]["reason"], "cancelled")
            self.assertFalse(records[0]["command_started"])

    def test_exit_codes_privacy_and_guard_protocol_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            environment = self._env(home)
            self._require_normal_pressure(environment)
            secret = "cross-runtime-private-argument"
            holder_marker = root / "holder-started"
            holder = subprocess.Popen(
                [str(self.rust), "run", "--wait-timeout", "4", "--", "/bin/sh", "-c",
                 f"touch {shlex.quote(str(holder_marker))}; sleep 3"],
                env=environment,
            )
            deadline = time.monotonic() + 3
            while not holder_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(holder_marker.exists())
            slot_timeout = subprocess.run(
                [str(self.rust), "run", "--wait-timeout", "0", "--", "/usr/bin/true"],
                env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            )
            self.assertEqual(slot_timeout.returncode, 75, slot_timeout.stderr)
            self.assertIn("reason=slot_timeout exit=75 started=no", slot_timeout.stderr)
            self.assertEqual(slot_timeout.stdout, "")
            self.assertEqual(holder.wait(timeout=5), 0)
            for code in (75, 126, 127):
                if code == 75:
                    command = ["/bin/sh", "-c", "exit 75", secret]
                elif code == 126:
                    blocked = root / "not-executable"
                    blocked.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    blocked.chmod(0o600)
                    command = [str(blocked)]
                else:
                    command = [str(root / "missing-command")]
                result = self._run("rust", environment, *command)
                self.assertEqual(result.returncode, code, result.stderr)
                reason = "command_exit" if code == 75 else "spawn_error"
                started = "yes" if code == 75 else "no"
                self.assertIn(f"reason={reason} exit={code} started={started}", result.stderr)
                self.assertNotIn(secret, result.stderr)
                self.assertNotIn(str(root), result.stderr)

            history_paths = sorted(self._state(home).glob("history.v1.*.jsonl"))
            raw_history = "\n".join(path.read_text(encoding="utf-8") for path in history_paths)
            self.assertNotIn(secret, raw_history)
            records = [json.loads(line) for line in raw_history.splitlines()]
            timeout_reasons = [record["reason"] for record in records if record["exit_code"] == 75]
            self.assertIn("slot_timeout", timeout_reasons)
            self.assertIn("command_exit", timeout_reasons)
            before = {path: path.read_bytes() for path in history_paths}
            history = subprocess.run(
                [str(self.rust), "history", "--json"], env=environment, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            )
            self.assertEqual(history.returncode, 0, history.stderr)
            self.assertEqual(before, {path: path.read_bytes() for path in history_paths})

            # Python's existing semaphore wrapper may invoke a newly installed
            # Rust guard. Exercise both legacy integer and v1 JSON results.
            guard_env = dict(environment)
            guard_env.update({
                "RESOURCE_COMMAND_JSON": json.dumps(["/bin/sh", "-c", "exit 75"]),
                "RESOURCE_RESULT_FILE": str(root / "guard-result"),
                "RESOURCE_DEADLINE": str(time.monotonic() + 3),
                "RESOURCE_RUN_ID": "0" * 32,
                "RESOURCE_ALLOW_IMMEDIATE": "1",
                "RESOURCE_ACTIVE_FILE": str(self._state(home) / "active.json"),
                "RESOURCE_SEM_PGID": str(os.getpgrp()),
            })
            legacy = subprocess.run([str(self.rust), "_guard-exec"], env=guard_env, timeout=5)
            self.assertEqual(legacy.returncode, 75)
            guard_env["RESOURCE_RESULT_VERSION"] = "1"
            structured = subprocess.run([str(self.rust), "_guard-exec"], env=guard_env, timeout=5)
            self.assertEqual(structured.returncode, 75)
            result_payload = json.loads((root / "guard-result").read_text(encoding="utf-8"))
            self.assertEqual(result_payload["code"], 75)
            self.assertEqual(result_payload["reason"], "command_exit")

    def test_all_cancellation_signals_kill_group_and_allow_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            environment = self._env(home)
            self._require_normal_pressure(environment)
            for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                with self.subTest(signal=signum):
                    pids = root / f"pids-{signum}"
                    command = ["/bin/sh", "-c", f"sleep 30 & echo $$ $! > {shlex.quote(str(pids))}; wait"]
                    process = subprocess.Popen(
                        [str(self.rust), "run", "--wait-timeout", "4", "--", *command], env=environment,
                        start_new_session=True,
                    )
                    deadline = time.monotonic() + 3
                    while not pids.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(pids.exists(), "child did not start")
                    os.killpg(process.pid, signum)
                    self.assertEqual(process.wait(timeout=5), 128 + signum)
                    for pid in map(int, pids.read_text(encoding="utf-8").split()):
                        probe = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "state="], text=True, stdout=subprocess.PIPE)
                        self.assertTrue(probe.returncode != 0 or not probe.stdout.strip() or probe.stdout.strip().startswith("Z"))
                    self.assertEqual(self._run("rust", environment, "/usr/bin/true").returncode, 0)


if __name__ == "__main__":
    unittest.main()
