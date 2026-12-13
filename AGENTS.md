# AGENTS.md

Contributors and agents must preserve the architecture, contracts, and verification requirements below. Write repository documentation, release notes, and user-facing messages in English.

## 1. Distribution and runtime

- **Rust is the default implementation.** The macOS entry point is [src/main.rs](src/main.rs). Keep Cargo.lock under version control. Build the standalone executable at `target/release/resource` with `cargo build --locked --release -j 2`. Respect installation permissions and the local resource policy.
- Keep [bin/resource](bin/resource) as the Python reference for comparisons and rollback. Preserve mode `0755` and single-file installation via `install -m 755 bin/resource "$HOME/.local/bin/resource"`.
- The Python reference requires Python 3.10 or later and uses only the standard library. Do not add PyPI runtime dependencies or Python 3.11-only features such as `enum.StrEnum`, `typing.Self`, or `typing.NotRequired`.

## 2. Architecture and dependency direction

Rust separates domain rules (`domain.rs`), the environment interface (`AdmissionPort`), execution flow (`runner.rs`), and system integration and presentation (`clock`, `metrics`, `state`, `history`, `events`, `slot`, `legacy`, `main`). The protected contracts apply to both implementations. Python names below identify the corresponding reference behavior.

Keep the four labeled sections in `bin/resource`. Dependencies must point inward toward the domain and ports.

1. **Domain contracts and pure business rules.** Keep constants, `ExitCode`, `TypedDict`, immutable `@dataclass(frozen=True)` values, and pure functions here. Exclude OS calls, file and subprocess I/O, global mutations, and output to stdout or stderr.
2. **Ports.** Define `ClockPort`, `MetricsPort`, `StateStorePort`, `RunningProcessPort`, `ProcessPort`, and `SlotRunnerPort` with `typing.Protocol`.
3. **Application use cases.** Keep `get_status_snapshot`, `get_history_summary`, `execute_guarded_command`, `finalize_run`, and `run_heavy_command` dependent only on sections 1 and 2. Return diagnostics in `GuardOutcome` or `RunOutcome`. Do not call `print()` inside use cases.
4. **Infrastructure adapters and CLI.** Keep `SystemClock`, `MacOSSysctlMetrics`, `FileStateStore`, `SystemProcessAdapter`, `GnuSemSlotRunner`, argument parsing, formatters, and the composition root here.

## 3. Protected domain and contracts

See [DESIGN.md](DESIGN.md) for the compatibility requirements.

1. **Admission.** Preserve `is_memory_pressure_allowed` and `decide_admission`. Check for normal memory pressure and slot occupancy. Wait for memory before requesting the slot and recheck after acquisition.
2. **Exit codes.** Preserve `ExitCode` values 0 (`OK`), 64 (`USAGE`), 69 (`UNAVAILABLE`), 70 (`RUNNER_ERROR`), 75 (`TIMEOUT`), 126 (`CANNOT_EXECUTE`), and 127 (`NOT_FOUND`). Preserve `128 + signal` and cancellation via SIGINT, SIGTERM, and SIGHUP in `CANCEL_SIGNALS`.
3. **Environment and worker limits.** Preserve `WORKER_LIMITS`, `INTERNAL_ENV_KEYS`, and `compute_worker_env`.
4. **Shared slot and active state.** Preserve `SEMAPHORE_ID`, `PARALLEL_HOME`, and the `active.json` fields `pid`, `executable`, `state`, `started_at`, and `run_id`. Use mode `0600`.
5. **Caller and guard protocol.** Preserve `GuardInvocation` and `GuardProgress` serialization, including structured JSON with `RESOURCE_RESULT_VERSION=1` and bidirectional compatibility with legacy integer results.
6. **History and privacy.** Preserve `HistoryEvent`, `history.v1.YYYY-MM-DD.NNNNNN.jsonl`, `history.v1.lock`, and `plan_history_retention`. Keep the 30-day UTC window, 16 MiB segments, 1 GB total cap, legacy migration, and mode `0600`. Never record command names, arguments, paths, environment variables, input, or output in history.
7. **Read-only history.** Preserve the v1 format and UTC date range in `parse_history_event_line`, `summarize_history_events`, and `get_history_summary`. Queries must never write files or take locks.
8. **Temporary files.** Keep active jobs safe in `select_stale_temp_paths` and `sweep_stale_temp_files`. Remove only designated stale temporary files.

### Changes to protected behavior

- Before changing a protected area, explain the change, rationale, and impact on compatibility and safety. Obtain approval when required.
- Update [DESIGN.md](DESIGN.md) and [tests/test_resource.py](tests/test_resource.py) together whenever behavior or contracts change.
- Prefer injected fake adapters in new tests. Avoid patching global state such as `STATE_DIR` and `ACTIVE_FILE`.

## 4. Required checks

After Rust changes, run the following checks. Apply the global resource policy to each heavy command.

```sh
cargo fmt --check
cargo clippy --locked --all-targets -j 2 -- -D warnings
cargo test --locked -j 2 -- --test-threads=2
cargo build --locked --release -j 2
```

After the release build, run both checks below. Investigate skipped cross-version tests and report them as skipped.

1. Run `basedpyright --warnings bin/resource`. Require `0 errors, 0 warnings, 0 notes`. Do not suppress diagnostics with `Any`, `# type: ignore`, or `# pyright: ignore`.
2. Check admission before running the full suite.

   ```sh
   resource status --fast --json
   resource run --wait-timeout 300 -- python3 -m unittest discover -s tests -v
   ```

   If `resource` is missing from PATH, use `~/.local/bin/resource` or check the unit and integration test environment.
