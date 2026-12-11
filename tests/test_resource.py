import importlib.util
from importlib.machinery import SourceFileLoader
from contextlib import redirect_stderr, redirect_stdout
import io
from datetime import date, timedelta
import json
import os
from pathlib import Path
import signal
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "resource"
SPEC = importlib.util.spec_from_loader("managed_resource_cli", SourceFileLoader("managed_resource_cli", str(SCRIPT)))
RESOURCE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RESOURCE)


def read_history(root):
    return [json.loads(line) for path in sorted(root.glob("history.v1.*.jsonl"))
            for line in path.read_text().splitlines()]


class ResourceUnitTests(unittest.TestCase):
    def test_fast_status_skips_sampling_and_preserves_admission_and_json_shape(self):
        active = {"pid": 123, "executable": "build", "state": "running", "started_at": "now"}
        scenarios = [((1, "normal"), None), ((2, "warning"), None), ((4, "critical"), None),
                     ((None, "unknown"), None), ((1, "normal"), active)]
        for pressure, runner in scenarios:
            with self.subTest(pressure=pressure, active=runner is not None), \
                 mock.patch.object(RESOURCE, "memory_pressure", return_value=pressure), \
                 mock.patch.object(RESOURCE, "_read_active", return_value=runner), \
                 mock.patch.object(RESOURCE, "swap_used_bytes", return_value=1024), \
                 mock.patch.object(RESOURCE, "swap_activity", return_value={"swapouts_per_second": 0}) as sampler:
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(RESOURCE.main(["status", "--fast", "--json"]), 0)
                sampler.assert_not_called()
                fast = json.loads(output.getvalue())
                regular = RESOURCE.status_snapshot()
                sampler.assert_called_once_with(0.35)
                self.assertEqual(fast["admission"], regular["admission"])
                self.assertEqual(fast["runner"], regular["runner"])
                self.assertEqual(fast.keys(), regular.keys())
                self.assertIsNone(fast["memory"]["swap_activity"])
                regular["memory"]["swap_activity"] = None
                self.assertEqual(fast["memory"], regular["memory"])

    def test_status_uses_pressure_not_absolute_swap_for_admission(self):
        with mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")), \
             mock.patch.object(RESOURCE, "swap_used_bytes", return_value=99 * 1024**3), \
             mock.patch.object(RESOURCE, "swap_activity", return_value={"swapouts_per_second": 0.0}), \
             mock.patch.object(RESOURCE, "_read_active", return_value=None), \
             mock.patch.object(RESOURCE.os, "getloadavg", return_value=(1.0, 2.0, 3.0)), \
             mock.patch.object(RESOURCE.os, "cpu_count", return_value=11):
            status = RESOURCE.status_snapshot(0)
        self.assertTrue(status["admission"]["heavy_job_allowed"])
        self.assertEqual(status["memory"]["swap_used_bytes"], 99 * 1024**3)

    def test_warning_and_unknown_block_admission(self):
        for reading in ((2, "warning"), (None, "unknown")):
            with self.subTest(reading=reading), \
                 mock.patch.object(RESOURCE, "memory_pressure", return_value=reading), \
                 mock.patch.object(RESOURCE, "swap_used_bytes", return_value=None), \
                 mock.patch.object(RESOURCE, "swap_activity", return_value=None), \
                 mock.patch.object(RESOURCE, "_read_active", return_value=None):
                self.assertFalse(RESOURCE.status_snapshot(0)["admission"]["heavy_job_allowed"])

    def test_active_runner_occupies_slot_even_when_memory_is_normal(self):
        active = {"pid": 123, "executable": "build", "state": "running", "started_at": "now"}
        with mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")), \
             mock.patch.object(RESOURCE, "swap_used_bytes", return_value=0), \
             mock.patch.object(RESOURCE, "swap_activity", return_value=None), \
             mock.patch.object(RESOURCE, "_read_active", return_value=active):
            admission = RESOURCE.status_snapshot(0)["admission"]
        self.assertFalse(admission["heavy_job_allowed"])
        self.assertTrue(admission["memory_allows_start"])
        self.assertEqual(admission["reason"], "heavy_slot_occupied")

    def test_worker_limits_preserve_stricter_values_and_clip_larger(self):
        helper_environment = {
            "OMP_NUM_THREADS": "1", "CARGO_BUILD_JOBS": "8",
            "PARALLEL_HOME": "/forced/shared",
            "RESOURCE_CALLER_PARALLEL_HOME_SET": "1",
            "RESOURCE_CALLER_PARALLEL_HOME": "/caller/original",
            "RESOURCE_RUN_ID": "internal",
        }
        with mock.patch.dict(os.environ, helper_environment, clear=False):
            environment = RESOURCE._limited_environment()
        self.assertEqual(environment["OMP_NUM_THREADS"], "1")
        self.assertEqual(environment["CARGO_BUILD_JOBS"], "2")
        self.assertEqual(environment["OPENBLAS_NUM_THREADS"], "2")
        self.assertEqual(environment["RESOURCE_RUN_ACTIVE"], "1")
        self.assertEqual(environment["PARALLEL_HOME"], "/caller/original")
        self.assertNotIn("RESOURCE_RUN_ID", environment)

    def test_guard_preserves_failure_code_and_cleans_metadata(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")):
            result = Path(directory) / "result"
            code = RESOURCE.guard_execute(["/bin/sh", "-c", "exit 7"], time.monotonic() + 1, result)
            self.assertEqual(code, 7)
            self.assertEqual(json.loads(result.read_text())["code"], 7)
            self.assertFalse((Path(directory) / "active.json").exists())

    def test_guard_can_return_legacy_integer_to_queued_caller(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")):
            result = Path(directory) / "result"
            code = RESOURCE.guard_execute(
                ["/bin/sh", "-c", "exit 7"], time.monotonic() + 1, result, structured_result=False,
            )
            self.assertEqual(code, 7)
            self.assertEqual(result.read_text(), "7")

    def test_guard_preserves_argv_stdin_and_worker_environment(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")), \
             mock.patch.dict(os.environ, {"OMP_NUM_THREADS": "1", "CARGO_BUILD_JOBS": "9"}, clear=False):
            root = Path(directory)
            output = root / "observed.json"
            incoming = root / "stdin"
            incoming.write_text("input with spaces\n")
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
                    result = root / "result"
                    returncode = RESOURCE.guard_execute(
                        ["/usr/bin/python3", "-c", code, str(output), "literal ; $() value"],
                        time.monotonic() + 2,
                        result,
                    )
            finally:
                os.dup2(old_stdin, 0)
                os.close(old_stdin)
            self.assertEqual(returncode, 0)
            observed = json.loads(output.read_text())
            self.assertEqual(observed, {
                "arg": "literal ; $() value", "stdin": "input with spaces\n",
                "omp": "1", "cargo": "2", "nested": "1",
            })

    def test_missing_and_non_executable_commands_have_shell_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")):
            root = Path(directory)
            missing_result = root / "missing-result"
            self.assertEqual(
                RESOURCE.guard_execute([str(root / "missing")], time.monotonic() + 1, missing_result),
                127,
            )
            blocked = root / "not-executable"
            blocked.write_text("text")
            denied_result = root / "denied-result"
            self.assertEqual(
                RESOURCE.guard_execute([str(blocked)], time.monotonic() + 1, denied_result),
                126,
            )

    def test_guard_timeout_does_not_start_command(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(2, "warning")):
            marker = Path(directory) / "must-not-exist"
            result = Path(directory) / "result"
            code = RESOURCE.guard_execute(["/usr/bin/touch", str(marker)], time.monotonic(), result)
            self.assertEqual(code, 75)
            self.assertFalse(marker.exists())
            record = json.loads(result.read_text())
            self.assertEqual(record["reason"], "memory_timeout")
            self.assertEqual(record["blocked_pressure"], "warning")

    def test_history_removes_expired_records_and_preserves_recent_legacy_records(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)):
            root = Path(directory)
            today = date(2026, 12, 11)
            def event(age, name):
                day = today - timedelta(days=age)
                return {"timestamp": f"{day}T00:00:00.000Z", "run_id": name}

            legacy = root / "history.v1.jsonl"
            legacy.write_text("\n".join(map(json.dumps, [event(30, "legacy-expired"), event(29, "legacy-retained")])) + "\n")
            expired_day = today - timedelta(days=30)
            expired_segment = root / f"history.v1.{expired_day}.000000.jsonl"
            expired_segment.write_text(json.dumps(event(30, "segment-expired")) + "\n")
            RESOURCE._append_history(event(0, "today"))
            self.assertEqual([row["run_id"] for row in read_history(root)], ["legacy-retained", "today"])
            self.assertFalse(legacy.exists())
            self.assertFalse(expired_segment.exists())

    def test_history_enforces_total_cap_and_rotates_segments(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "HISTORY_SEGMENT_BYTES", 80), \
             mock.patch.object(RESOURCE, "HISTORY_MAX_BYTES", 130):
            root = Path(directory)
            for index, day in enumerate(("2026-12-10", "2026-12-11", "2026-12-11")):
                RESOURCE._append_history({"timestamp": f"{day}T00:00:00.000Z", "run_id": str(index)})
            segments = sorted(root.glob("history.v1.*.jsonl"))
            self.assertEqual([path.name.rsplit(".", 2)[1] for path in segments], ["000000", "000001"])
            self.assertLessEqual(sum(path.stat().st_size for path in segments), 130)
            self.assertEqual([row["run_id"] for row in read_history(root)], ["1", "2"])
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in segments))

    def test_history_write_failure_does_not_change_command_result(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)):
            submitted = time.monotonic()
            result = {"code": 7, "reason": "command_exit", "started": submitted, "decided": submitted}
            with mock.patch.object(RESOURCE, "_append_history", side_effect=OSError), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(RESOURCE._finish_run("third", submitted, 300, result), 7)
            self.assertIn("could not write local run history", err.getvalue())

    def test_expired_total_wait_blocks_normal_pressure_but_zero_allows_immediate(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")):
            root = Path(directory)
            blocked_marker = root / "blocked"
            self.assertEqual(
                RESOURCE.guard_execute(
                    ["/usr/bin/touch", str(blocked_marker)], time.monotonic() - 1, root / "expired",
                ),
                75,
            )
            self.assertFalse(blocked_marker.exists())
            allowed_marker = root / "allowed"
            self.assertEqual(
                RESOURCE.guard_execute(
                    ["/usr/bin/touch", str(allowed_marker)], time.monotonic() - 1,
                    root / "immediate", allow_immediate=True,
                ),
                0,
            )
            self.assertTrue(allowed_marker.exists())

    def test_nested_runner_is_rejected_before_semaphore(self):
        with mock.patch.dict(os.environ, {"RESOURCE_RUN_ACTIVE": "1"}):
            self.assertEqual(RESOURCE.run_heavy(["/usr/bin/true"], 1), 64)

    def test_non_finite_timeout_is_rejected(self):
        with self.assertRaises(SystemExit) as raised:
            RESOURCE.main(["run", "--wait-timeout", "nan", "--", "/usr/bin/true"])
        self.assertEqual(raised.exception.code, 2)

    def test_guard_termination_reaches_direct_child(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(1, "normal")):
            result = Path(directory) / "result"
            timer = threading.Timer(0.25, os.kill, args=(os.getpid(), signal.SIGTERM))
            timer.start()
            try:
                code = RESOURCE.guard_execute(
                    ["/bin/sleep", "30"],
                    time.monotonic() + 2,
                    result,
                )
            finally:
                timer.cancel()
            self.assertEqual(code, -signal.SIGTERM)

    def test_guard_termination_interrupts_memory_wait(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"), \
             mock.patch.object(RESOURCE, "memory_pressure", return_value=(2, "warning")):
            result = Path(directory) / "result"
            timer = threading.Timer(0.1, os.kill, args=(os.getpid(), signal.SIGTERM))
            timer.start()
            started = time.monotonic()
            try:
                code = RESOURCE.guard_execute(["/usr/bin/true"], started + 20, result)
            finally:
                timer.cancel()
            self.assertEqual(code, 128 + signal.SIGTERM)
            self.assertLess(time.monotonic() - started, 1.0)


class ResourceSemIntegrationTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("sem") is None:
            self.skipTest("GNU sem not installed")
        # The suite can itself be admitted by the installed runner. Each
        # integration check uses its own temporary semaphore directory.
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("RESOURCE_RUN_ACTIVE", None)

    def assert_process_not_running(self, pid):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            probe = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "state="],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            state = probe.stdout.strip()
            if probe.returncode != 0 or not state or state.startswith("Z"):
                return
            time.sleep(0.02)
        self.fail(f"process {pid} remained running with state {state}")

    def _normal_helper(self, root, pause_before_running=False, pause_before_waiting=False, pressure=(1, "normal")):
        helper = root / "normal-pressure-resource-helper"
        race_patch = ""
        if pause_before_running:
            race_patch = (
                f"race_phase=pathlib.Path({str(root / 'before-running-metadata')!r})\n"
                "original_write=module._write_active\n"
                "def delayed_write(command,state,run_id,pid=None):\n"
                "    if state=='running': race_phase.write_text('reached');module.time.sleep(10)\n"
                "    return original_write(command,state,run_id,pid)\n"
                "module._write_active=delayed_write\n"
            )
        if pause_before_waiting:
            race_patch = (
                f"helper_pid=pathlib.Path({str(root / 'pre-metadata-helper-pid')!r})\n"
                f"race_phase=pathlib.Path({str(root / 'before-waiting-metadata')!r})\n"
                "helper_pid.write_text(str(os.getpid()))\n"
                "original_write=module._write_active\n"
                "def delayed_write(command,state,run_id,pid=None):\n"
                "    if state=='waiting_for_memory': race_phase.write_text('reached');module.time.sleep(10)\n"
                "    return original_write(command,state,run_id,pid)\n"
                "module._write_active=delayed_write\n"
            )
        helper.write_text(
            "#!/usr/bin/env python3\n"
            "import importlib.util,os,pathlib,sys\n"
            "from importlib.machinery import SourceFileLoader\n"
            f"path={str(SCRIPT)!r}\n"
            "spec=importlib.util.spec_from_loader('resource_under_test',SourceFileLoader('resource_under_test',path))\n"
            "module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)\n"
            "module.ACTIVE_FILE=pathlib.Path(os.environ['RESOURCE_ACTIVE_FILE'])\n"
            "module.STATE_DIR=module.ACTIVE_FILE.parent\n"
            f"module.memory_pressure=lambda:{pressure!r}\n"
            + race_patch +
            "raise SystemExit(module._internal_guard())\n"
        )
        helper.chmod(0o700)
        return helper

    def test_two_cross_directory_jobs_share_one_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = self._normal_helper(root)
            log = root / "events"
            worker = root / "worker.sh"
            worker.write_text("#!/bin/sh\nprintf 'start %s\\n' \"$1\" >> \"$2\"\nsleep 0.3\nprintf 'end %s\\n' \"$1\" >> \"$2\"\n")
            worker.chmod(0o700)
            launcher = root / "launch.py"
            launcher.write_text(
                "import importlib.util,pathlib,sys\n"
                "from importlib.machinery import SourceFileLoader\n"
                f"path={str(SCRIPT)!r}\n"
                "spec=importlib.util.spec_from_loader('resource_launcher',SourceFileLoader('resource_launcher',path))\n"
                "module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)\n"
                "module.STATE_DIR=pathlib.Path(sys.argv[1]);module.ACTIVE_FILE=module.STATE_DIR/'active.json'\n"
                "raise SystemExit(module.run_heavy(sys.argv[3:],5,helper_path=pathlib.Path(sys.argv[2])))\n"
            )
            processes = []
            for name in ("a", "b"):
                cwd = root / name
                cwd.mkdir()
                processes.append(subprocess.Popen([
                    sys.executable, str(launcher), str(root / "state"), str(helper),
                    str(worker), name, str(log),
                ], cwd=cwd))
            self.assertEqual([process.wait() for process in processes], [0, 0])
            lines = log.read_text().splitlines()
            self.assertIn(lines, (["start a", "end a", "start b", "end b"], ["start b", "end b", "start a", "end a"]))
            records = read_history(root / "state")
            history = json.dumps(records)
            self.assertEqual(len({record["run_id"] for record in records}), 2)
            self.assertTrue(all(record["command_started"] and record["reason"] == "command_exit" for record in records))
            self.assertNotIn(str(worker), history)
            self.assertNotIn(str(root), history)

    def test_cli_distinguishes_slot_timeout_memory_timeout_and_child_exit_75(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"):
            root = Path(directory)
            marker = root / "must-not-start"
            command = ["/usr/bin/touch", str(marker)]
            helper = self._normal_helper(root)
            sem_home = root / "parallel"
            sem_home.mkdir(mode=0o700)
            holder_marker = root / "holder-ran"
            holder = subprocess.Popen([
                "sem", "--plain", "--fg", "--id", RESOURCE.SEMAPHORE_ID, "-j", "1",
                f"touch {shlex.quote(str(holder_marker))} && sleep 4",
            ], env={**os.environ, "PARALLEL_HOME": str(sem_home)}, start_new_session=True)
            try:
                deadline = time.monotonic() + 3
                while not holder_marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(holder_marker.exists())
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(RESOURCE.run_heavy(command, 1, helper), 75)
                self.assertIn("shared slot wait timed out", err.getvalue())
            finally:
                holder.wait(timeout=6)
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(RESOURCE.run_heavy(command, 1, self._normal_helper(root, pressure=(2, "warning"))), 75)
            self.assertIn("memory pressure is warning", err.getvalue())
            self.assertFalse(marker.exists())
            self.assertEqual(RESOURCE.run_heavy(["/bin/sh", "-c", "exit 75"], 3, self._normal_helper(root)), 75)
            records = read_history(root)
            self.assertEqual([r["reason"] for r in records], ["slot_timeout", "memory_timeout", "command_exit"])
            self.assertEqual([r["command_started"] for r in records], [False, False, True])
            self.assertIsNone(records[0]["memory_wait_ms"])
            self.assertGreater(records[1]["memory_wait_ms"], 0)
            self.assertEqual(records[1]["blocked_pressure"], "warning")

    def test_cancelled_waiter_does_not_strand_semaphore(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = {**os.environ, "PARALLEL_HOME": temporary.name}
        identifier = f"resource-cancel-test-{os.getpid()}"
        holder = subprocess.Popen(["sem", "--fg", "--id", identifier, "-j", "1", "/bin/sleep", "0.6"], env=environment)
        time.sleep(0.1)
        waiter = subprocess.Popen(
            ["sem", "--fg", "--id", identifier, "-j", "1", "/bin/sleep", "10"],
            start_new_session=True, env=environment,
        )
        time.sleep(0.15)
        os.killpg(waiter.pid, signal.SIGKILL)
        waiter.wait(timeout=2)
        self.assertEqual(holder.wait(timeout=2), 0)
        recovered = subprocess.run(
            ["sem", "--fg", "--id", identifier, "-j", "1", "/usr/bin/true"],
            timeout=2, env=environment,
        )
        self.assertEqual(recovered.returncode, 0)

    def test_outer_runner_cancellation_kills_command_group(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"):
            root = Path(directory)
            helper = self._normal_helper(root)
            pids = root / "pids"
            command = ["/bin/sh", "-c", f"sleep 30 & echo $$ $! > {pids}; wait"]
            def cancel_when_started():
                deadline = time.monotonic() + 3
                while not pids.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                os.kill(os.getpid(), signal.SIGTERM)

            canceller = threading.Thread(target=cancel_when_started, daemon=True)
            canceller.start()
            try:
                returncode = RESOURCE.run_heavy(command, 5, helper_path=helper)
            finally:
                canceller.join(timeout=1)
            self.assertEqual(returncode, 128 + signal.SIGTERM)
            shell_pid, sleep_pid = map(int, pids.read_text().split())
            for pid in (shell_pid, sleep_pid):
                self.assert_process_not_running(pid)
            recovered = subprocess.run(
                ["sem", "--fg", "--id", RESOURCE.SEMAPHORE_ID, "-j", "1", "/usr/bin/true"],
                timeout=2, env={**os.environ, "PARALLEL_HOME": str(root / "parallel")},
            )
            self.assertEqual(recovered.returncode, 0)
            record, = read_history(root)
            self.assertEqual(record["reason"], "cancelled")
            self.assertTrue(record["command_started"])

    def test_cancellation_during_spawn_metadata_gap_cannot_orphan_child(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"):
            root = Path(directory)
            helper = self._normal_helper(root, pause_before_running=True)
            pids = root / "race-pids"
            phase = root / "before-running-metadata"

            def cancel_in_gap():
                deadline = time.monotonic() + 3
                while (not phase.exists() or not pids.exists()) and time.monotonic() < deadline:
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGTERM)

            canceller = threading.Thread(target=cancel_in_gap, daemon=True)
            canceller.start()
            try:
                returncode = RESOURCE.run_heavy(
                    ["/bin/sh", "-c", f"sleep 30 & echo $$ $! > {pids}; wait"],
                    5, helper_path=helper,
                )
            finally:
                canceller.join(timeout=1)
            self.assertTrue(phase.exists(), "test must cancel in the spawn/metadata gap")
            self.assertEqual(returncode, 128 + signal.SIGTERM)
            self.assertTrue(pids.exists(), "target must start before the delayed metadata write")
            shell_pid, sleep_pid = map(int, pids.read_text().split())
            for pid in (shell_pid, sleep_pid):
                self.assert_process_not_running(pid)

    def test_cancellation_before_waiting_metadata_cannot_leave_guard(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(RESOURCE, "STATE_DIR", Path(directory)), \
             mock.patch.object(RESOURCE, "ACTIVE_FILE", Path(directory) / "active.json"):
            root = Path(directory)
            helper = self._normal_helper(root, pause_before_waiting=True)
            phase = root / "before-waiting-metadata"
            target_marker = root / "target-ran"

            def cancel_before_metadata():
                deadline = time.monotonic() + 3
                while not phase.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGTERM)

            canceller = threading.Thread(target=cancel_before_metadata, daemon=True)
            canceller.start()
            try:
                returncode = RESOURCE.run_heavy(
                    ["/usr/bin/touch", str(target_marker)], 5, helper_path=helper,
                )
            finally:
                canceller.join(timeout=1)
            self.assertTrue(phase.exists(), "test must cancel before waiting metadata is written")
            self.assertEqual(returncode, 128 + signal.SIGTERM)
            self.assertFalse(target_marker.exists())
            helper_pid = int((root / "pre-metadata-helper-pid").read_text())
            self.assert_process_not_running(helper_pid)


if __name__ == "__main__":
    unittest.main()
