"""Run hyperfine against both executables with isolated, equivalent local state."""

from datetime import datetime, timezone
import json
from math import ceil
import os
from pathlib import Path
import shlex
from statistics import median
import subprocess
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = {"python": ROOT / "bin/resource", "rust": ROOT / "target/release/resource"}
CASES = [
    ("status_fast", 30, ["status", "--fast", "--json"]),
    ("history_1000", 20, ["history", "--json"]),
    ("status_sampled", 10, ["status", "--json"]),
    ("run_true", 30, ["run", "--wait-timeout", "5", "--", "/usr/bin/true"]),
    ("run_sleep_1s", 6, ["run", "--wait-timeout", "5", "--", "/bin/sleep", "1"]),
]


def seed(home: Path) -> None:
    day = datetime.now(timezone.utc).date().isoformat()
    state = home / "Library/Caches/resource-runner"
    state.mkdir(parents=True, mode=0o700)
    path = state / f"history.v1.{day}.000000.jsonl"
    path.touch(mode=0o600)
    with path.open("w") as output:
        for i in range(1000):
            record = dict(
                schema_version=1, timestamp=f"{day}T00:00:00.000Z", run_id=f"{i:032x}",
                reason="command_exit", exit_code=0, command_started=True, pressure="normal",
                blocked_pressure=None, timeout_seconds=300.0, wait_ms=i, slot_wait_ms=i,
                memory_wait_ms=0, run_ms=1000-i,
            )
            print(json.dumps(record, separators=(",", ":")), file=output)


def compare() -> None:
    if os.getenv("RESOURCE_RUN_ACTIVE") != "1":
        raise SystemExit("Use resource run --wait-timeout 300 -- python3 benchmarks/compare.py")
    with TemporaryDirectory() as tmp:
        base = Path(tmp)
        env = os.environ.copy()
        # The outer runner owns the real Mac slot. Only the test copies use
        # a private HOME and a distinct semaphore, like the integration tests.
        env["HOME"] = str(base)
        env.pop("RESOURCE_RUN_ACTIVE")
        env.pop("PARALLEL_HOME", None)
        for name in PROGRAMS:
            seed(base / name)
        for case, count, args in CASES:
            samples = {name: [] for name in PROGRAMS}
            for order in [list(PROGRAMS), list(reversed(PROGRAMS))]:
                for name in order:
                    env["HOME"] = str(base / name)
                    target = PROGRAMS[name]
                    status = subprocess.check_output([target, "status", "--fast", "--json"], env=env)
                    if not json.loads(status)["admission"]["heavy_job_allowed"]:
                        raise SystemExit("Benchmark paused because Mac admission changed")
                    output = base / "sample.json"
                    subprocess.run(
                        ["hyperfine", "-N", "--style", "none", "--warmup", "1", "--runs",
                         str(count // 2), "--export-json", str(output), shlex.join([str(target), *args])],
                        env=env, check=True, stdout=subprocess.DEVNULL,
                    )
                    result = json.loads(output.read_text())["results"][0]
                    assert all(code == 0 for code in result["exit_codes"])
                    samples[name].extend(t * 1000 for t in result["times"])
            row = {"case": case, "n": count}
            for name, values in samples.items():
                row[name] = {"median_ms": round(median(values), 3),
                             "p95_ms": round(sorted(values)[ceil(0.95 * count)-1], 3)}
            row["speedup"] = round(median(samples["python"]) / median(samples["rust"]), 2)
            if case in ("status_fast", "history_1000"):
                for name, target in PROGRAMS.items():
                    env["HOME"] = str(base / name)
                    rss = []
                    for _ in range(5):
                        measurement = subprocess.run(
                            ["/usr/bin/time", "-l", str(target), *args],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                            env=env, check=True,
                        )
                        rss.append(next(int(line.split()[0]) for line in measurement.stderr.splitlines()
                                        if "maximum resident set size" in line))
                    row[name]["max_rss_mib_median"] = round(median(rss) / (1024*1024), 2)
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    compare()
